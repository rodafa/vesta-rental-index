"""
Chronological feed builder for the monthly owner note.

Pure module — no Django imports, no DB access.
Imports only the standard library and maintenance.work_order_dates.
"""
import datetime
import math
import re
from dataclasses import dataclass, field

from integrations.utils import display_unit_number
from maintenance.work_order_dates import completed_event_date, cancelled_event_date


# ---------------------------------------------------------------------------
# Recommendation detector (moved from comms/services.py)
# ---------------------------------------------------------------------------

_RECOMMENDATION_RE = re.compile(
    r"recommend|suggest|advise|should\s+(?:be\s+)?replac|"
    r"needs?\s+(?:to\s+be\s+)?replac|consider\s+replac",
    re.IGNORECASE,
)


def _contains_recommendation(text):
    """Return True when a work-performed note contains a tech recommendation."""
    return bool(_RECOMMENDATION_RE.search(text))


# ---------------------------------------------------------------------------
# FeedEvent dataclass
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FeedEvent:
    date: str | None          # "YYYY-MM-DD" or None
    address: str
    unit_number: str
    kind: str
    fact_text: str
    state: str                # "done" | "open" | "standing" | "deferred"
    source: str               # "mason" | "leadsimple" | "lease" | "leasing"
    key: str                  # dedup key
    since: str | None = None  # "YYYY-MM-DD" for watching pointers
    unit_id: int | None = None          # core.Unit PK when resolvable
    scheduled_date: str | None = None   # "YYYY-MM-DD" for open Mason WOs
    metadata: dict | None = None         # structured data for deterministic rendering

    @property
    def location(self):
        if self.unit_number:
            return f"{self.address} - {self.unit_number}"
        return self.address


# ---------------------------------------------------------------------------
# Mason key helper
# ---------------------------------------------------------------------------

def _mason_key(fact):
    """Stable dedup key for a Mason work order fact.

    Uses rentvine_id when present; falls back to address|unit|description
    so two WOs with the same description on different units never collide.
    """
    rv_id = fact.get("rentvine_id")
    if rv_id:
        return f"mason:{rv_id}"
    address = fact.get("address", "")
    unit_number = fact.get("unit_number", "")
    desc = fact.get("description", "")
    return f"mason:{address}|{unit_number}|{desc}"


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------

def _shorten(text, limit=60):
    """Cut text at the last space at or before *limit*, never mid-word."""
    if len(text) <= limit:
        return text
    if text[limit] != " ":
        space = text.rfind(" ", 0, limit)
        if space > 0:
            return text[:space]
    return text[:limit]


def _humanize_category(value):
    """Turn a Mason vendorType into a human-readable category, or ''."""
    if not isinstance(value, str) or not value:
        return ""
    if value.lower() in {"none", "other_specify", "other", "unknown"}:
        return ""
    return " ".join(value.replace("_", " ").split())


# ---------------------------------------------------------------------------
# Normalizers
# ---------------------------------------------------------------------------

def from_mason_fact(fact, bucket, text_index=None):
    """Normalize a Mason maintenance fact dict into a FeedEvent.

    bucket: "completed", "deferred", or "open".
    """
    address = fact.get("address", "")
    unit_number = fact.get("unit_number", "")
    key = _mason_key(fact)
    category = _humanize_category(fact.get("category"))
    desc = fact.get("description", "")

    if bucket == "completed":
        event_date = completed_event_date(fact)
        created_at = fact.get("created_at")
        cost = fact.get("cost")

        mft = maintenance_fact_text(
            fact.get("work_order_number"), event_date, category, text_index,
            require_matching_date=True,
            description=desc,
        )
        parts = [mft]
        if created_at:
            parts.append(f"reported {created_at}")
        if cost is not None:
            parts.append(f"cost: ${cost:,.2f}")

        return FeedEvent(
            date=event_date,
            address=address,
            unit_number=unit_number,
            kind="completed",
            fact_text=" | ".join(parts),
            state="done",
            source="mason",
            key=key,
            unit_id=fact.get("unit_id"),
        )

    elif bucket == "deferred":
        event_date = cancelled_event_date(fact)
        reason = _shorten(fact.get("cancel_reason", ""), 100)
        mft = maintenance_fact_text(
            fact.get("work_order_number"), event_date, category, text_index,
            title_only=True,
            description=desc,
        )
        text = mft
        if reason:
            text = f"{mft} — {reason}"

        return FeedEvent(
            date=event_date,
            address=address,
            unit_number=unit_number,
            kind="deferred",
            fact_text=text,
            state="deferred",
            source="mason",
            key=key,
            unit_id=fact.get("unit_id"),
        )

    else:  # open
        created_at = fact.get("created_at")
        status = fact.get("status", "open")
        sched = fact.get("scheduled_date")
        open_since = fact.get("open_since", "")
        event_date = created_at or open_since or None

        mft = maintenance_fact_text(
            fact.get("work_order_number"), event_date, category, text_index,
            description=desc,
        )
        parts = [mft]
        parts.append(f"status: {status}")
        if sched:
            parts.append(f"scheduled {sched}")

        return FeedEvent(
            date=event_date,
            address=address,
            unit_number=unit_number,
            kind="open",
            fact_text=" | ".join(parts),
            state="open",
            source="mason",
            key=key,
            unit_id=fact.get("unit_id"),
            scheduled_date=fact.get("scheduled_date"),
        )


