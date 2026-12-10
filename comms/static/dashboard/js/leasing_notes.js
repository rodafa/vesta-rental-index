/**
 * Vesta Dashboard — Weekly Leasing Notes + Owner-Grain Send
 *
 * Fork of portfolio_notes.js adapted for leasing (weekly periods, Tue–Mon).
 *
 * Part A: Portfolio-first authoring (PortfolioLeasingNote via /api/reports/leasing-notes/)
 * Part B: Review & Send (assembled owner emails via /api/reports/leasing-sends/)
 */
(function () {
  'use strict';

  // --- Helpers ---
  var $ = function (id) { return document.getElementById(id); };
  function esc(s) { return (s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }
  function words(t) { t = (t || '').trim(); return t ? t.split(/\s+/).length : 0; }
  function initials(name) { var p = (name || '').trim().split(/\s+/); return ((p[0] || '')[0] || '') + ((p[1] || '')[0] || ''); }

  function toast(msg, kind) {
    var t = $('toast');
    t.textContent = msg;
    t.className = 'toast show' + (kind ? (' ' + kind) : '');
    clearTimeout(t._t);
    t._t = setTimeout(function () { t.className = 'toast'; }, 2800);
  }

  function setStatus(kind, msg) {
    $('statusbar').className = 'statusbar is-' + kind;
    $('status-text').textContent = msg;
  }

  function formatShortDate(iso) {
    if (!iso) return '\u2014';
    var d = new Date(iso);
    return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
  }

  // --- Period helpers ---
  var appEl = document.querySelector('.app');
  function formatWeek(start, end) {
    var s = new Date(start + 'T00:00:00');
    var e = new Date(end + 'T00:00:00');
    return s.toLocaleDateString('en-US', { month: 'short', day: 'numeric' }) +
      ' \u2013 ' + e.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' });
  }

  function addDays(iso, n) {
    var d = new Date(iso + 'T00:00:00');
    d.setDate(d.getDate() + n);
    var mm = String(d.getMonth() + 1).padStart(2, '0');
    var dd = String(d.getDate()).padStart(2, '0');
    return d.getFullYear() + '-' + mm + '-' + dd;
  }

  // Returns periodStart if it falls on a Tuesday, null otherwise.
  // Used by the 7 mutation/send endpoints that require ?week= (Tuesday token).
  function weekTuesday() {
    if (!periodStart) return null;
    var d = new Date(periodStart + 'T00:00:00');
    return d.getDay() === 2 ? periodStart : null;  // getDay(): 2 = Tuesday
  }

  // True when the header inputs describe a standard Tue-Mon week.
  function isStandardWeek() {
    if (!periodStart || !periodEnd) return false;
    var d = new Date(periodStart + 'T00:00:00');
    if (d.getDay() !== 2) return false;
    return periodEnd === addDays(periodStart, 6);
  }

  // Single source of truth — always in sync with header inputs
  var periodStart = appEl.getAttribute('data-week-start');
  var periodEnd = appEl.getAttribute('data-week-end');

  // --- State ---
  var currentTab = 'portfolios';     // 'portfolios' | 'send'
  var portfolioNotes = [];           // from /api/reports/leasing-notes
  var recipients = [];               // from /api/reports/leasing-sends/recipients
  var activePortfolioId = null;
  var activeRecipientEmail = null;
  var portfolioFilter = 'all';
  var sendFilter = 'all';
  var dirty = false;
  var priorWeeksCache = {};   // noteId -> prior-weeks response
  var unitNotesCache = {};    // noteId -> unit-notes response (SPARSE)

  // --- Period sync ---
  function syncInputs() {
    $('period-start').value = periodStart;
    $('period-end').value = periodEnd;
  }

  function syncGenerateButton() {
    $('generate').disabled = !periodStart || !periodEnd;
  }

  // Disable approve-all / delete-all / send actions when the period
  // is not a standard Tue-Mon week.  Generate stays enabled throughout.
  var WEEK_HINT = 'Sending is available for standard Tue\u2013Mon weeks. Use the arrows to pick a week.';
  function syncWeekActions() {
    var ok = isStandardWeek();
    var hasApproved = portfolioNotes.some(function (n) { return n.status === 'approved'; });
    $('approve-all-btn').disabled = !ok;
    $('unapprove-all-btn').disabled = !ok;
    $('unapprove-all-btn').style.display = hasApproved ? '' : 'none';
    $('delete-all-btn').disabled = !ok;
    $('send-all-ready-btn').disabled = !ok;
    $('approve-all-btn').title = ok ? '' : WEEK_HINT;
    $('unapprove-all-btn').title = ok ? '' : WEEK_HINT;
    $('delete-all-btn').title = ok ? '' : WEEK_HINT;
    $('send-all-ready-btn').title = ok ? '' : WEEK_HINT;
  }

  function shiftPeriod(days) {
    periodStart = addDays(periodStart, days);
    periodEnd = addDays(periodEnd, days);
    syncInputs();
    syncGenerateButton();
    syncWeekActions();
    loadAll();
  }

  // --- Data fetch ---
  function loadPortfolioNotes() {
    var url = '/reports/leasing-notes?start_date=' + periodStart + '&end_date=' + periodEnd;
    return VestaAPI.get(url)
      .then(function (data) { portfolioNotes = data; })
      .catch(function (e) { console.error('loadPortfolioNotes', e); portfolioNotes = []; });
  }

  function loadRecipients() {
    var wk = weekTuesday();
    if (!wk) { recipients = []; return Promise.resolve(); }
    return VestaAPI.get('/reports/leasing-sends/recipients?week=' + wk)
      .then(function (data) { recipients = data; })
      .catch(function (e) { console.error('loadRecipients', e); recipients = []; });
  }

  function loadPriorWeeks(noteId) {
    if (priorWeeksCache[noteId]) return Promise.resolve(priorWeeksCache[noteId]);
    return VestaAPI.get('/reports/leasing-notes/' + noteId + '/prior-weeks')
      .then(function (data) { priorWeeksCache[noteId] = data; return data; })
      .catch(function () { return []; });
  }

  function loadUnitNotes(noteId) {
    if (unitNotesCache[noteId]) return Promise.resolve(unitNotesCache[noteId]);
    return VestaAPI.get('/reports/leasing-notes/' + noteId + '/unit-notes')
      .then(function (data) { unitNotesCache[noteId] = data; return data; })
      .catch(function () { return {}; });
  }

  function loadAll() {
    priorWeeksCache = {};
    unitNotesCache = {};
    return Promise.all([loadPortfolioNotes(), loadRecipients()]).then(renderCurrentTab);
  }

  // --- Portfolio list rendering ---
  function portfolioCounts() {
    var c = { all: portfolioNotes.length, draft: 0, approved: 0 };
    portfolioNotes.forEach(function (n) { if (c[n.status] != null) c[n.status]++; });
    $('n-all').textContent = c.all;
    $('n-draft').textContent = c.draft;
    $('n-approved').textContent = c.approved;
    $('draft-count').textContent = c.all + ' portfolio' + (c.all === 1 ? '' : 's');
    return c;
  }

  function filteredPortfolios() {
    if (portfolioFilter === 'all') return portfolioNotes;
    return portfolioNotes.filter(function (n) { return n.status === portfolioFilter; });
  }

  function ownersLine(owners) {
    if (!owners || !owners.length) return 'No owners';
    var names = owners.map(function (o) { return o.name; });
    return names.length <= 2 ? names.join(', ') : names[0] + ', ' + names[1] + ' +' + (names.length - 2);
  }

  function renderPortfolioList() {
    portfolioCounts();
    var list = filteredPortfolios();
    var el = $('note-list');
    if (!list.length) { el.innerHTML = '<div class="list-empty">No leasing notes match this filter.</div>'; return; }
    el.innerHTML = list.map(function (n) {
      var ownerCount = n.owners ? n.owners.length : 0;
      var actions = '';
      if (n.status === 'draft') actions += '<button class="btn btn-quiet btn-sm" data-act="approve" data-id="' + n.id + '">Approve</button>';
      if (n.status === 'approved') actions += '<button class="btn btn-quiet btn-sm" data-act="unapprove" data-id="' + n.id + '">Unapprove</button>';
      return '<div class="row' + (n.id === activePortfolioId ? ' active' : '') + '" data-id="' + n.id + '">' +
        '<div class="row-top">' +
          '<div><div class="row-name">' + esc(n.portfolio_name) + '</div>' +
          '<div class="row-owners">' + esc(ownersLine(n.owners)) + '</div></div>' +
          '<span class="badge badge-' + n.status + '">' + n.status + '</span>' +
        '</div>' +
        '<div class="row-foot">' +
          '<span class="row-meta">' +
            '<span><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/></svg>' + ownerCount + ' owner' + (ownerCount === 1 ? '' : 's') + '</span>' +
            '<span>&middot; ' + n.word_count + ' words</span>' +
          '</span>' +
          '<span class="row-actions">' + actions + '</span>' +
        '</div>' +
      '</div>';
    }).join('');
  }

  function byPortfolioId(id) {
    for (var i = 0; i < portfolioNotes.length; i++) {
      if (portfolioNotes[i].id === id) return portfolioNotes[i];
    }
    return null;
  }

  // --- Unit card helpers ---

  function fmtDelta(d) {
    if (d == null) return '';
    return (d > 0 ? '+' : '') + d;
  }

  function buildMetrics(ctx) {
    var items = [
      ['Leads', ctx.new_leads, ctx.new_leads_delta],
      ['Scheduled', ctx.showings_scheduled, ctx.showings_scheduled_delta],
      ['Completed', ctx.showings_completed, ctx.showings_completed_delta],
      ['Canceled', ctx.showings_canceled, ctx.showings_canceled_delta],
      ['Missed', ctx.showings_missed, ctx.showings_missed_delta],
      ['Apps', ctx.applications_received, ctx.applications_received_delta]
    ];
    var parts = [];
    items.forEach(function (m) {
      var s = m[0] + ': ' + (m[1] != null ? m[1] : 0);
      if (m[2] != null) s += ' (' + fmtDelta(m[2]) + ')';
      parts.push(s);
    });
    return '<div class="wo-meta" style="margin-bottom:10px;">' + esc(parts.join(' \u00b7 ')) + '</div>';
  }

  function buildSinceListed(ctx) {
    var sl = ctx.since_listed;
    if (!sl || !Object.keys(sl).length) return '';
    var label = ctx.since_listed_date_display
      ? 'Since listed (' + esc(ctx.since_listed_date_display) + ')'
      : 'Since listed';
    var parts = [];
    if (sl.leads != null) parts.push(sl.leads + ' lead' + (sl.leads === 1 ? '' : 's'));
    if (sl.showings_scheduled != null) parts.push(sl.showings_scheduled + ' showing' + (sl.showings_scheduled === 1 ? '' : 's'));
    if (sl.showings_completed != null) parts.push(sl.showings_completed + ' completed');
    if (sl.applications_received != null) parts.push(sl.applications_received + ' app' + (sl.applications_received === 1 ? '' : 's'));
    if (!parts.length) return '';
    return '<div class="wo-meta" style="margin-bottom:10px;">' +
      esc(label + ': ' + parts.join(' \u00b7 ')) + '</div>';
  }

  function buildApplications(apps) {
    if (!apps || !apps.length) return '';
    var rows = apps.map(function (a) {
      return '<tr style="border-bottom:1px solid var(--line);">' +
        '<td style="padding:4px 8px 4px 0;">' + esc(a.status) + '</td>' +
        '<td style="padding:4px 8px;">' + esc(a.submitted_display || '\u2014') + '</td>' +
        '<td style="padding:4px 8px;">' + (a.num_applicants != null ? a.num_applicants : '\u2014') + '</td></tr>';
    }).join('');
    return '<div class="wo-card"><div class="wo-label">Applications</div>' +
      '<table style="width:100%;font-size:13px;border-collapse:collapse;margin-top:4px;">' +
      '<thead><tr style="border-bottom:1px solid var(--line);text-align:left;">' +
      '<th style="padding:4px 8px 4px 0;font-weight:600;color:var(--ink-soft);">Status</th>' +
      '<th style="padding:4px 8px;font-weight:600;color:var(--ink-soft);">Submitted</th>' +
      '<th style="padding:4px 8px;font-weight:600;color:var(--ink-soft);">Applicants</th>' +
      '</tr></thead><tbody>' + rows + '</tbody></table></div>';
  }

  function buildPriceChanges(pcs) {
    if (!pcs || !pcs.length) return '';
    var rows = pcs.map(function (pc) {
      var old_r = pc.old_rent != null ? '$' + pc.old_rent : '\u2014';
      var new_r = pc.new_rent != null ? '$' + pc.new_rent : '\u2014';
      return '<tr style="border-bottom:1px solid var(--line);">' +
        '<td style="padding:4px 8px 4px 0;">' + esc(pc.date_display) + '</td>' +
        '<td style="padding:4px 8px;">' + esc(old_r) + '</td>' +
        '<td style="padding:4px 8px;">' + esc(new_r) + '</td></tr>';
    }).join('');
    return '<div class="wo-card"><div class="wo-label">Price Changes</div>' +
      '<table style="width:100%;font-size:13px;border-collapse:collapse;margin-top:4px;">' +
      '<thead><tr style="border-bottom:1px solid var(--line);text-align:left;">' +
      '<th style="padding:4px 8px 4px 0;font-weight:600;color:var(--ink-soft);">Date</th>' +
      '<th style="padding:4px 8px;font-weight:600;color:var(--ink-soft);">Old Rent</th>' +
      '<th style="padding:4px 8px;font-weight:600;color:var(--ink-soft);">New Rent</th>' +
      '</tr></thead><tbody>' + rows + '</tbody></table></div>';
  }

  function buildFeedback(fb) {
    if (!fb || !fb.length) return '';
    // Each entry is {feedback: str, date: str} from _dedup_feedback
    var items = fb.map(function (f) {
      return '<li style="padding:2px 0;">' + esc(f.feedback) +
        (f.date ? ' <span style="color:var(--ink-faint);font-size:12px;">' + esc(f.date) + '</span>' : '') +
        '</li>';
    }).join('');
    return '<div class="wo-card"><div class="wo-label">Showing Feedback</div>' +
      '<ul style="margin:4px 0 0 16px;font-size:13px;color:var(--ink-soft);">' + items + '</ul></div>';
  }

  function buildUpcomingTours(tours) {
    if (!tours || !tours.length) return '';
    var items = tours.map(function (t) { return '<li style="padding:2px 0;">' + esc(t) + '</li>'; }).join('');
    return '<div class="wo-card"><div class="wo-label">Upcoming Tours</div>' +
      '<ul style="margin:4px 0 0 16px;font-size:13px;color:var(--ink-soft);">' + items + '</ul></div>';
  }

  function buildBenchmark(bm) {
    if (!bm || !bm.bedrooms) return '';
    var lines = [];
    lines.push(bm.bedrooms + 'BR segment (' + bm.unit_count + ' units)');
    lines.push('Leads/wk: this unit ' + bm.unit_leads_per_week + ' vs segment ' + bm.benchmark_leads_per_week);
    lines.push('Showings/wk: this unit ' + bm.unit_showings_per_week + ' vs segment ' + bm.benchmark_showings_per_week);
    if (bm.benchmark_avg_dom != null) lines.push('Segment avg DOM: ' + bm.benchmark_avg_dom);
    return '<div class="wo-card"><div class="wo-label">Segment Benchmark</div>' +
      '<div class="wo-meta" style="margin-top:4px;">' + esc(lines.join(' \u00b7 ')) + '</div></div>';
  }

  function buildMarket(mkt) {
    if (!mkt || !mkt.beds) return '';
    var lines = [];
    var hdr = mkt.beds + 'BR, ' + mkt.radius_miles + '-mile radius';
    if (mkt.our_rent) hdr += ' \u00b7 Our rent: $' + mkt.our_rent;
    if (mkt.our_sqft) hdr += ' \u00b7 ' + mkt.our_sqft + ' sqft';
    if (mkt.position) hdr += ' \u00b7 ' + mkt.position + ' median';
    lines.push(hdr);
    var avail = mkt.available_count + ' available';
    if (mkt.available_median_rent) {
      avail += ' (median $' + mkt.available_median_rent;
      if (mkt.available_median_dom != null) avail += ', ' + mkt.available_median_dom + ' DOM';
      avail += ')';
    }
    avail += ' \u00b7 ' + mkt.off_market_count + ' off-market';
    if (mkt.off_market_median_rent) {
      avail += ' (median $' + mkt.off_market_median_rent;
      if (mkt.off_market_median_dom != null) avail += ', ' + mkt.off_market_median_dom + ' DOM';
      avail += ')';
    }
    lines.push(avail);
    // Period activity counts — omit any with count 0
    var periodParts = [];
    var co = mkt.came_off_market_in_period;
    if (co && co.count) periodParts.push(co.count + ' came off market');
    var nl = mkt.new_listings_in_period;
    if (nl && nl.count) periodParts.push(nl.count + ' new listing' + (nl.count === 1 ? '' : 's'));
    var pd = mkt.price_drops_in_period;
    if (pd && pd.count) periodParts.push(pd.count + ' price drop' + (pd.count === 1 ? '' : 's'));
    if (periodParts.length) lines.push('This period: ' + periodParts.join(' \u00b7 '));
    if (mkt.apartment_context) {
      var apt = mkt.apartment_context.available_count + ' apartments available';
      if (mkt.apartment_context.median_rent) apt += ' (median $' + mkt.apartment_context.median_rent + ')';
      lines.push(apt);
    }
    return '<div class="wo-card"><div class="wo-label">Market Facts</div>' +
      '<div class="wo-meta" style="margin-top:4px;line-height:1.6;">' + lines.map(function (l) { return esc(l); }).join('<br>') + '</div></div>';
  }

  // --- Portfolio detail rendering ---

  function renderPortfolioDetail(n) {
    $('detail-placeholder').style.display = 'none';
    $('recipient-detail').classList.remove('show');
    $('portfolio-detail').classList.add('show');

    $('note-title').textContent = n.portfolio_name;
    $('note-addr').textContent = n.property_count + ' propert' + (n.property_count === 1 ? 'y' : 'ies');
    var ownerCount = n.owners ? n.owners.length : 0;
    var meta = formatWeek(periodStart, periodEnd) + ' \u00b7 ' + ownerCount + ' owner' + (ownerCount === 1 ? '' : 's');
    if (n.is_edited) meta += ' \u00b7 Edited';
    if (n.approved_at && n.approved_by_name) {
      meta += ' \u00b7 Approved ' + new Date(n.approved_at).toLocaleDateString() + ' by ' + n.approved_by_name;
    }
    $('note-meta').textContent = meta;
    var st = $('note-status');
    st.className = 'badge badge-' + n.status;
    st.textContent = n.status;

    // No validation-banner for leasing (no AI-rejection concept)
    var warnEl = $('note-validation-warn');
    if (warnEl) { warnEl.style.display = 'none'; warnEl.textContent = ''; }

    var snapshot = n.unit_snapshot || {};
    var contexts = snapshot.unit_contexts || [];
    var aiResult = snapshot.ai_result || {};
    var unitSummaries = aiResult.unit_summaries || {};
    var editedNotes = n.edited_notes || {};
    var recActions = n.recommended_actions || {};
    var toneFlags = n.tone_flags || {};

    if (!contexts.length) {
      $('detail-scroll').innerHTML = '<div class="wo-empty">No units in this note.</div>';
    } else {
      var html = '';
      contexts.forEach(function (ctx) {
        var uid = String(ctx.unit_id);

        // --- Header line ---
        var hdr = esc(ctx.address || ('Unit ' + uid));
        if (ctx.advertised_rent) hdr += ' \u00b7 $' + esc(ctx.advertised_rent);
        if (ctx.rentengine_status) hdr += ' \u00b7 ' + esc(ctx.rentengine_status);
        if (ctx.days_on_market != null) {
          hdr += ' \u00b7 ' + ctx.days_on_market + ' DOM';
          if (ctx.days_on_market_delta != null) hdr += ' (' + fmtDelta(ctx.days_on_market_delta) + ')';
        }

        // --- Metrics row ---
        var metricsHtml = buildMetrics(ctx);

        // --- Since-listed cumulative totals ---
        var sinceListedHtml = buildSinceListed(ctx);

        // --- Optional sections (omitted when empty) ---
        var sectionsHtml = '';
        sectionsHtml += buildApplications(ctx.applications);
        sectionsHtml += buildPriceChanges(ctx.price_changes);
        sectionsHtml += buildFeedback(ctx.feedback);
        sectionsHtml += buildUpcomingTours(ctx.upcoming_tours);
        sectionsHtml += buildBenchmark(ctx.segment_benchmark);
        sectionsHtml += buildMarket(ctx.market);

        // --- Tone flags ---
        var flagsHtml = '';
        var unitFlags = toneFlags[uid];
        if (unitFlags && unitFlags.length) {
          flagsHtml = '<div class="badge badge-warn" style="display:block;margin-bottom:8px;padding:8px 12px;border-radius:4px;font-size:12px;text-transform:none;letter-spacing:0;font-weight:400;">' +
            '<strong>Tone flag:</strong> Banned phrase' + (unitFlags.length === 1 ? '' : 's') +
            ' detected: ' + esc(unitFlags.join(', ')) + '. Edit before approving.</div>';
        }

        // --- Textareas ---
        var noteVal = editedNotes[uid] || unitSummaries[uid] || '';
        var actionVal = recActions[uid] || '';

        html += '<div class="pf" data-uid="' + uid + '">' +
          '<div class="block">' +
            '<div class="block-label">' + hdr + '</div>' +
            metricsHtml +
            sinceListedHtml +
            sectionsHtml +
            flagsHtml +
            '<div class="wo-card">' +
              '<div class="wo-label">Recommended Action</div>' +
              '<div class="wo-meta">Leave blank when there is no ask for the owner this week.</div>' +
              '<textarea class="wo-summary" id="action_' + uid + '" data-uid="' + uid + '" data-field="action">' + esc(actionVal) + '</textarea>' +
            '</div>' +
            '<div class="wo-card">' +
              '<div class="wo-label">Leasing Note</div>' +
              '<textarea class="wo-summary" id="unit_' + uid + '" data-uid="' + uid + '" data-field="note" style="min-height:100px;">' + esc(noteVal) + '</textarea>' +
            '</div>' +
          '</div>' +
        '</div>';
      });
      $('detail-scroll').innerHTML = html;
    }

    // Wire dirty tracking: each textarea stores its original value
    var textareas = $('detail-scroll').querySelectorAll('textarea');
    Array.prototype.forEach.call(textareas, function (ta) {
      ta._orig = ta.value;
      ta.addEventListener('input', function () { dirty = true; });
    });

    // Button visibility
    $('approve-btn').style.display = (n.status === 'draft') ? '' : 'none';
    $('unapprove-btn').style.display = (n.status === 'approved') ? '' : 'none';
    $('delete-btn').style.display = (n.status === 'draft') ? '' : 'none';
    $('save-btn').style.display = '';
    $('save-btn').disabled = false;
    $('copy-btn').style.display = '';

    // Fetch prior-weeks and unit-notes in parallel, fill when ready.
    // Caches keep this cheap — no refetch unless loadAll cleared them.
    Promise.all([loadPriorWeeks(n.id), loadUnitNotes(n.id)]).then(function (r) {
      if (activePortfolioId !== n.id) return;   // user switched away
      renderPinnedBanner(n, r[1]);
      renderUnitNoteSections(n, r[0], r[1]);
    });
  }

  // --- Pinned banner + prior weeks + team notes ---

  function renderPinnedBanner(n, unitNotesData) {
    var old = document.getElementById('pinned-banner');
    if (old) old.remove();

    var snapshot = n.unit_snapshot || {};
    var contexts = snapshot.unit_contexts || [];
    var addrMap = {};
    contexts.forEach(function (ctx) { addrMap[String(ctx.unit_id)] = ctx.address || ('Unit ' + ctx.unit_id); });

    var pinned = [];
    Object.keys(unitNotesData).forEach(function (uid) {
      var bucket = unitNotesData[uid];
      if (bucket.pinned && bucket.pinned.length) {
        bucket.pinned.forEach(function (pn) {
          pinned.push({ uid: uid, address: addrMap[uid] || ('Unit ' + uid), note: pn });
        });
      }
    });

    if (!pinned.length) return;

    var html = '<div id="pinned-banner" class="wo-card" style="margin-bottom:12px;">' +
      '<div class="wo-label">Pinned Notes</div>';
    pinned.forEach(function (p) {
      var pn = p.note;
      var incl = pn.include_in_owner_email
        ? ' &middot; <span style="color:var(--green);font-weight:600;">included in email</span>' : '';
      html += '<div style="padding:6px 0;border-bottom:1px solid var(--line);">' +
        '<div style="font-size:13px;"><strong>' + esc(p.address) + '</strong> &middot; ' +
          esc(pn.author_name || '\u2014') + ' &middot; ' + esc(formatShortDate(pn.created_at)) + incl + '</div>' +
        '<div style="font-size:13px;margin-top:2px;">' + esc(pn.body) + '</div>' +
        '<div style="margin-top:4px;">' +
          '<button class="btn btn-quiet btn-sm" data-unit-note-action="pin" data-unit-note-id="' + pn.id + '">Unpin</button> ' +
          '<button class="btn btn-quiet btn-sm" data-unit-note-action="toggle-include" data-unit-note-id="' + pn.id + '">' +
            (pn.include_in_owner_email ? 'Exclude from email' : 'Include in email') + '</button> ' +
          '<button class="btn btn-quiet btn-sm" data-unit-note-action="archive" data-unit-note-id="' + pn.id + '">Archive</button>' +
        '</div>' +
      '</div>';
    });
    html += '</div>';

    var scroll = $('detail-scroll');
    scroll.insertAdjacentHTML('afterbegin', html);
  }

  function renderUnitNoteSections(n, priorWeeksData, unitNotesData) {
    var snapshot = n.unit_snapshot || {};
    var contexts = snapshot.unit_contexts || [];

    contexts.forEach(function (ctx) {
      var uid = String(ctx.unit_id);
      var card = $('detail-scroll').querySelector('.pf[data-uid="' + uid + '"]');
      if (!card) return;
      var block = card.querySelector('.block');
      if (!block) return;

      // Remove old sections if present (for refresh after mutation)
      var oldPrior = block.querySelector('.unit-prior-weeks');
      if (oldPrior) oldPrior.remove();
      var oldLog = block.querySelector('.unit-notes-log');
      if (oldLog) oldLog.remove();

      // Prior weeks for this unit
      var priorHtml = buildUnitPriorWeeks(uid, priorWeeksData);
      if (priorHtml) block.insertAdjacentHTML('beforeend', priorHtml);

      // Notes log for this unit
      var logHtml = buildUnitNotesLog(uid, n.id, unitNotesData);
      block.insertAdjacentHTML('beforeend', logHtml);
    });
  }

  function buildUnitPriorWeeks(uid, priorWeeksData) {
    var weeks = [];
    priorWeeksData.forEach(function (wk) {
      var text = (wk.units || {})[uid];
      if (text) weeks.push({ start: wk.period_start, end: wk.period_end, text: text });
    });
    if (!weeks.length) return '';

    var html = '<div class="unit-prior-weeks wo-card">' +
      '<div class="wo-label">Prior Weeks</div>';
    weeks.forEach(function (wk, i) {
      var label = formatWeek(wk.start, wk.end);
      html += '<details' + (i === 0 ? ' open' : '') + '>' +
        '<summary style="font-size:12px;font-weight:600;color:var(--ink-soft);cursor:pointer;padding:4px 0;">' + esc(label) + '</summary>' +
        '<div style="font-size:13px;white-space:pre-wrap;padding:4px 0 8px;">' + esc(wk.text) + '</div>' +
        '</details>';
    });
    html += '</div>';
    return html;
  }

  function buildUnitNotesLog(uid, noteId, unitNotesData) {
    var bucket = unitNotesData[uid] || {};   // SPARSE: may be absent
    var notes = bucket.notes || [];

    var html = '<div class="unit-notes-log wo-card">' +
      '<div class="wo-label">Team Notes' + (notes.length ? ' (' + notes.length + ')' : '') + '</div>';

    if (notes.length) {
      notes.forEach(function (tn) {
        var incl = tn.include_in_owner_email
          ? ' &middot; <span style="color:var(--green);font-weight:600;">included in email</span>' : '';
        html += '<div style="padding:6px 0;border-bottom:1px solid var(--line);">' +
          '<div style="font-size:12px;color:var(--ink-soft);">' +
            esc(tn.author_name || '\u2014') + ' &middot; ' + esc(formatShortDate(tn.created_at)) + incl + '</div>' +
          '<div style="font-size:13px;margin-top:2px;">' + esc(tn.body) + '</div>' +
          '<div style="margin-top:4px;">' +
            '<button class="btn btn-quiet btn-sm" data-unit-note-action="pin" data-unit-note-id="' + tn.id + '">Pin</button> ' +
            '<button class="btn btn-quiet btn-sm" data-unit-note-action="toggle-include" data-unit-note-id="' + tn.id + '">' +
              (tn.include_in_owner_email ? 'Exclude from email' : 'Include in email') + '</button> ' +
            '<span style="font-size:11px;color:var(--ink-faint);">Affects next generation, not this note.</span> ' +
            '<button class="btn btn-quiet btn-sm" data-unit-note-action="archive" data-unit-note-id="' + tn.id + '">Archive</button>' +
          '</div>' +
        '</div>';
      });
    } else {
      html += '<div style="font-size:12px;color:var(--ink-faint);padding:4px 0;">No team notes.</div>';
    }

    // Add-note form
    html += '<div style="margin-top:8px;padding-top:8px;border-top:1px solid var(--line);">' +
      '<textarea class="wo-summary" data-add-note-uid="' + uid + '" data-note-id="' + noteId + '" placeholder="Team note\u2026" style="min-height:40px;font-size:13px;"></textarea>' +
      '<div style="margin-top:4px;display:flex;align-items:center;gap:8px;">' +
        '<label style="font-size:12px;color:var(--ink-soft);"><input type="checkbox" data-add-pin-uid="' + uid + '"> Pin</label>' +
        '<button class="btn btn-quiet btn-sm" data-add-note-submit="' + uid + '">Add Note</button>' +
      '</div>' +
    '</div>';

    html += '</div>';
    return html;
  }

  function refreshUnitNotesInPlace() {
    if (!activePortfolioId) return;
    var n = byPortfolioId(activePortfolioId);
    if (!n) return;
    // Invalidate cache so we re-fetch fresh data
    delete unitNotesCache[n.id];
    loadUnitNotes(n.id).then(function (unitNotesData) {
      if (activePortfolioId !== n.id) return;
      // Replace ONLY pinned-banner and unit-notes-log / unit-prior-weeks.
      // Textareas (data-field="note", data-field="action") live inside
      // .wo-card children that are NOT .unit-notes-log or .unit-prior-weeks.
      renderPinnedBanner(n, unitNotesData);
      var pw = priorWeeksCache[n.id] || [];
      renderUnitNoteSections(n, pw, unitNotesData);
    });
  }

  function selectPortfolio(id) {
    activePortfolioId = id;
    activeRecipientEmail = null;
    dirty = false;
    renderPortfolioList();
    var n = byPortfolioId(id);
    if (n) renderPortfolioDetail(n);
  }

  // --- Recipients list rendering (Part B) ---
  function sendCounts() {
    var c = { all: recipients.length, ready: 0, 'not-ready': 0, sent: 0 };
    recipients.forEach(function (r) {
      if (r.is_sent) c.sent++;
      else if (r.all_approved) c.ready++;
      else c['not-ready']++;
    });
    $('sn-all').textContent = c.all;
    $('sn-ready').textContent = c.ready;
    $('sn-not-ready').textContent = c['not-ready'];
    $('sn-sent').textContent = c.sent;
    $('draft-count').textContent = c.all + ' recipient' + (c.all === 1 ? '' : 's');
  }

  function filteredRecipients() {
    if (sendFilter === 'all') return recipients;
    if (sendFilter === 'ready') return recipients.filter(function (r) { return r.all_approved && !r.is_sent; });
    if (sendFilter === 'not-ready') return recipients.filter(function (r) { return !r.all_approved && !r.is_sent; });
    if (sendFilter === 'sent') return recipients.filter(function (r) { return r.is_sent; });
    return recipients;
  }

  function renderRecipientList() {
    sendCounts();
    var list = filteredRecipients();
    var el = $('note-list');
    if (!list.length) { el.innerHTML = '<div class="list-empty">No recipients match this filter.</div>'; return; }
    el.innerHTML = list.map(function (r) {
      var statusClass, statusText;
      if (r.is_sent) { statusClass = 'sent'; statusText = 'sent'; }
      else if (r.all_approved) { statusClass = 'ready'; statusText = 'ready'; }
      else { statusClass = 'not-ready'; statusText = 'not ready'; }

      var gating = r.portfolios.filter(function (p) { return p.status !== 'approved'; });
      var gatingText = gating.length > 0 ? gating.map(function (p) { return p.name; }).join(', ') : '';

      return '<div class="row' + (r.recipient_email === activeRecipientEmail ? ' active' : '') + '" data-email="' + esc(r.recipient_email) + '">' +
        '<div class="row-top">' +
          '<div><div class="row-name">' + esc(r.owner_name) + '</div>' +
          '<div class="row-owners">' + esc(r.recipient_email) + '</div></div>' +
          '<span class="badge badge-' + statusClass + '">' + statusText + '</span>' +
        '</div>' +
        '<div class="row-foot">' +
          '<span class="row-meta">' +
            '<span>' + r.portfolio_count + ' portfolio' + (r.portfolio_count === 1 ? '' : 's') + '</span>' +
            (gatingText ? '<span style="color:var(--orange)">&middot; waiting: ' + esc(gatingText) + '</span>' : '') +
          '</span>' +
          '<span class="row-actions">' +
            (r.all_approved && !r.is_sent && isStandardWeek() ? '<button class="btn btn-send btn-sm" data-act="send-recip" data-email="' + esc(r.recipient_email) + '">Send</button>' : '') +
          '</span>' +
        '</div>' +
      '</div>';
    }).join('');
  }

  function byRecipientEmail(email) {
    for (var i = 0; i < recipients.length; i++) {
      if (recipients[i].recipient_email === email) return recipients[i];
    }
    return null;
  }

  function renderRecipientDetail(r) {
    $('detail-placeholder').style.display = 'none';
    $('portfolio-detail').classList.remove('show');
    $('recipient-detail').classList.add('show');

    $('recip-title').textContent = r.owner_names ? r.owner_names.join(', ') : r.owner_name;
    $('recip-email').textContent = r.recipient_email;

    var statusClass, statusText;
    if (r.is_sent) { statusClass = 'sent'; statusText = 'sent'; }
    else if (r.all_approved) { statusClass = 'ready'; statusText = 'ready'; }
    else { statusClass = 'not-ready'; statusText = 'not ready'; }

    var st = $('recip-status');
    st.className = 'badge badge-' + statusClass;
    st.textContent = statusText;

    $('recip-meta').textContent = formatWeek(periodStart, periodEnd) + ' \u00b7 ' +
      r.portfolio_count + ' portfolio' + (r.portfolio_count === 1 ? '' : 's');

    // Load assembled preview
    $('recip-scroll').innerHTML = '<div class="list-empty">Loading preview...</div>';
    var stdWeek = isStandardWeek();
    $('recip-send-btn').disabled = !stdWeek || !r.all_approved;
    $('recip-send-btn').textContent = r.is_sent ? 'Resend' : 'Send';
    $('test-send-btn').disabled = !stdWeek;
    if (!stdWeek) {
      $('recip-send-btn').title = WEEK_HINT;
    } else if (r.is_sent) {
      $('recip-send-btn').title = 'This recipient was already sent \u2014 resending will overwrite the original record';
    } else {
      $('recip-send-btn').title = '';
    }
    $('test-send-btn').title = stdWeek ? '' : WEEK_HINT;

    VestaAPI.get('/reports/leasing-sends/recipients/' + encodeURIComponent(r.recipient_email) + '/preview?week=' + weekTuesday())
      .then(function (preview) {
        var gating = (preview.portfolios || []).filter(function (p) { return p.status !== 'approved'; });
        var gatingHtml = '';
        if (gating.length > 0) {
          gatingHtml = '<div class="pf" style="border-color:var(--orange)">' +
            '<div class="block"><div class="block-label" style="color:var(--orange)">Gating portfolios</div>' +
            '<ul class="gating-list">' +
            gating.map(function (p) { return '<li>' + esc(p.name) + ' <span class="badge badge-' + p.status + '">' + p.status + '</span></li>'; }).join('') +
            '</ul></div></div>';
        }

        var metaLine = '';
        if (preview.unit_count != null) {
          metaLine = '<div class="wo-meta" style="margin-bottom:8px;">' + preview.unit_count + ' unit' + (preview.unit_count === 1 ? '' : 's') + '</div>';
        }

        $('recip-scroll').innerHTML =
          gatingHtml +
          '<div class="assembled-preview">' +
            '<h3>Email preview (as sent)</h3>' +
            metaLine +
            '<div class="assembled-section">' + (preview.body_html || '<em>No content</em>') + '</div>' +
          '</div>';
      })
      .catch(function (e) {
        $('recip-scroll').innerHTML = '<div class="list-empty">Error loading preview: ' + esc(e.message) + '</div>';
      });
  }

  function selectRecipient(email) {
    activeRecipientEmail = email;
    activePortfolioId = null;
    renderRecipientList();
    var r = byRecipientEmail(email);
    if (r) renderRecipientDetail(r);
  }

  // --- Tab switching ---
  function renderCurrentTab() {
    syncWeekActions();
    if (currentTab === 'portfolios') {
      $('portfolio-controls').style.display = '';
      $('send-controls').style.display = 'none';
      $('left-title').textContent = 'Leasing notes';
      renderPortfolioList();
      if (activePortfolioId) {
        var n = byPortfolioId(activePortfolioId);
        if (n) renderPortfolioDetail(n);
      }
    } else {
      $('portfolio-controls').style.display = 'none';
      $('send-controls').style.display = '';
      $('left-title').textContent = 'Review & Send';
      renderRecipientList();
      if (activeRecipientEmail) {
        var r = byRecipientEmail(activeRecipientEmail);
        if (r) renderRecipientDetail(r);
      }
    }
  }

  $('tab-bar').addEventListener('click', function (e) {
    var btn = e.target.closest('.tab-btn'); if (!btn) return;
    var tab = btn.getAttribute('data-tab');
    if (tab === currentTab) return;
    currentTab = tab;
    Array.prototype.forEach.call($('tab-bar').querySelectorAll('.tab-btn'), function (b) { b.classList.remove('active'); });
    btn.classList.add('active');
    // Reset selection and detail
    activePortfolioId = null;
    activeRecipientEmail = null;
    $('portfolio-detail').classList.remove('show');
    $('recipient-detail').classList.remove('show');
    $('detail-placeholder').style.display = 'flex';
    renderCurrentTab();
  });

  // --- Portfolio chip filters ---
  $('chips').addEventListener('click', function (e) {
    var c = e.target.closest('.chip'); if (!c) return;
    Array.prototype.forEach.call($('chips').querySelectorAll('.chip'), function (x) { x.classList.remove('active'); });
    c.classList.add('active');
    portfolioFilter = c.getAttribute('data-filter');
    renderPortfolioList();
  });

  // --- Send chip filters ---
  $('send-chips').addEventListener('click', function (e) {
    var c = e.target.closest('.chip'); if (!c) return;
    Array.prototype.forEach.call($('send-chips').querySelectorAll('.chip'), function (x) { x.classList.remove('active'); });
    c.classList.add('active');
    sendFilter = c.getAttribute('data-filter');
    renderRecipientList();
  });

  // --- List click handlers ---
  $('note-list').addEventListener('click', function (e) {
    // Inline action buttons
    var act = e.target.closest('[data-act]');
    if (act) {
      e.stopPropagation();
      var action = act.getAttribute('data-act');
      if (action === 'approve') {
        var id = parseInt(act.getAttribute('data-id'), 10);
        approveNote(id);
      }
      if (action === 'unapprove') {
        var id = parseInt(act.getAttribute('data-id'), 10);
        unapproveNote(id);
      }
      if (action === 'send-recip') {
        var email = act.getAttribute('data-email');
        sendRecipient(email);
      }
      return;
    }
    // Row selection
    var row = e.target.closest('.row');
    if (!row) return;
    if (currentTab === 'portfolios') {
      var id = parseInt(row.getAttribute('data-id'), 10);
      if (id) selectPortfolio(id);
    } else {
      var email = row.getAttribute('data-email');
      if (email) selectRecipient(email);
    }
  });

  // --- Portfolio actions ---
  function approveNote(id) {
    VestaAPI.post('/reports/leasing-notes/' + id + '/approve', {})
      .then(function () { toast('Approved.', 'ok'); return loadAll(); })
      .catch(function (e) { toast('Approve failed: ' + e.message, 'warn'); });
  }

  $('approve-btn').addEventListener('click', function () {
    if (activePortfolioId) approveNote(activePortfolioId);
  });

  function unapproveNote(id) {
    VestaAPI.post('/reports/leasing-notes/' + id + '/unapprove', {})
      .then(function () { toast('Unapproved.', 'ok'); return loadAll(); })
      .catch(function (e) { toast('Unapprove failed: ' + e.message, 'warn'); });
  }

  $('unapprove-btn').addEventListener('click', function () {
    if (activePortfolioId) unapproveNote(activePortfolioId);
  });

  $('delete-btn').addEventListener('click', function () {
    if (!activePortfolioId) return;
    if (!confirm('Delete this leasing note?')) return;
    VestaAPI.delete('/reports/leasing-notes/' + activePortfolioId)
      .then(function () {
        activePortfolioId = null;
        $('portfolio-detail').classList.remove('show');
        $('detail-placeholder').style.display = 'flex';
        toast('Deleted.', 'ok');
        return loadAll();
      })
      .catch(function (e) { toast('Delete failed: ' + e.message, 'warn'); });
  });

  $('save-btn').addEventListener('click', function () {
    if (!activePortfolioId) return;
    var edits = {};
    var actions = {};
    var noteEls = $('detail-scroll').querySelectorAll('textarea[data-field="note"]');
    var actionEls = $('detail-scroll').querySelectorAll('textarea[data-field="action"]');
    Array.prototype.forEach.call(noteEls, function (el) {
      // Only send units whose text actually changed from the loaded value.
      // Clearing a textarea to empty sends "" — the API treats that as
      // "delete the override and revert to the AI text". This is intentional:
      // the user is saying "I don't want a custom edit for this unit."
      if (el.value !== el._orig) edits[el.getAttribute('data-uid')] = el.value;
    });
    Array.prototype.forEach.call(actionEls, function (el) {
      if (el.value !== el._orig) actions[el.getAttribute('data-uid')] = el.value;
    });
    if (!Object.keys(edits).length && !Object.keys(actions).length) {
      toast('No changes to save.'); return;
    }
    VestaAPI.put('/reports/leasing-notes/' + activePortfolioId, {
      edits: edits,
      recommended_actions: actions
    })
      .then(function () {
        dirty = false;
        toast('Saved.', 'ok');
        // Full reload to update list badges + chips
        return loadAll();
      })
      .catch(function (e) {
        // On 422 the API returns {error, unmatched} and saves nothing.
        // Surface the error in a toast and leave textareas as the user left them.
        toast('Save failed: ' + (e.message || 'Unknown error'), 'warn');
      });
  });

  $('copy-btn').addEventListener('click', function () {
    var parts = [];
    var cards = $('detail-scroll').querySelectorAll('.pf[data-uid]');
    Array.prototype.forEach.call(cards, function (card) {
      var label = card.querySelector('.block-label');
      var noteEl = card.querySelector('textarea[data-field="note"]');
      var actionEl = card.querySelector('textarea[data-field="action"]');
      var heading = label ? label.textContent.trim() : '';
      var note = noteEl ? noteEl.value.trim() : '';
      var action = actionEl ? actionEl.value.trim() : '';
      if (note || action) {
        var block = heading ? heading + '\n' : '';
        if (action) block += 'Action: ' + action + '\n';
        if (note) block += note;
        parts.push(block.trim());
      }
    });
    if (parts.length) {
      navigator.clipboard.writeText(parts.join('\n\n')).then(function () { toast('Copied to clipboard.', 'ok'); });
    }
  });

  // --- Unit note mutations (delegated on detail-scroll) ---
  $('detail-scroll').addEventListener('click', function (e) {
    var actionBtn = e.target.closest('[data-unit-note-action]');
    if (actionBtn) {
      var action = actionBtn.getAttribute('data-unit-note-action');
      var unitNoteId = actionBtn.getAttribute('data-unit-note-id');
      var url = '/reports/leasing-unit-notes/' + unitNoteId + '/' + action;
      VestaAPI.post(url, {}).then(function () {
        refreshUnitNotesInPlace();
      }).catch(function (err) { toast(action + ' failed: ' + err.message, 'warn'); });
      return;
    }

    var addBtn = e.target.closest('[data-add-note-submit]');
    if (addBtn) {
      var uid = addBtn.getAttribute('data-add-note-submit');
      var ta = $('detail-scroll').querySelector('textarea[data-add-note-uid="' + uid + '"]');
      var body = (ta ? ta.value : '').trim();
      if (!body) { toast('Note body is required.', 'warn'); return; }
      var pinCb = $('detail-scroll').querySelector('input[data-add-pin-uid="' + uid + '"]');
      var isPinned = pinCb ? pinCb.checked : false;
      VestaAPI.post('/reports/leasing-notes/' + activePortfolioId + '/unit-notes', {
        unit_id: parseInt(uid, 10),
        body: body,
        is_pinned: isPinned
      }).then(function () {
        toast('Note added.', 'ok');
        refreshUnitNotesInPlace();
      }).catch(function (err) { toast('Add note failed: ' + err.message, 'warn'); });
      return;
    }
  });

  $('approve-all-btn').addEventListener('click', function () {
    var wk = weekTuesday();
    if (!wk) { toast(WEEK_HINT); return; }
    var c = portfolioCounts();
    $('approve-all-draft-n').textContent = c.draft;
    $('approve-all-already-n').textContent = c.approved;
    $('approve-all-modal').classList.add('show');
  });

  $('approve-all-cancel').addEventListener('click', function () {
    $('approve-all-modal').classList.remove('show');
  });

  $('approve-all-confirm').addEventListener('click', function () {
    $('approve-all-modal').classList.remove('show');
    var wk = weekTuesday();
    if (!wk) return;
    VestaAPI.post('/reports/leasing-notes/approve-all?week=' + wk, {})
      .then(function (r) {
        var msg = (r.approved || 0) + ' note(s) approved.';
        if (r.skipped_empty) msg += ' ' + r.skipped_empty + ' skipped (no content).';
        toast(msg, r.skipped_empty ? 'warn' : 'ok');
        return loadAll();
      })
      .catch(function (e) { toast('Approve all failed: ' + e.message, 'warn'); });
  });

  $('approve-all-modal').addEventListener('click', function (e) { if (e.target === this) $('approve-all-modal').classList.remove('show'); });

  $('unapprove-all-btn').addEventListener('click', function () {
    var wk = weekTuesday();
    if (!wk) { toast(WEEK_HINT); return; }
    VestaAPI.post('/reports/leasing-notes/unapprove-all?week=' + wk, {})
      .then(function (r) {
        toast((r.unapproved || 0) + ' note(s) unapproved.', 'ok');
        return loadAll();
      })
      .catch(function (e) { toast('Unapprove all failed: ' + e.message, 'warn'); });
  });

  $('delete-all-btn').addEventListener('click', function () {
    var wk = weekTuesday();
    if (!wk) { toast(WEEK_HINT); return; }
    if (!confirm('Delete all draft leasing notes for this week?')) return;
    VestaAPI.post('/reports/leasing-notes/delete-all?week=' + wk, {})
      .then(function (r) {
        activePortfolioId = null;
        $('portfolio-detail').classList.remove('show');
        $('detail-placeholder').style.display = 'flex';
        toast((r.deleted || 0) + ' note(s) deleted.', 'ok');
        return loadAll();
      })
      .catch(function (e) { toast('Delete all failed: ' + e.message, 'warn'); });
  });

  // --- Recipient send actions ---
  function sendRecipient(email, resend) {
    var wk = weekTuesday();
    if (!wk) { toast(WEEK_HINT); return; }
    setStatus('running', (resend ? 'Resending' : 'Sending') + ' to ' + email + '...');

    var payload = resend ? { resend: true } : {};
    VestaAPI.postAllowError('/reports/leasing-sends/recipients/' + encodeURIComponent(email) + '/send?week=' + wk, payload)
      .then(function (result) {
        if (result.ok) {
          setStatus('done', 'Sent to ' + email + '.');
          toast(result.data.message || 'Sent.', 'ok');
          return loadAll();
        }
        // 409 with already_sent — confirm before resending
        if (result.status === 409 && result.data.already_sent) {
          setStatus('idle', 'Ready.');
          var sentDate = result.data.sent_at ? new Date(result.data.sent_at).toLocaleString() : 'unknown date';
          var msg = 'This email was already sent to ' + email + ' on ' + sentDate + '.\n\n' +
            'Resending will overwrite the record of that first send.\n\nResend anyway?';
          if (confirm(msg)) {
            sendRecipient(email, true);
          }
          return;
        }
        setStatus('warn', 'Send failed.');
        toast('Send failed: ' + (result.data.error || result.data.message || 'Unknown error'), 'warn');
      })
      .catch(function (e) {
        setStatus('warn', 'Send failed.');
        toast('Send failed: ' + e.message, 'warn');
      });
  }

  $('recip-send-btn').addEventListener('click', function () {
    if (activeRecipientEmail) sendRecipient(activeRecipientEmail);
  });

  $('test-send-btn').addEventListener('click', function () {
    if (!activeRecipientEmail) return;
    var wk = weekTuesday();
    if (!wk) { toast(WEEK_HINT); return; }
    setStatus('running', 'Sending test email...');
    VestaAPI.post('/reports/leasing-sends/recipients/' + encodeURIComponent(activeRecipientEmail) + '/test-send?week=' + wk, {})
      .then(function (r) {
        setStatus('done', r.message || 'Test sent.');
        toast(r.message || 'Test sent.', 'ok');
      })
      .catch(function (e) { setStatus('warn', 'Test send failed.'); toast('Test send failed: ' + e.message, 'warn'); });
  });

  $('send-all-ready-btn').addEventListener('click', function () {
    var wk = weekTuesday();
    if (!wk) { toast(WEEK_HINT); return; }
    if (!confirm('Send to all ready recipients?')) return;
    setStatus('running', 'Sending to all ready recipients...');
    VestaAPI.post('/reports/leasing-sends/send-all?week=' + wk, {})
      .then(function (r) {
        setStatus('done', (r.sent || 0) + ' sent, ' + (r.failed || 0) + ' failed, ' + (r.skipped || 0) + ' skipped.');
        toast((r.sent || 0) + ' email(s) sent.', 'ok');
        return loadAll();
      })
      .catch(function (e) { setStatus('warn', 'Send all failed.'); toast('Send all failed: ' + e.message, 'warn'); });
  });

  // --- Generate ---
  function openGenerateConfirm() {
    var rebuild = 0, safe = 0;
    portfolioNotes.forEach(function (n) { if (n.status === 'approved') safe++; else rebuild++; });
    $('gen-rebuild-n').textContent = rebuild;
    $('gen-safe-n').textContent = safe;
    $('gen-modal-title').textContent = 'Generate leasing notes for ' + formatWeek(periodStart, periodEnd) + '?';
    $('gen-scope-note').style.display = $('portfolio-name-input').value.trim() ? '' : 'none';
    $('gen-modal').classList.add('show');
  }
  function closeGenerateConfirm() { $('gen-modal').classList.remove('show'); }

  function doGenerate() {
    if (!periodStart || !periodEnd) {
      toast('Set both start and end dates before generating.', 'warn');
      return;
    }
    closeGenerateConfirm();
    setStatus('running', 'Starting generation...');
    $('generate').disabled = true;
    VestaAPI.post('/reports/leasing-notes/generate', {
      start_date: periodStart,
      end_date: periodEnd,
      dry_run: $('dry-run-check').checked,
      portfolio_name: $('portfolio-name-input').value,
      build_snapshots: $('build-snapshots-check').checked,
    })
      .then(function () { pollProgress(); })
      .catch(function (e) {
        syncGenerateButton();
        setStatus('warn', 'Generation failed: ' + e.message);
        toast('Generation failed: ' + e.message, 'warn');
      });
  }

  function pollProgress() {
    var pName = $('portfolio-name-input').value;
    var url = '/reports/leasing-notes/progress?start_date=' + periodStart + '&end_date=' + periodEnd;
    if (pName) url += '&portfolio_name=' + encodeURIComponent(pName);
    var poll = setInterval(function () {
      VestaAPI.get(url)
        .then(function (d) {
          // Phase-1 failure — surface error and stop.
          if (d.error) {
            clearInterval(poll);
            syncGenerateButton();
            setStatus('error', 'Data refresh failed: ' + d.error);
            hideProgressBar();
            return;
          }

          var phase = d.phase || 'notes';

          if (phase === 'snapshots') {
            // Indeterminate — no per-unit count from snapshot_services events
            setStatus('running', 'Refreshing leasing data\u2026');
          } else {
            var pct = d.total > 0 ? Math.round(d.generated / d.total * 100) : 0;
            setStatus('running', 'Writing notes\u2026 ' + d.generated + ' of ' + d.total + ' (' + pct + '%)');
            updateProgressBar(pct);
          }

          if (!d.running) {
            clearInterval(poll);
            syncGenerateButton();
            setStatus('done', d.generated > 0
              ? 'Generation complete \u2014 ' + d.generated + ' of ' + d.total + ' portfolios.'
              : 'Done \u2014 no portfolios had leasing activity this period.');
            updateProgressBar(100);
            setTimeout(function () { hideProgressBar(); loadAll(); }, 800);
          }
        })
        .catch(function () { /* keep polling */ });
    }, 2500);
  }

  function updateProgressBar(pct) {
    var bar = $('gen-progress');
    if (!bar) return;
    bar.style.display = '';
    bar.querySelector('.progress-fill').style.width = pct + '%';
  }
  function hideProgressBar() {
    var bar = $('gen-progress');
    if (bar) bar.style.display = 'none';
  }

  $('generate').addEventListener('click', openGenerateConfirm);
  $('gen-cancel').addEventListener('click', closeGenerateConfirm);
  $('gen-confirm').addEventListener('click', doGenerate);
  $('gen-modal').addEventListener('click', function (e) { if (e.target === this) closeGenerateConfirm(); });
  document.addEventListener('keydown', function (e) { if (e.key === 'Escape') closeGenerateConfirm(); });

  // --- Period controls ---
  $('period-start').addEventListener('change', function () {
    periodStart = this.value;
    syncGenerateButton();
    syncWeekActions();
    if (periodStart && periodEnd) loadAll();
  });
  $('period-end').addEventListener('change', function () {
    periodEnd = this.value;
    syncGenerateButton();
    syncWeekActions();
    if (periodStart && periodEnd) loadAll();
  });
  $('prev-week').addEventListener('click', function () { shiftPeriod(-7); });
  $('next-week').addEventListener('click', function () { shiftPeriod(7); });

  // --- Init ---
  syncInputs();
  syncGenerateButton();
  syncWeekActions();
  loadAll().then(function () { setStatus('idle', 'Ready.'); });

})();
