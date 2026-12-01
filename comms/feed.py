"""
Chronological feed builder for the monthly owner note.

Pure module — no Django imports, no DB access.
Imports only the standard library and maintenance.work_order_dates.
"""
import re
from dataclasses import dataclass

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
    source: str               # "mason" | "leadsimple" | "lease"
    key: str                  # dedup key
    since: str | None = None  # "YYYY-MM-DD" for watching pointers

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
# Normalizers
# ---------------------------------------------------------------------------

def from_mason_fact(fact, bucket):
    """Normalize a Mason maintenance fact dict into a FeedEvent.

    bucket: "completed", "deferred", or "open".
    """
    address = fact.get("address", "")
    unit_number = fact.get("unit_number", "")
    desc = fact.get("description", "")
    key = _mason_key(fact)

    if bucket == "completed":
        event_date = completed_event_date(fact)
        created_at = fact.get("created_at")
        note = fact.get("work_performed_note", "")
        cost = fact.get("cost")

        parts = [desc]
        if created_at:
            parts.append(f"reported {created_at}")
        if note:
            parts.append(f"work performed: {note}")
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
        )

    elif bucket == "deferred":
        event_date = cancelled_event_date(fact)
        reason = fact.get("cancel_reason", "")
        text = desc
        if reason:
            text = f"{desc} — {reason}"

        return FeedEvent(
            date=event_date,
            address=address,
            unit_number=unit_number,
            kind="deferred",
            fact_text=text,
            state="deferred",
            source="mason",
            key=key,
        )

    else:  # open
        created_at = fact.get("created_at")
        status = fact.get("status", "open")
        sched = fact.get("scheduled_date")
        open_since = fact.get("open_since", "")

        parts = [desc]
        parts.append(f"status: {status}")
        if sched:
            parts.append(f"scheduled {sched}")

        return FeedEvent(
            date=created_at or open_since or None,
            address=address,
            unit_number=unit_number,
            kind="open",
            fact_text=" | ".join(parts),
            state="open",
            source="mason",
            key=key,
        )


def recommendation_event(fact):
    """Return a Watching-only FeedEvent for a tech recommendation, or None.

    Only produces an event for COMPLETED Mason facts whose
    work_performed_note triggers _contains_recommendation.
    """
    note = fact.get("work_performed_note", "")
    if not note or not _contains_recommendation(note):
        return None
    address = fact.get("address", "")
    unit_number = fact.get("unit_number", "")
    desc = fact.get("description", "")
    key = _mason_key(fact)
    return FeedEvent(
        date=None,
        address=address,
        unit_number=unit_number,
        kind="tech_recommendation",
        fact_text=f'from {desc[:60]}: "{note}"',
        state="standing",
        source="mason",
        key=f"{key}:rec",
    )


def from_process_fact(fact, category=""):
    """Normalize a LeadSimple pipeline process fact dict into a FeedEvent."""
    address = fact.get("address", "")
    unit_number = fact.get("unit_number", "")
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
        )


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
            pointer_text = desc[:60]
            if reason:
                pointer_text = f"{pointer_text} (deferred: {reason})"

            if (
                ev.date is not None
                and period_start <= ev.date <= period_end
            ):
                # Inside period: feed line + watching pointer
                feed_by_key.setdefault(ev.key, ev)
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
            else:
                # Outside period or no date: watching only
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
                # Reported inside the month: dated line + short watching pointer
                feed_by_key.setdefault(ev.key, ev)
                short_desc = ev.fact_text.split(" | ")[0][:60]
                watching_by_key.setdefault(ev.key, FeedEvent(
                    date=None,
                    address=ev.address,
                    unit_number=ev.unit_number,
                    kind=ev.kind,
                    fact_text=short_desc,
                    state="open",
                    source=ev.source,
                    key=ev.key,
                    since=ev.since or reported_date,
                ))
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

def render_feed_block(feed_events):
    """Render the dated feed block.

    Returns a string starting with "=== Feed ===" with one line per event.
    """
    lines = ["=== Feed ==="]
    for ev in feed_events:
        loc = ev.location
        clean = " ".join(ev.fact_text.split())
        lines.append(f"- {ev.date} | {loc} | {ev.kind} | {clean}")
    return "\n".join(lines)


def render_watching_block(watching_events):
    """Render the watching block.

    Returns a string starting with "=== Watching ===" or "" when empty.
    """
    if not watching_events:
        return ""
    lines = ["=== Watching ==="]
    for ev in watching_events:
        loc = ev.location
        clean = " ".join(ev.fact_text.split())
        parts = [f"- {loc} | {ev.kind}"]
        if clean and clean != ev.kind:
            parts.append(f" | {clean}")
        if ev.since:
            parts.append(f" | since {ev.since}")
        lines.append("".join(parts))
    return "\n".join(lines)