def recommendation_event(fact, text_index=None):
    """Return a Watching-only FeedEvent for a tech recommendation, or None.

    Only produces an event for COMPLETED Mason facts whose
    work_performed_note triggers _contains_recommendation.
    """
    note = fact.get("work_performed_note", "")
    if not note or not _contains_recommendation(note):
        return None
    address = fact.get("address", "")
    unit_number = fact.get("unit_number", "")
    key = _mason_key(fact)
    label = _shorten(maintenance_fact_text(
        fact.get("work_order_number"), None,
        _humanize_category(fact.get("category")), text_index,
        title_only=True,
    ), 60)
    return FeedEvent(
        date=None,
        address=address,
        unit_number=unit_number,
        kind="tech_recommendation",
        fact_text=f'from {label}: "{note}"',
        state="standing",
        source="mason",
        key=f"{key}:rec",
        unit_id=fact.get("unit_id"),
    )


def from_process_fact(fact, category=""):
    """Normalize a LeadSimple pipeline process fact dict into a FeedEvent."""
    address = fact.get("address", "")
    unit_number = display_unit_number(fact.get("unit_number", ""), address)
    process_id = fact.get("process_id", "")
    category = category or fact.get("category", "")
    stage_name = fact.get("stage_name", "")
    status_line = fact.get("status_line", "")
    created_at = fact.get("created_at")
    closed_at = fact.get("closed_at")
    activity_band = fact.get("activity_band", "")
    fragments = fact.get("surfaced_fragments", [])

    parts = [status_line] if status_line else [f"{category}: {stage_name}"]
    if activity_band:
        parts.append(activity_band)
    if fragments:
        parts.extend(fragments)

    fact_text = f"[{process_id}] " + " | ".join(parts)

    if closed_at:
        # Closed process — extract date portion
        event_date = closed_at[:10] if len(closed_at) >= 10 else closed_at
        return FeedEvent(
            date=event_date,
            address=address,
            unit_number=unit_number,
            kind=category,
            fact_text=fact_text,
            state="done",
            source="leadsimple",
            key=f"process:{process_id}",
            unit_id=fact.get("unit_id"),
        )
    else:
        # Open process — created_at as event date
        event_date = None
        since = None
        if created_at:
            event_date = created_at[:10] if len(created_at) >= 10 else created_at
            since = event_date
        return FeedEvent(
            date=event_date,
            address=address,
            unit_number=unit_number,
            kind=category,
            fact_text=fact_text,
            state="open",
            source="leadsimple",
            key=f"process:{process_id}",
            since=since,
            unit_id=fact.get("unit_id"),
        )


def from_lease_fact(fact, group):
    """Normalize a lease fact dict into a FeedEvent.

    group: "dated" (from dated_events) or "standing" (from standing_situations).
    """
    address = fact.get("address", "")
    unit_number = fact.get("unit_number", "")

    if group == "dated":
        kind = fact.get("type", "")
        event_date = fact.get("date")
        if event_date is not None:
            event_date = str(event_date)

        return FeedEvent(
            date=event_date,
            address=address,
            unit_number=unit_number,
            kind=kind,
            fact_text=kind.replace("_", " "),
            state="done",
            source="lease",
            key=f"lease:{address}:{unit_number}:{kind}",
            unit_id=fact.get("unit_id"),
        )
    else:
        # Standing situation
        kind = fact.get("type", "")
        notice_date = fact.get("notice_date")
        expected = fact.get("expected_move_out_date")
        rent = fact.get("rent_amount")

        parts = [kind.replace("_", " ")]
        if notice_date:
            parts.append(f"notice {notice_date}")
        if expected:
            parts.append(f"expected move-out {expected}")
        if rent is not None:
            parts.append(f"rent ${rent:,.2f}")

        return FeedEvent(
            date=None,
            address=address,
            unit_number=unit_number,
            kind=kind,
            fact_text=" | ".join(parts),
            state="standing",
            source="lease",
            key=f"lease:{address}:{unit_number}:{kind}",
            unit_id=fact.get("unit_id"),
        )


