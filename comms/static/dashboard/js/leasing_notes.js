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

  function loadAll() {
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

  function renderPortfolioDetail(n) {
    $('detail-placeholder').style.display = 'none';
    $('recipient-detail').classList.remove('show');
    $('portfolio-detail').classList.add('show');

    $('note-title').textContent = n.portfolio_name;
    $('note-addr').textContent = n.property_count + ' propert' + (n.property_count === 1 ? 'y' : 'ies');
    var ownerCount = n.owners ? n.owners.length : 0;
    var meta = formatWeek(periodStart, periodEnd) + ' \u00b7 ' + ownerCount + ' owner' + (ownerCount === 1 ? '' : 's');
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

    // Read-only HTML preview (editing is step 6)
    $('detail-scroll').innerHTML =
      '<div class="pf"><div class="block">' +
      (n.notes_html || '<div class="wo-empty">No content for this note.</div>') +
      '</div></div>';

    $('approve-btn').style.display = (n.status === 'draft') ? '' : 'none';
    $('unapprove-btn').style.display = (n.status === 'approved') ? '' : 'none';
    $('delete-btn').style.display = (n.status === 'draft') ? '' : 'none';
    // Save and copy hidden — editing is step 6
    $('save-btn').style.display = 'none';
    $('copy-btn').style.display = 'none';
  }

  function selectPortfolio(id) {
    activePortfolioId = id;
    activeRecipientEmail = null;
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

    // Placeholder — send preview is step 6
    $('recip-scroll').innerHTML = '<div class="list-empty">Recipient preview coming soon.</div>';
    $('recip-send-btn').disabled = true;
    $('test-send-btn').disabled = true;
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

  // --- Generate ---
  function openGenerateConfirm() {
    var rebuild = 0, safe = 0;
    portfolioNotes.forEach(function (n) { if (n.status === 'approved') safe++; else rebuild++; });
    $('gen-rebuild-n').textContent = rebuild;
    $('gen-safe-n').textContent = safe;
    $('gen-modal-title').textContent = 'Generate leasing notes for ' + formatWeek(periodStart, periodEnd) + '?';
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
          var pct = d.total > 0 ? Math.round(d.generated / d.total * 100) : 0;
          setStatus('running', d.generated + ' of ' + d.total + ' (' + pct + '%)');
          updateProgressBar(pct);
          if (!d.running || d.generated >= d.total) {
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