# ---------------------------------------------------------------------------
# Leasing snapshot helpers (pure — no Django imports)
# ---------------------------------------------------------------------------

_MONTH_ABBREV = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _resolve_display_date(display_str, period_start, period_end, past_only=False):
    """Resolve 'Nov 18' or 'Dec 4 at 2:00pm' to 'YYYY-MM-DD' using period context.

    When *past_only* is True the candidate must be <= period_end; if it falls
    after period_end the year is decremented unconditionally.  Use this for
    dates that are always in the past (e.g. since_listed_date_display).

    Returns None for any unparseable input.
    """
    if not display_str or not isinstance(display_str, str):
        return None
    # Strip " at ..." suffix (e.g. "Dec 4 at 2:00pm" -> "Dec 4")
    text = display_str.split(" at ")[0].strip()
    parts = text.split()
    if len(parts) != 2:
        return None
    month_str, day_str = parts
    month = _MONTH_ABBREV.get(month_str.lower())
    if month is None:
        return None
    try:
        day = int(day_str)
    except (ValueError, TypeError):
        return None

    try:
        pe_date = datetime.date.fromisoformat(period_end)
        ps_date = datetime.date.fromisoformat(period_start)
    except (ValueError, TypeError):
        return None

    year = pe_date.year
    try:
        candidate = datetime.date(year, month, day)
    except ValueError:
        return None

    if past_only:
        if candidate > pe_date:
            year -= 1
    else:
        if (candidate - pe_date).days > 45:
            year -= 1
        elif (ps_date - candidate).days > 45:
            year += 1

    if year != pe_date.year:
        try:
            candidate = datetime.date(year, month, day)
        except ValueError:
            return None

    return candidate.isoformat()


def _format_rent(value):
    """Format '1850.00' -> '$1,850'; '1795.50' -> '$1,795.50'. None on failure."""
    if value is None:
        return None
    try:
        amount = float(str(value).strip())
        if math.isnan(amount) or math.isinf(amount):
            return None
        if amount == int(amount):
            return f"${int(amount):,}"
        return f"${amount:,.2f}"
    except (ValueError, TypeError, OverflowError):
        return None


def _split_leasing_address(address):
    """Split 'Street - Unit X' on the first ' - ' only.

    Returns (address, unit_number). If no separator, unit_number is ''.
    """
    if not address or not isinstance(address, str):
        return ("", "")
    if " - " in address:
        left, right = address.split(" - ", 1)
        return (left, right)
    return (address, "")


def from_leasing_snapshots(weekly_snapshots, month_start, month_end):
    """Convert weekly leasing note snapshots into FeedEvents.

    Pure function — no Django imports.

    Args:
        weekly_snapshots: list of dicts, each with:
            "period_start": "YYYY-MM-DD"
            "period_end":   "YYYY-MM-DD"
            "unit_contexts": list of unit_context dicts
        month_start: "YYYY-MM-DD"
        month_end:   "YYYY-MM-DD"

    Returns:
        list of FeedEvent, sorted by (date or "", key).
    """
    if not weekly_snapshots:
        return []

    # Group (period_start, period_end, unit_ctx) by unit_id
    by_unit = {}  # unit_id -> [(period_start, period_end, ctx), ...]
    for snap in weekly_snapshots:
        ps = snap.get("period_start", "")
        pe = snap.get("period_end", "")
        for ctx in snap.get("unit_contexts") or []:
            if not isinstance(ctx, dict):
                continue
            uid = ctx.get("unit_id")
            if uid is None:
                continue
            by_unit.setdefault(uid, []).append((ps, pe, ctx))

    events = []
    seen_keys = set()

    for uid, entries in by_unit.items():
        entries.sort(key=lambda x: x[0])  # sort by period_start ascending
        latest_ps, latest_pe, latest_ctx = entries[-1]

        # Address from latest snapshot (stable across weeks for same unit)
        raw_addr = latest_ctx.get("address", "") or ""
        address, unit_number = _split_leasing_address(raw_addr)

        # (a) Price changes from ALL snapshots ──────────────────────────
        for ps, pe, ctx in entries:
            for pc in ctx.get("price_changes") or []:
                if not isinstance(pc, dict):
                    continue
                date_display = pc.get("date_display")
                resolved = _resolve_display_date(date_display, ps, pe)
                if resolved is None:
                    continue
                old_rent = _format_rent(pc.get("old_rent"))
                new_rent = _format_rent(pc.get("new_rent"))
                if not old_rent or not new_rent:
                    continue

                key = f"leasing:{uid}:listing_price_change:{resolved}"
                if key in seen_keys:
                    continue
                seen_keys.add(key)

                # Determine direction from raw numeric values
                try:
                    _old = float(str(pc.get("old_rent", "0")).replace(",", ""))
                    _new = float(str(pc.get("new_rent", "0")).replace(",", ""))
                    direction = "lowered" if _new < _old else "raised"
                except (ValueError, TypeError):
                    direction = "changed"

                events.append(FeedEvent(
                    date=resolved,
                    address=address,
                    unit_number=unit_number,
                    kind="listing_price_change",
                    fact_text=f"listing price {direction} from {old_rent} to {new_rent}",
                    state="done",
                    source="leasing",
                    key=key,
                    unit_id=uid,
                ))

        # (b) Standing status from LATEST snapshot only ─────────────────
        status = latest_ctx.get("rentengine_status")
        if status != "Available":
            continue

        advertised = _format_rent(latest_ctx.get("advertised_rent"))
        dom = latest_ctx.get("days_on_market")
        since_listed = latest_ctx.get("since_listed") or {}
        upcoming = latest_ctx.get("upcoming_tours") or []
        since_display = latest_ctx.get("since_listed_date_display")

        # Basic clauses (comma-joined)
        basic = []
        if advertised:
            basic.append(f"asking {advertised}")
        if dom is not None:
            if dom == 1:
                basic.append("1 day on market")
            else:
                basic.append(f"{dom} days on market")

        # Extended clauses (semicolon-joined)
        extended = []

        # Since-listing counts
        if since_listed and isinstance(since_listed, dict):
            sl_parts = []
            leads = since_listed.get("leads")
            if leads is not None:
                sl_parts.append(f"{leads} {'lead' if leads == 1 else 'leads'}")
            showings = since_listed.get("showings_completed")
            if showings is not None:
                sl_parts.append(
                    f"{showings} {'showing' if showings == 1 else 'showings'} completed"
                )
            apps = since_listed.get("applications_received")
            if apps is not None:
                sl_parts.append(
                    f"{apps} {'application' if apps == 1 else 'applications'}"
                )
            if sl_parts:
                extended.append("since listing: " + ", ".join(sl_parts))

        # Upcoming tours — only those dated AFTER month_end
        for tour in upcoming:
            if not isinstance(tour, str) or not tour.strip():
                continue
            tour_date = _resolve_display_date(tour, latest_ps, latest_pe)
            if tour_date is None or tour_date <= month_end:
                continue
            extended.append(f"tour {tour}")

        all_parts = []
        if basic:
            all_parts.append(", ".join(basic))
        all_parts.extend(extended)

        fact_text = "; ".join(all_parts) if all_parts else "listed"

        since_resolved = _resolve_display_date(
            since_display, latest_ps, latest_pe, past_only=True,
        )

        # Structured metadata for deterministic rendering in enrichment
        listing_meta = {}
        if advertised:
            listing_meta["asking"] = advertised
        if dom is not None:
            listing_meta["days_on_market"] = dom
        if since_listed and isinstance(since_listed, dict):
            for mkey in ("leads", "showings_completed", "applications_received"):
                val = since_listed.get(mkey)
                if val is not None:
                    listing_meta[mkey] = val

        events.append(FeedEvent(
            date=None,
            address=address,
            unit_number=unit_number,
            kind="listing_status",
            fact_text=fact_text,
            state="standing",
            source="leasing",
            key=f"leasing:{uid}:status",
            since=since_resolved,
            unit_id=uid,
            metadata=listing_meta or None,
        ))

    events.sort(key=lambda e: (e.date or "", e.key))
    return events


# ---------------------------------------------------------------------------
# Quiet roll-up (pure — no Django imports)
# ---------------------------------------------------------------------------

def compute_quiet_rollup(feed_events, watching_events, units_list):
    """
    Unit-PK arithmetic for the quiet roll-up sentence.

    Three cases per event:
      1. Resolved to a unit PK (via unit_id or string match) → remove from quiet pool
      2. Unresolved but address matches known units → remove all units at that address
      3. Unmappable (address not in roster) → suppress quiet sentence entirely

    String match: exact (address, unit_number) first, then single-unit-property fallback.

    Returns: {"remaining": int, "suppress": bool, "unresolved_events": list}
    """
    from collections import defaultdict

    all_pks = {u["unit_id"] for u in units_list if u.get("unit_id") is not None}
    quiet_pool = set(all_pks)
    suppress = False
    unresolved = []

    # Build lookup indexes from the unit roster
    pk_by_addr_unit = {}
    pks_by_addr = defaultdict(set)
    for u in units_list:
        pk = u.get("unit_id")
        if pk is None:
            continue
        pk_by_addr_unit[(u["address"], u.get("unit_number", ""))] = pk
        pks_by_addr[u["address"]].add(pk)

    for ev in list(feed_events) + list(watching_events):
        addr = getattr(ev, "address", "")
        unit_num = getattr(ev, "unit_number", "")

        # Try unit_id first
        pk = getattr(ev, "unit_id", None)
        if pk is not None and pk in all_pks:
            quiet_pool.discard(pk)
            continue

        # String match: exact, then single-unit fallback
        matched = pk_by_addr_unit.get((addr, unit_num))
        if matched is None:
            addr_pks = pks_by_addr.get(addr, set())
            if len(addr_pks) == 1:
                matched = next(iter(addr_pks))

        if matched is not None:
            quiet_pool.discard(matched)                      # case 1
        elif pks_by_addr.get(addr):
            for p in pks_by_addr[addr]:                      # case 2
                quiet_pool.discard(p)
        else:
            suppress = True                                   # case 3
            unresolved.append({
                "address": addr,
                "unit_number": unit_num,
                "source": getattr(ev, "source", ""),
                "kind": getattr(ev, "kind", ""),
            })

    return {
        "remaining": 0 if suppress else len(quiet_pool),
        "suppress": suppress,
        "unresolved_events": unresolved,
    }


def is_portfolio_quiet(feed_events, watching_events, quiet_rollup,
                       pipeline_data, mason_maintenance, mason_available,
                       orphaned_blocking_count=0):
    """
    Return True only when a portfolio has genuinely nothing to report.

    All seven conditions must hold:
      1. Zero feed events
      2. Zero watching events
      3. Zero unresolved unit events (from compute_quiet_rollup)
      4. No open/active eviction in the pipeline
      5. No prior-month open work orders in mason_maintenance
      6. Zero orphaned processes in blocking categories (account-wide,
         computed once per generation run — not per portfolio)
      7. Mason data was available (mason_available is True) — when Mason is
         down, open WOs vanish from every source, creating a false-quiet
    """
    if feed_events:
        return False
    if watching_events:
        return False
    if quiet_rollup.get("unresolved_events"):
        return False
    # Eviction: late_rent process whose stage contains "evict"
    for procs in (pipeline_data.get("processes_by_category") or {}).values():
        for p in procs:
            if "evict" in (p.get("stage_name") or "").lower():
                return False
    if mason_maintenance.get("open"):
        return False
    if orphaned_blocking_count > 0:
        return False
    if not mason_available:
        return False
    return True


# ---------------------------------------------------------------------------
# Maintenance text index (pure — no Django imports)
# ---------------------------------------------------------------------------

_TEXT_INDEX_FIELDS = ("title", "ai_summary", "vendor_name", "date_closed")


_CORP_SUFFIX_RE = re.compile(
    r",?\s*\b(?:Inc|Corp|Ltd|Co|LLC|L\.L\.C|LLP|LP)\.?\s*$",
    re.IGNORECASE,
)


def _strip_corp_suffix(name):
    """Remove a trailing corporate suffix for fuzzy matching."""
    return _CORP_SUFFIX_RE.sub("", name).strip()


def _redact_vendor(text, vendor_name, replacement="a technician"):
    """Replace a vendor name in text, tolerating suffix variance."""
    if not text or not vendor_name:
        return text
    bare = _strip_corp_suffix(vendor_name) or vendor_name
    if len(bare) < 4:
        return text
    pattern = re.compile(
        r"\b" + re.escape(bare)
        + r"(?:,?\s*\b(?:Inc|Corp|Ltd|Co|LLC|L\.L\.C|LLP|LP)\b\.?)?",
        re.IGNORECASE,
    )
    return pattern.sub(replacement, text)


def _redact_vendor_from_title(title, vendor_name):
    """Remove vendor name from title, re-capitalize, fall back to '' if empty."""
    out = _redact_vendor(title, vendor_name, replacement="")
    out = re.sub(r"\s{2,}", " ", out).strip(" ,:;—-")
    if not out:
        return ""
    return out[:1].upper() + out[1:]


def build_maintenance_text_index(weekly_snapshots):
    """Build a {work_order_number: {title, ai_summary, vendor_name, date_closed}} index.

    weekly_snapshots: list of dicts with "work_order_snapshot" holding
    buckets (open/scheduled/completed/cancelled), each a list of property
    groups with a "work_orders" list.  Ordered oldest-first; later
    snapshots overwrite earlier ones for the same work_order_number.
    """
    index = {}
    for snap in weekly_snapshots or []:
        if not isinstance(snap, dict):
            continue
        wo_snap = snap.get("work_order_snapshot")
        if not isinstance(wo_snap, dict):
            continue
        for bucket in ("open", "scheduled", "completed", "cancelled"):
            groups = wo_snap.get(bucket)
            if not isinstance(groups, list):
                continue
            for group in groups:
                if not isinstance(group, dict):
                    continue
                work_orders = group.get("work_orders")
                if not isinstance(work_orders, list):
                    continue
                for wo in work_orders:
                    if not isinstance(wo, dict):
                        continue
                    wo_num = wo.get("work_order_number")
                    if wo_num is None:
                        continue
                    index[str(wo_num)] = {
                        "title": wo.get("title") or "",
                        "ai_summary": wo.get("ai_summary") or "",
                        "vendor_name": wo.get("vendor_name") or "",
                        "date_closed": wo.get("date_closed") or None,
                    }
    return index


def _sanitize_description(raw, limit=100):
    """Sanitize a Mason description for the feed: first sentence, capped."""
    from maintenance.sanitizers import (
        sanitize_banned_words,
        scrub_owner_phrasing,
        scrub_phone_numbers,
    )
    text = (raw or "").strip()
    if not text:
        return ""
    text = sanitize_banned_words(text)
    text = scrub_phone_numbers(text)
    text = scrub_owner_phrasing(text)
    # First sentence: split on period followed by space or end-of-string
    first = re.split(r"\.\s", text, maxsplit=1)[0]
    # Strip trailing period if present (we'll re-add nothing — feed lines are bare)
    first = first.rstrip(".")
    first = " ".join(first.split())  # collapse whitespace
    if not first:
        return ""
    return _shorten(first, limit)


def maintenance_fact_text(
    work_order_number, event_date, category, text_index,
    title_only=False, require_matching_date=False,
    description="",
):
    """Return a clean one-line description for a work order.

    Uses text_index (from build_maintenance_text_index) when available,
    then description (sanitized first sentence), then category-based
    fallback text.  Never raises.

    title_only=True:  never append ai_summary.
    require_matching_date=True:  include ai_summary only when the entry's
        date_closed is non-empty AND equals event_date.
    """
    try:
        entry = None
        if isinstance(text_index, dict):
            entry = text_index.get(str(work_order_number))

        title = ""
        vendor_name = ""
        if isinstance(entry, dict) and entry.get("title"):
            vendor_name = entry.get("vendor_name") or ""
            title = _redact_vendor_from_title(entry["title"], vendor_name)

        if title:
            if title_only:
                text = title
            else:
                dc = entry.get("date_closed") or ""
                ed = event_date or ""
                summary = entry.get("ai_summary") or ""
                summary = _redact_vendor(summary, vendor_name)
                if require_matching_date:
                    if dc and ed and dc == ed and summary:
                        text = f"{title}: {summary}"
                    else:
                        text = title
                else:
                    if dc and ed and dc != ed:
                        text = title
                    elif summary:
                        text = f"{title}: {summary}"
                    else:
                        text = title
        elif _sanitize_description(description):
            text = _sanitize_description(description)
        elif isinstance(category, str) and category:
            words = category.split()
            if len(words) == 1 and category[0].isupper() and category[1:].islower():
                text = f"{category[0].lower()}{category[1:]} work"
            else:
                text = f"{category} work"
        else:
            text = "maintenance work"

        text = text.replace("|", ",")
        return " ".join(text.split()).strip()
    except Exception:
        return "maintenance work"


# ---------------------------------------------------------------------------
# Feed builder
# ---------------------------------------------------------------------------

def build_feed(events, period_start, period_end):
    """Split events into dated feed lines and watching lines.

    Args:
        events: list of FeedEvent
        period_start: "YYYY-MM-DD" string
        period_end: "YYYY-MM-DD" string

    Returns:
        (feed_events, watching_events) — both lists of FeedEvent, deduped by key.

    Rules:
        - done: feed line only if date is inside [period_start, period_end].
        - deferred inside period: feed line + watching pointer.
          deferred outside period or no date: watching only.
        - open reported inside the month: feed line + short watching pointer.
          open reported before the month: watching only.
        - standing: watching only.
        - Dedupe by key (setdefault = first occurrence wins).
        - Sort feed ascending by date, address, key.
    """
    feed_by_key = {}
    watching_by_key = {}

    for ev in events:
        if ev.state == "done":
            # Feed line only when dated inside the period
            if (
                ev.date is not None
                and period_start <= ev.date <= period_end
            ):
                feed_by_key.setdefault(ev.key, ev)

        elif ev.state == "standing":
            # Standing situations: watching only, no dated line
            watching_by_key.setdefault(ev.key, ev)

        elif ev.state == "deferred":
            reason = ""
            desc = ""
            # Extract reason from fact_text "desc — reason" format
            if " — " in ev.fact_text:
                desc, reason = ev.fact_text.split(" — ", 1)
            else:
                desc = ev.fact_text
            short_desc = _shorten(desc, 60)

            if (
                ev.date is not None
                and period_start <= ev.date <= period_end
            ):
                # Inside period: feed line only (ruling 12.22)
                feed_by_key.setdefault(ev.key, ev)
            else:
                # Outside period or no date: watching only, keep reason
                pointer_text = short_desc
                if reason:
                    pointer_text = f"{short_desc} (deferred: {_shorten(reason, 100)})"
                watching_by_key.setdefault(ev.key, FeedEvent(
                    date=None,
                    address=ev.address,
                    unit_number=ev.unit_number,
                    kind=ev.kind,
                    fact_text=pointer_text,
                    state="deferred",
                    source=ev.source,
                    key=ev.key,
                    since=ev.date,
                ))

        elif ev.state == "open":
            # Open items: depends on whether reported before or inside the month
            reported_date = ev.date
            if reported_date is not None and period_start <= reported_date <= period_end:
                # Reported inside the month: feed line only (ruling 12.22)
                feed_by_key.setdefault(ev.key, ev)
            else:
                # Reported before the month (or no date): watching only
                watching_by_key.setdefault(ev.key, FeedEvent(
                    date=None,
                    address=ev.address,
                    unit_number=ev.unit_number,
                    kind=ev.kind,
                    fact_text=ev.fact_text,
                    state="open",
                    source=ev.source,
                    key=ev.key,
                    since=ev.since or ev.date,
                ))

    # Ruling 12.22: an item with a Feed event never appears in Watching
    for k in feed_by_key:
        watching_by_key.pop(k, None)

    # Sort feed ascending by date, then address, then key
    feed_events = sorted(
        feed_by_key.values(),
        key=lambda e: (e.date or "", e.address, e.key),
    )

    watching_events = sorted(
        watching_by_key.values(),
        key=lambda e: (e.address, e.key),
    )

    return feed_events, watching_events


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------

def _scheduled_date_has_passed(ev, as_of_date):
    """True when ev.scheduled_date is strictly before as_of_date.

    Both are compared as ISO-8601 date strings (YYYY-MM-DD).
    """
    if not ev.scheduled_date or not as_of_date:
        return False
    return ev.scheduled_date < as_of_date


def render_feed_block(feed_events, as_of_date=None):
    """Render the dated feed block with [eN] labels.

    Returns a string starting with "=== Feed ===" with one labelled line
    per event.  Labels are stable: e1, e2, ... in list order.

    When *as_of_date* (ISO string) is given and an event's scheduled_date
    is earlier, " (date has passed)" is appended.
    """
    lines = ["=== Feed ==="]
    for i, ev in enumerate(feed_events, 1):
        ref = f"e{i}"
        loc = ev.location
        clean = " ".join(ev.fact_text.split())
        suffix = ""
        if _scheduled_date_has_passed(ev, as_of_date):
            suffix = " (date has passed)"
        lines.append(f"- [{ref}] {ev.date} | {loc} | {ev.kind} | {clean}{suffix}")
    return "\n".join(lines)


def render_watching_block(watching_events, as_of_date=None):
    """Render the watching block with [wN] labels.

    Returns a string starting with "=== Watching ===" or "" when empty.
    Labels are stable: w1, w2, ... in list order.

    When *as_of_date* (ISO string) is given and an event's scheduled_date
    is earlier, " (date has passed)" is appended.
    """
    if not watching_events:
        return ""
    lines = ["=== Watching ==="]
    for i, ev in enumerate(watching_events, 1):
        ref = f"w{i}"
        loc = ev.location
        clean = " ".join(ev.fact_text.split())
        parts = [f"- [{ref}] {loc} | {ev.kind}"]
        if clean and clean != ev.kind:
            parts.append(f" | {clean}")
        if ev.since and not ev.scheduled_date:
            parts.append(f" | since {ev.since}")
        if _scheduled_date_has_passed(ev, as_of_date):
            parts.append(" (date has passed)")
        lines.append("".join(parts))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Structured-note enrichment (pure — no Django imports)
# ---------------------------------------------------------------------------

def _normalize_ref(raw_ref):
    """Normalize a ref string: strip whitespace, lowercase, strip surrounding []."""
    s = str(raw_ref).strip().lower()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    return s


def _build_listing_line(ev):
    """Build a deterministic still_open line from a listing_status event.

    Returns a string like:
      "26 Reid St - Unit 8 is listed at $1,200 — 38 days on market,
       8 leads, 4 showings, 0 applications."

    Counts whose value is None are omitted entirely.
    Returns None if the event has no metadata (should not happen for
    listing_status events, but fail gracefully).
    """
    meta = ev.metadata
    if not meta:
        return None

    parts = [f"{ev.location} is listed"]

    asking = meta.get("asking")
    if asking:
        parts.append(f" at {asking}")

    detail = []
    dom = meta.get("days_on_market")
    if dom is not None:
        detail.append(f"{dom} {'day' if dom == 1 else 'days'} on market")
    leads = meta.get("leads")
    if leads is not None:
        detail.append(f"{leads} {'lead' if leads == 1 else 'leads'}")
    showings = meta.get("showings_completed")
    if showings is not None:
        detail.append(f"{showings} {'showing' if showings == 1 else 'showings'}")
    apps = meta.get("applications_received")
    if apps is not None:
        detail.append(f"{apps} {'application' if apps == 1 else 'applications'}")

    if detail:
        parts.append(" \u2014 ")
        parts.append(", ".join(detail))

    parts.append(".")
    return "".join(parts)


def enrich_structured_note(ai_result, feed_events, watching_events):
    """Merge FeedEvent metadata into the AI's {ref, line} entries.

    Returns a new dict with the same shape but each timeline/still_open
    entry carries: ref, line, date, location, kind, key, source; and
    for still_open: since and scheduled_date (since is null when
    scheduled_date is set).

    For listing_status events the model's line is replaced with a
    deterministic system-built line carrying counts.

    Refs are normalized before index resolution so '[E3]' resolves like 'e3'.
    """
    result = {"intro": ai_result.get("intro", "")}

    enriched_timeline = []
    for entry in ai_result.get("timeline", []):
        raw_ref = entry.get("ref", "")
        ref = _normalize_ref(raw_ref)
        idx = int(ref[1:]) - 1 if ref.startswith("e") and ref[1:].isdigit() else None
        base = {"ref": raw_ref, "line": entry.get("line", "")}
        if idx is not None and 0 <= idx < len(feed_events):
            ev = feed_events[idx]
            base.update({
                "date": ev.date,
                "location": ev.location,
                "kind": ev.kind,
                "key": ev.key,
                "source": ev.source,
            })
        enriched_timeline.append(base)

    enriched_still_open = []
    for entry in ai_result.get("still_open", []):
        raw_ref = entry.get("ref", "")
        ref = _normalize_ref(raw_ref)
        idx = int(ref[1:]) - 1 if ref.startswith("w") and ref[1:].isdigit() else None
        base = {"ref": raw_ref, "line": entry.get("line", "")}
        if idx is not None and 0 <= idx < len(watching_events):
            ev = watching_events[idx]
            since = ev.since if not ev.scheduled_date else None
            base.update({
                "date": ev.date,
                "location": ev.location,
                "kind": ev.kind,
                "key": ev.key,
                "source": ev.source,
                "since": since,
                "scheduled_date": ev.scheduled_date,
            })
            # Deterministic override for listing_status lines
            if ev.kind == "listing_status":
                det_line = _build_listing_line(ev)
                if det_line is not None:
                    base["line"] = det_line
        enriched_still_open.append(base)

    result["timeline"] = enriched_timeline
    result["still_open"] = enriched_still_open
    return result
