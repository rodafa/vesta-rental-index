"""
Leasing note generation (Layer 1: PortfolioLeasingNote).

Pure data assembly + single Anthropic call per portfolio.
No email sending, no dashboard, no envelope — those are Layer 2.
"""

import logging
import re
import unicodedata
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.template.loader import render_to_string
from django.utils import timezone as django_tz

from comms.services import _call_anthropic, _get_or_create_voice_guide

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")

# ---------------------------------------------------------------------------
# Banned-phrase detection (single source of truth)
# ---------------------------------------------------------------------------

BANNED_PHRASES = [
    "want to be direct",
    "direct with you",
    "we want to be direct",
    "to be direct with you",
    "to be honest",
    "frankly",
    "i want to be upfront",
    "to be upfront",
    "want to be candid",
    "candidly",
    "i'll be frank",
    "let me be honest",
    "i'll be honest",
    "let me be direct",
    "let me be candid",
    "the market is telling us",
]

_QUOTE_TABLE = str.maketrans({
    "\u2018": "'", "\u2019": "'",   # curly single quotes
    "\u201c": '"', "\u201d": '"',   # curly double quotes
    "\u2032": "'", "\u2033": '"',   # prime / double prime
})


def _normalize_for_phrase_match(text):
    """Lowercase, straighten quotes, collapse whitespace."""
    text = text.lower().translate(_QUOTE_TABLE)
    return re.sub(r"\s+", " ", text)


def check_banned_phrases(text):
    """
    Return list of banned phrases found in *text* (case-insensitive,
    curly-quote-normalized, whitespace-collapsed).

    Matching requires a word boundary after the phrase so that e.g.
    "want to be direct" does not match "want to be directly".

    The returned strings are the canonical forms from BANNED_PHRASES.
    """
    if not text:
        return []
    normalized = _normalize_for_phrase_match(text)
    return [p for p in BANNED_PHRASES if re.search(r"\b" + re.escape(p) + r"\b", normalized)]


def _drop_banned_sentences(text):
    """
    Return *text* with any sentence containing a banned phrase removed.

    Works line-by-line so bullet markers, paragraph breaks, and blank lines
    survive untouched when nothing is dropped.

    Within each line:
    - A bullet line (starts with ``- ``) is one atomic sentence.
    - A non-bullet line is split into sentences on ``.``, ``!``, or ``?``
      followed by a space or end-of-string; each sentence is checked
      independently and survivors are re-joined with a single space.
    - If every sentence on a line is dropped the whole line is removed.

    Lines are re-joined with ``\\n``; trailing blank lines left by removal
    are collapsed but intentional blank lines elsewhere are preserved.
    """
    if not text:
        return text

    out_lines = []
    for line in text.split("\n"):
        stripped = line.strip()
        # Blank / whitespace-only lines pass through unchanged
        if not stripped:
            out_lines.append(line)
            continue
        # Bullet lines are atomic: keep or drop the whole line
        if stripped.startswith("- "):
            if not check_banned_phrases(stripped):
                out_lines.append(line)
            continue
        # Non-bullet: split into sentences, filter, rejoin
        # Split keeps the delimiter attached to the preceding sentence
        sentences = re.split(r'(?<=[.!?])\s+', stripped)
        kept = [s for s in sentences if not check_banned_phrases(s)]
        if kept:
            out_lines.append(" ".join(kept))
        # else: entire line dropped — omit it

    result = "\n".join(out_lines).strip()
    # Collapse runs of blank lines left by removals into a single blank line
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result


def _safe_delta(current, prior):
    """Compute current - prior, returning None if either side is None."""
    if current is None or prior is None:
        return None
    return current - prior


def _clean_feedback_text(text):
    """
    Strip RentEngine form labels and control characters from feedback.

    - Remove a leading line ending in a colon when followed by a newline
    - Remove U+FFFC and other non-printable characters
    - Collapse internal newlines to a single space
    - Strip leading/trailing whitespace
    """
    # Remove leading label line (e.g. "Things the prospect liked:\n")
    text = re.sub(r"^[^\n]*:\n", "", text)
    # Remove U+FFFC and any non-printable characters (keep whitespace)
    text = "".join(
        ch for ch in text
        if ch in ("\n", "\t", " ") or (not unicodedata.category(ch).startswith("C"))
    )
    # Collapse newlines to single space
    text = re.sub(r"\n+", " ", text)
    return text.strip()


def _dedup_feedback(raw_feedback):
    """
    Deduplicate showing feedback on (prospect_id, date of created_at),
    keeping the longest feedback text. Drops entries with null feedback.

    Returns only feedback text and date — prospect names are stripped
    so they can never leak into the AI prompt.
    """
    if not raw_feedback:
        return []

    best = {}  # (prospect_id, date_str) -> {"feedback": str, "date": str}
    for entry in raw_feedback:
        feedback_text = entry.get("feedback")
        if feedback_text is None:
            continue
        feedback_text = _clean_feedback_text(feedback_text)
        if not feedback_text:
            continue
        prospect_id = entry.get("prospect_id")
        created_at = str(entry.get("created_at", ""))
        date_key = created_at[:10]
        key = (prospect_id, date_key)

        existing = best.get(key)
        if existing is None or len(feedback_text) > len(existing["feedback"]):
            best[key] = {"feedback": feedback_text, "date": date_key}

    return list(best.values())


def _format_tour_time(dt):
    """Format a UTC datetime as e.g. 'Jun 23 at 4:45pm' in Eastern time."""
    eastern = dt.astimezone(ET)
    hour = eastern.strftime("%I").lstrip("0") or "12"
    minute = eastern.strftime("%M")
    ampm = eastern.strftime("%p").lower()
    month_abbr = eastern.strftime("%b")
    day = eastern.day
    return f"{month_abbr} {day} at {hour}:{minute}{ampm}"


def _parse_ai_note_blocks(text):
    """
    Parse an AI note into structured blocks for template rendering.

    Returns a list of dicts:
        {"type": "paragraph", "text": "..."}
        {"type": "bullets", "items": ["...", ...]}

    Consecutive "- " lines group into one bullet block.
    Indented continuation lines are joined to the preceding bullet.
    """
    if not text:
        return []

    blocks = []
    current_bullets = []

    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            if current_bullets:
                blocks.append({"type": "bullets", "items": current_bullets})
                current_bullets = []
            continue

        if stripped.startswith("- "):
            current_bullets.append(stripped[2:])
        elif current_bullets and line[0] == " ":
            # Indented continuation of previous bullet
            current_bullets[-1] += " " + stripped
        else:
            if current_bullets:
                blocks.append({"type": "bullets", "items": current_bullets})
                current_bullets = []
            blocks.append({"type": "paragraph", "text": stripped})

    if current_bullets:
        blocks.append({"type": "bullets", "items": current_bullets})

    return blocks


def _format_val(val, delta=None):
    """Format a metric value with optional delta for the prompt."""
    if val is None:
        return "unknown"
    s = str(val)
    if delta is not None and delta != 0:
        s += f" ({delta:+d} vs prior week)"
    return s


def _format_applications(apps):
    """
    Pre-format application dicts for template rendering.

    Converts submitted_at from ISO date string to display format ("Aug 21").
    Strips workflow_step — it must never reach the email template.
    """
    from datetime import date as date_cls

    formatted = []
    for app in apps:
        submitted_display = "N/A"
        raw = app.get("submitted_at")
        if raw:
            try:
                d = date_cls.fromisoformat(str(raw)[:10])
                # %e is POSIX (space-padded day), %-d is GNU (no padding).
                # Neither works on Windows. Use %d and lstrip("0") instead.
                submitted_display = f"{d.strftime('%b')} {d.day}"
            except (ValueError, TypeError):
                pass

        formatted.append({
            "status": app.get("status", ""),
            "submitted_display": submitted_display,
            "num_applicants": app.get("num_applicants"),
            # workflow_step deliberately excluded — dashboard-only
        })
    return formatted


def _format_price_changes(changes):
    """
    Pre-format price change dicts for template rendering.

    Converts detected_date from ISO string to display format ("Aug 21")
    and old_rent/new_rent to Decimal for template filters.
    """
    from datetime import date as date_cls
    from decimal import Decimal, InvalidOperation

    formatted = []
    for pc in changes:
        date_display = ""
        raw = pc.get("detected_date")
        if raw:
            try:
                d = date_cls.fromisoformat(str(raw)[:10])
                date_display = f"{d.strftime('%b')} {d.day}"
            except (ValueError, TypeError):
                pass

        old_rent = None
        new_rent = None
        try:
            old_rent = Decimal(str(pc["old_rent"]))
        except (InvalidOperation, ValueError, TypeError, KeyError):
            pass
        try:
            new_rent = Decimal(str(pc["new_rent"]))
        except (InvalidOperation, ValueError, TypeError, KeyError):
            pass

        formatted.append({
            "old_rent": old_rent,
            "new_rent": new_rent,
            "date_display": date_display,
        })
    return formatted


def _format_benchmark(benchmark, bedrooms, snapshot):
    """
    Pre-format benchmark dict for template rendering.

    Returns a dict with display-ready values, or {} if no benchmark exists.
    Adds the unit's own leads_per_week and showings_per_week for comparison.
    Each snapshot covers one week, so the unit's weekly rate equals the count.
    """
    if not benchmark or bedrooms is None:
        return {}

    return {
        "bedrooms": bedrooms,
        "unit_leads_per_week": float(snapshot.new_leads or 0),
        "unit_showings_per_week": float(snapshot.showings_completed or 0),
        "benchmark_leads_per_week": round(benchmark["leads_per_week"], 1),
        "benchmark_showings_per_week": round(benchmark["showings_per_week"], 1),
        "benchmark_avg_dom": (
            round(benchmark["avg_days_on_market"])
            if benchmark.get("avg_days_on_market") is not None
            else None
        ),
        "unit_count": benchmark["unit_count"],
    }


def build_unit_context(unit, snapshot, prior_snapshot, period_end):
    """
    Build structured facts for one unit's leasing note.

    Pure function except for the LeasingEvent query for upcoming tours.

    When prior_snapshot is None, every delta is None — not zero.
    A null snapshot value passes through as None — never coerced to 0.

    Upcoming tours are relative to the reporting period (period_end),
    not wallclock time, so regenerating an old period never picks up
    future tours.
    """
    from leasing.models import LeasingEvent

    # --- Core fields ---
    address = unit.display_address
    advertised_rent = unit.rentengine_advertised_rent
    rentengine_status = unit.rentengine_status or ""
    # Compute days on market from RentEngine's date_marked_available.
    # Formula: (period_end - dma).days - 1, floored at 0, matching
    # RentEngine's UI which counts complete days elapsed.
    # None when no active listing exists.
    if snapshot.date_marked_available is not None:
        days_on_market = max((period_end - snapshot.date_marked_available).days - 1, 0)
    else:
        days_on_market = None

    # --- Six event metrics (always populated, default 0) ---
    metrics = {
        "new_leads": snapshot.new_leads,
        "showings_scheduled": snapshot.showings_scheduled,
        "showings_completed": snapshot.showings_completed,
        "showings_canceled": snapshot.showings_canceled,
        "showings_missed": snapshot.showings_missed,
        "applications_received": snapshot.applications_received,
    }

    # --- Deltas: None when no prior, never zero-as-default ---
    if prior_snapshot is None:
        deltas = {f"{k}_delta": None for k in metrics}
    else:
        deltas = {
            f"{k}_delta": metrics[k] - getattr(prior_snapshot, k)
            for k in metrics
        }

    # --- Nullable reporting fields + deltas ---
    touchpoints_calls = snapshot.touchpoints_calls
    touchpoints_texts = snapshot.touchpoints_texts
    upcoming_showings = snapshot.upcoming_showings

    touchpoints_calls_delta = _safe_delta(
        touchpoints_calls,
        prior_snapshot.touchpoints_calls if prior_snapshot else None,
    )
    touchpoints_texts_delta = _safe_delta(
        touchpoints_texts,
        prior_snapshot.touchpoints_texts if prior_snapshot else None,
    )
    upcoming_showings_delta = _safe_delta(
        upcoming_showings,
        prior_snapshot.upcoming_showings if prior_snapshot else None,
    )
    days_on_market_delta = _safe_delta(
        days_on_market,
        prior_snapshot.days_on_market if prior_snapshot else None,
    )

    # --- Derived values (pre-computed so the LLM never does arithmetic) ---
    period_days = (snapshot.period_end - snapshot.period_start).days + 1
    leads_per_day = round(snapshot.new_leads / period_days, 2) if period_days > 0 else 0.0
    price_review_suggested = leads_per_day < 0.5
    dom_urgent = True if (days_on_market is not None and days_on_market >= 35) else None

    # --- Showing feedback (deduplicated, names stripped) ---
    raw_feedback = (snapshot.reporting_raw or {}).get("showing_feedback", [])
    feedback = _dedup_feedback(raw_feedback)

    # --- Upcoming tours (relative to reporting period, not wallclock) ---
    # Collect Showing Scheduled events in the 14-day window after the period.
    # Then exclude any tour whose prospect later had a "Showing Canceled" or
    # "Missed Showing" event for the same unit (by event_timestamp, not
    # planned_date_time). A scheduled-then-canceled tour is not upcoming —
    # listing it would put a false statement in front of an owner.
    window_start = django_tz.make_aware(
        datetime.combine(period_end, time.max), ET
    )
    window_end = window_start + timedelta(days=14)
    upcoming_tours = []
    tour_events = list(
        LeasingEvent.objects
        .filter(
            unit=unit,
            event_type="Showing Scheduled",
            planned_date_time__isnull=False,
            planned_date_time__gt=window_start,
            planned_date_time__lte=window_end,
        )
        .order_by("planned_date_time")
    )
    if tour_events:
        # Build set of prospect IDs that have a cancellation or miss AFTER
        # their scheduled event, meaning the tour is no longer happening.
        scheduled_prospect_ids = {
            e.prospect_id for e in tour_events if e.prospect_id is not None
        }
        cancel_events = (
            LeasingEvent.objects
            .filter(
                unit=unit,
                event_type__in=["Showing Canceled", "Missed Showing"],
                prospect_id__in=scheduled_prospect_ids,
            )
            .values_list("prospect_id", "event_timestamp")
        )
        # Map each prospect to their latest cancellation timestamp
        latest_cancel = {}
        for prospect_id, cancel_ts in cancel_events:
            existing = latest_cancel.get(prospect_id)
            if existing is None or cancel_ts > existing:
                latest_cancel[prospect_id] = cancel_ts

        for event in tour_events:
            cancel_ts = latest_cancel.get(event.prospect_id)
            if cancel_ts is not None and cancel_ts > event.event_timestamp:
                continue
            upcoming_tours.append(_format_tour_time(event.planned_date_time))

    return {
        "unit_id": unit.pk,
        "address": address,
        "advertised_rent": str(advertised_rent) if advertised_rent is not None else None,
        "rentengine_status": rentengine_status,
        "days_on_market": days_on_market,
        "days_on_market_delta": days_on_market_delta,
        **metrics,
        **deltas,
        "touchpoints_calls": touchpoints_calls,
        "touchpoints_calls_delta": touchpoints_calls_delta,
        "touchpoints_texts": touchpoints_texts,
        "touchpoints_texts_delta": touchpoints_texts_delta,
        "upcoming_showings": upcoming_showings,
        "upcoming_showings_delta": upcoming_showings_delta,
        "leads_per_day": leads_per_day,
        "price_review_suggested": price_review_suggested,
        "dom_urgent": dom_urgent,
        "feedback": feedback,
        "upcoming_tours": upcoming_tours,
        "applications": _format_applications(snapshot.applications or []),
        "price_changes": _format_price_changes(snapshot.price_changes or []),
        "segment_benchmark": _format_benchmark(
            snapshot.segment_benchmark or {},
            unit.bedrooms,
            snapshot,
        ),
        # Since-listed cumulative totals — suppressed when the listing
        # started within the reporting period (totals would duplicate the
        # weekly tiles directly above).
        "since_listed": (
            snapshot.since_listed
            if snapshot.since_listed
            and snapshot.date_marked_available is not None
            and snapshot.date_marked_available < snapshot.period_start
            else {}
        ),
        "since_listed_date_display": (
            f"{snapshot.date_marked_available.strftime('%b')} "
            f"{snapshot.date_marked_available.day}"
            if snapshot.date_marked_available is not None
            and snapshot.date_marked_available < snapshot.period_start
            else None
        ),
        "market": snapshot.market_snapshot or {},
    }


def build_leasing_prompt(
    portfolio_name, unit_contexts, period_start, period_end, prior_context=None,
):
    """
    Build the AI prompt for a portfolio-grain leasing note.

    Labeled plain-text facts per unit, then request JSON:
        {"intro": "...", "unit_summaries": {"<unit_id>": "..."}}

    prior_context: optional dict keyed by str(unit_id), each value a dict with
        "prior_note" and "prior_action" strings from last week's note.
    """
    prior_context = prior_context or {}
    lines = [
        f'Write a weekly leasing update for the portfolio "{portfolio_name}".',
        f"Period: {period_start} to {period_end}.",
        "",
    ]

    for ctx in unit_contexts:
        lines.append(f"--- {ctx['address']} ---")
        lines.append(f"  Status: {ctx['rentengine_status']}")

        rent = ctx["advertised_rent"]
        lines.append(f"  Advertised rent: {'$' + rent if rent is not None else 'unknown'}")

        # Days on market — omit entirely when no active listing (advertised_date is None)
        dom = ctx["days_on_market"]
        if dom is not None:
            dom_str = str(dom)
            if ctx["dom_urgent"]:
                dom_str += " (35+ — recommend action, do not counsel patience)"
            if ctx["days_on_market_delta"] is not None and ctx["days_on_market_delta"] != 0:
                dom_str += f" ({ctx['days_on_market_delta']:+d} vs prior week)"
            lines.append(f"  Days on market: {dom_str}")

        # Leads per day with price review flag
        lpd = ctx["leads_per_day"]
        lpd_str = f"{lpd:.2f}"
        if ctx["price_review_suggested"]:
            lpd_str += " (below the 0.5 threshold — price review suggested)"
        lines.append(f"  Leads per day: {lpd_str}")

        # Event metrics with deltas
        for key, label in [
            ("new_leads", "New leads"),
            ("showings_scheduled", "Showings scheduled"),
            ("showings_completed", "Showings completed"),
            ("showings_canceled", "Showings canceled"),
            ("showings_missed", "Showings missed"),
            ("applications_received", "Applications received"),
        ]:
            lines.append(f"  {label}: {_format_val(ctx[key], ctx[f'{key}_delta'])}")

        # Application detail — each entry is one application group.
        # Two applicants in one group = ONE application (co-applicant or
        # co-signer). Report as "1 application (2 applicants)".
        apps = ctx.get("applications") or []
        if apps:
            total_applicants = sum(a.get("num_applicants") or 1 for a in apps)
            app_word = "application" if len(apps) == 1 else "applications"
            detail = f"  Application detail: {len(apps)} {app_word}"
            if total_applicants != len(apps):
                detail += f" ({total_applicants} applicants total)"
            lines.append(detail)
            lines.append(
                "  NOTE: Multiple applicants in one group are co-applicants "
                "or co-signers — count as ONE application, not separate ones."
            )

        # Nullable reporting metrics
        for key, label in [
            ("touchpoints_calls", "Touchpoint calls"),
            ("touchpoints_texts", "Touchpoint texts"),
            ("upcoming_showings", "Upcoming showings (RentEngine)"),
        ]:
            lines.append(f"  {label}: {_format_val(ctx[key], ctx.get(f'{key}_delta'))}")

        # Upcoming tours
        tours = ctx["upcoming_tours"]
        if tours:
            lines.append(f"  Upcoming tours: {', '.join(tours)}")
        else:
            lines.append("  Upcoming tours: none scheduled")

        # Feedback (names already stripped by _dedup_feedback)
        fb_items = ctx["feedback"]
        if fb_items:
            lines.append("  Showing feedback:")
            for fb in fb_items:
                lines.append(f'    - "{fb["feedback"]}"')
        else:
            lines.append("  Showing feedback: none")

        # Price changes (wider window, may include gap days before period)
        pcs = ctx.get("price_changes") or []
        if pcs:
            for pc_item in pcs:
                old = f"${pc_item['old_rent']:,.0f}" if pc_item.get("old_rent") is not None else "unknown"
                new = f"${pc_item['new_rent']:,.0f}" if pc_item.get("new_rent") is not None else "unknown"
                date_str = f" on {pc_item['date_display']}" if pc_item.get("date_display") else ""
                lines.append(f"  Price change: {old} to {new}{date_str}")

        # Team notes (included in owner email, non-archived)
        for tn_body in ctx.get("team_notes") or []:
            collapsed = re.sub(r"\s+", " ", tn_body).strip()
            lines.append(f"  Team note: {collapsed}")

        # Market position (from frozen snapshot)
        mkt = ctx.get("market") or {}
        pos = market_position(mkt)
        if pos:
            lines.append(
                f"  Market position: our advertised rent is {pos} the median"
                f" of comparable available homes nearby."
            )

        # Prior-week context for this unit (if available)
        uid = str(ctx["unit_id"])
        if prior_context.get(uid):
            pc = prior_context[uid]
            if pc.get("prior_note"):
                lines.append("  LAST WEEK'S NOTE FOR THIS UNIT (context only, do not restate):")
                lines.append(f"  {pc['prior_note']}")
            if pc.get("prior_action"):
                lines.append("  LAST WEEK'S RECOMMENDED ACTION (context only, do not repeat the ask):")
                lines.append(f"  {pc['prior_action']}")
            lines.append("  (Context only. Do not restate or reuse this wording.)")

        lines.append("")

    lines.append(
        "IMPORTANT: A field shown as 'unknown' means the value could not be "
        "fetched. Do NOT describe it as zero or none — say nothing about it or "
        "acknowledge it is unavailable."
    )
    lines.append("")
    # Map unit IDs to addresses so the model can key its JSON output
    # without the ID appearing in the narrative facts above.
    id_map_lines = ", ".join(
        f'{ctx["unit_id"]}="{ctx["address"]}"' for ctx in unit_contexts
    )
    lines.append(f"Unit ID to address mapping: {id_map_lines}")
    lines.append("")
    if prior_context:
        lines.append(
            "CONTINUITY RULES (prior-week context was provided above):\n"
            "- The prior note is CONTEXT ONLY. Never reuse its phrasing, sentence "
            "structure, or wording. Write fresh prose from this week's facts.\n"
            "- Never restate last week's numbers. Only this week's facts, supplied "
            "above, may appear as figures.\n"
            "- When last week said we would do something, say what happened. If a "
            "tour was pending and completed, say so. If it did not happen, say that "
            "plainly.\n"
            "- When last week asked the owner a question and this week's facts do "
            "not show it was resolved, do not ask it again in the same words. Either "
            "note we are still waiting, or say nothing about it.\n"
            "- Never write \"as I mentioned last week\" or \"following up on my last "
            "email\". The continuity should be invisible."
        )
        lines.append("")
    lines.append(
        "TONE RULE: No throat-clearing or 'candor' openers. Do not write phrases "
        "like 'we want to be direct', 'to be honest', 'frankly', 'I want to be "
        "upfront', or similar. State facts plainly — the directness should be "
        "implicit, never announced."
    )
    lines.append("")
    lines.append(
        "PRICE CHANGE RULE: When a 'Price change' fact is listed for a unit, "
        "state it in one plain sentence using exactly the dollar figures and date "
        "provided. Do NOT give a reason or motive for the change, and do NOT "
        "predict its effect on leasing activity."
    )
    lines.append("")
    lines.append(
        "TEAM NOTE RULE: When 'Team note' facts are listed for a unit, state "
        "each one in plain language using only what the note says. Do NOT add "
        "reasons, figures, outcomes or dates that are not in the note, and do "
        "NOT promise or predict future actions beyond what the note states. "
        'Do NOT use the phrase "we want to be direct with you".'
    )
    lines.append("")
    lines.append(
        "Write one concise leasing note per unit (opening prose, a short bullet "
        "list using '- ' prefix, and a closing action line). The intro is a 1-2 "
        "sentence portfolio-level summary of leasing activity this week. Return "
        "valid JSON only:\n"
        '{"intro": "...", "unit_summaries": {"<unit_id>": "..."}}\n'
        "Use the numeric unit IDs above as keys in unit_summaries. "
        "Do NOT include unit IDs in the note text — use the address only."
    )

    return "\n".join(lines)


def _fmt_money(val):
    """Format a money value string with thousands separators: '2050' -> '2,050'."""
    if val is None:
        return val
    try:
        return f"{int(round(float(val))):,}"
    except (ValueError, TypeError):
        return val


def market_position(market):
    """
    Determine our rent's position vs comparable available homes.

    Returns "above" | "at" | "below" | None.
    None when market is empty, available_count < 3, or values unparseable.
    Within 2 % either way is "at".
    """
    if not market:
        return None
    if (market.get("available_count") or 0) < 3:
        return None
    try:
        our = float(market.get("our_rent", ""))
        median = float(market.get("available_median_rent", ""))
    except (ValueError, TypeError):
        return None
    if median == 0:
        return None
    ratio = our / median
    if 0.98 <= ratio <= 1.02:
        return "at"
    elif our > median:
        return "above"
    else:
        return "below"


def prepare_market_for_template(market_dict):
    """
    Convert a frozen market_snapshot dict into template-ready form.

    - Parses ISO date strings to date objects for Django's |date filter.
    - Renames price-drop keys from/to -> rent_from/rent_to for template clarity.
    - Formats money strings with thousands separators (template prefixes $).
    - Returns a new dict (never mutates the input).
    - Returns {} for empty/falsy input.
    """
    if not market_dict:
        return {}

    from copy import deepcopy

    out = deepcopy(market_dict)

    # Parse window dates to date objects
    for key in ("off_market_window_start", "off_market_window_end"):
        raw = out.get(key)
        if raw:
            try:
                out[key] = date.fromisoformat(str(raw)[:10])
            except (ValueError, TypeError):
                pass

    # Rename price-drop keys and parse dates
    for ex in (out.get("price_drops_in_period") or {}).get("examples", []):
        if "from" in ex:
            ex["rent_from"] = ex.pop("from")
        if "to" in ex:
            ex["rent_to"] = ex.pop("to")
        raw = ex.get("date")
        if raw and isinstance(raw, str):
            try:
                ex["date"] = date.fromisoformat(raw[:10])
            except (ValueError, TypeError):
                pass

    # Parse came-off example dates
    for ex in (out.get("came_off_market_in_period") or {}).get("examples", []):
        raw = ex.get("date")
        if raw and isinstance(raw, str):
            try:
                ex["date"] = date.fromisoformat(raw[:10])
            except (ValueError, TypeError):
                pass

    # Format money strings with thousands separators
    for key in ("available_median_rent", "off_market_median_rent"):
        if key in out:
            out[key] = _fmt_money(out[key])

    apt = out.get("apartment_context")
    if apt and "median_rent" in apt:
        apt["median_rent"] = _fmt_money(apt["median_rent"])

    for section in ("came_off_market_in_period", "new_listings_in_period"):
        for ex in (out.get(section) or {}).get("examples", []):
            if "rent" in ex:
                ex["rent"] = _fmt_money(ex["rent"])

    for ex in (out.get("price_drops_in_period") or {}).get("examples", []):
        if "rent_from" in ex:
            ex["rent_from"] = _fmt_money(ex["rent_from"])
        if "rent_to" in ex:
            ex["rent_to"] = _fmt_money(ex["rent_to"])

    for ex in out.get("closest_available", []):
        if "rent" in ex:
            ex["rent"] = _fmt_money(ex["rent"])

    if "our_rent" in out:
        out["our_rent"] = _fmt_money(out["our_rent"])

    # Compute position sentence (uses formatted values already in out)
    pos = market_position(market_dict)
    out["position"] = pos
    if pos:
        dom_clause = ""
        if out.get("available_median_dom") is not None:
            dom_clause = (
                f" and a median {out['available_median_dom']} days on market"
            )
        if pos == "at":
            qualifier = "right at the median asking rent"
        else:
            qualifier = f"{pos} the median asking rent"
        out["position_sentence"] = (
            f"{out['available_count']} comparable homes are available within "
            f"{out['radius_miles']} miles at a median asking rent of "
            f"${out['available_median_rent']}{dom_clause}. "
            f"Your listing is advertised at "
            f"${out['our_rent']}, {qualifier}."
        )
    else:
        out["position_sentence"] = None

    return out


def render_leasing_notes_html_from_snapshot(
    unit_snapshot, edited_notes=None, recommended_actions=None,
):
    """
    Render the leasing fragment HTML from a frozen unit_snapshot.

    If edited_notes is provided, its per-unit text (keyed by str(unit_id))
    overrides the AI-generated summaries.

    If recommended_actions is provided, its per-unit text (keyed by
    str(unit_id)) renders as an action block above the AI note.

    Returns "" when unit_snapshot is empty/falsy.
    """
    if not unit_snapshot:
        return ""

    unit_contexts = unit_snapshot.get("unit_contexts", [])
    unit_summaries = (unit_snapshot.get("ai_result") or {}).get("unit_summaries", {})
    if edited_notes is None:
        edited_notes = {}
    if recommended_actions is None:
        recommended_actions = {}

    template_units = []
    for ctx in unit_contexts:
        uid = str(ctx["unit_id"])
        ai_note = edited_notes.get(uid) or unit_summaries.get(uid, "")
        action = recommended_actions.get(uid, "")
        template_units.append({
            **ctx,
            "ai_note": ai_note,
            "ai_note_blocks": _parse_ai_note_blocks(ai_note),
            "recommended_action": action,
            "recommended_action_blocks": _parse_ai_note_blocks(action),
            "market": prepare_market_for_template(ctx.get("market") or {}),
        })

    return render_to_string(
        "comms/emails/leasing_fragment.html",
        {"units": template_units},
    )


def generate_portfolio_leasing_note(
    portfolio, period_start, period_end, period_type="weekly", dry_run=False,
):
    """
    Generate a portfolio-grain leasing note (Layer 1: PortfolioLeasingNote).

    One Anthropic call per portfolio. Owner-agnostic.

    Returns None when there are no eligible units (portfolio has nothing listed).
    Returns dict: {"status": "...", ...} in all other cases:
      - "skipped"   — note is locked (approved / edited / has approved text)
      - "dry_run"   — contexts built, prompt built, no API call, no DB write
      - "generated" — note written to DB
    """
    from core.models import Unit
    from leasing.models import PortfolioLeasingNote, UnitLeasingSnapshot, UnitPriceChange

    # Units in this portfolio that are Available or Waitlist
    units = list(
        Unit.objects.filter(
            property__portfolio=portfolio,
            rentengine_status__in=["Available", "Waitlist"],
        ).select_related("property")
    )

    if not units:
        return None

    # Filter to units with a snapshot for this period
    snapshot_map = {
        s.unit_id: s
        for s in UnitLeasingSnapshot.objects.filter(
            unit__in=units,
            period_start=period_start,
            period_end=period_end,
        )
    }
    eligible_units = [u for u in units if u.pk in snapshot_map]

    if not eligible_units:
        return None

    # Check for existing locked note
    existing = PortfolioLeasingNote.objects.filter(
        portfolio=portfolio,
        period_type=period_type,
        period_start=period_start,
    ).first()
    if existing and (
        existing.status == "approved"
        or existing.approved_generated_note
        or existing.is_edited
    ):
        logger.info(
            "leasing_note_locked",
            extra={
                "portfolio_name": portfolio.name,
                "note_id": existing.pk,
                "note_status": existing.status,
            },
        )
        return {"status": "skipped", "reason": "locked", "note_id": existing.pk}

    # Prior-period snapshots for deltas (derived from actual period length)
    period_length = (period_end - period_start).days + 1
    prior_start = period_start - timedelta(days=period_length)
    prior_end = period_start - timedelta(days=1)
    prior_map = {
        s.unit_id: s
        for s in UnitLeasingSnapshot.objects.filter(
            unit__in=eligible_units,
            period_start=prior_start,
            period_end=prior_end,
        )
    }

    # Prior-period note for continuity context (+1 query per portfolio)
    prior_note_obj = PortfolioLeasingNote.objects.filter(
        portfolio=portfolio,
        period_type=period_type,
        period_start=prior_start,
    ).first()
    prior_context = {}
    if prior_note_obj is not None:
        prev_edited = prior_note_obj.edited_notes or {}
        prev_actions = prior_note_obj.recommended_actions or {}
        prev_summaries = (
            (prior_note_obj.unit_snapshot or {})
            .get("ai_result", {})
            .get("unit_summaries", {})
        )
        for unit in eligible_units:
            uid = str(unit.pk)
            note_text = prev_edited.get(uid) or prev_summaries.get(uid)
            action_text = prev_actions.get(uid)
            if note_text or action_text:
                # Strip sentences containing banned phrases so they
                # don't feed back into the prompt as prior context.
                prior_context[uid] = {
                    "prior_note": _drop_banned_sentences(note_text or ""),
                    "prior_action": _drop_banned_sentences(action_text or ""),
                }

    # Build per-unit contexts
    unit_contexts = []
    for unit in eligible_units:
        ctx = build_unit_context(
            unit, snapshot_map[unit.pk], prior_map.get(unit.pk), period_end,
        )
        unit_contexts.append(ctx)

    # Widen the price-change window so a change is reported in the first
    # note drafted after it happens.  Start date = day after the most
    # recent approved note's period_end (or period_start if none exists).
    from leasing.selectors import get_prior_weekly_notes

    prior_approved = get_prior_weekly_notes(portfolio.id, period_start, limit=1)
    if prior_approved:
        pc_start = prior_approved[0]["period_end"] + timedelta(days=1)
    else:
        pc_start = period_start

    unit_ids = [u.pk for u in eligible_units]
    wider_pcs = list(
        UnitPriceChange.objects.filter(
            unit_id__in=unit_ids,
            detected_date__range=(pc_start, period_end),
        ).order_by("detected_at")
    )
    wider_by_unit = {}
    for pc in wider_pcs:
        wider_by_unit.setdefault(pc.unit_id, []).append({
            "old_rent": str(pc.old_rent),
            "new_rent": str(pc.new_rent),
            "detected_date": pc.detected_date.isoformat(),
        })
    for ctx in unit_contexts:
        uid = ctx["unit_id"]
        ctx["price_changes"] = _format_price_changes(
            wider_by_unit.get(uid, [])
        )

    # Inject team notes marked "include in owner email" (non-archived).
    from leasing.models import UnitNote

    team_notes_qs = UnitNote.objects.filter(
        unit_id__in=unit_ids,
        include_in_owner_email=True,
        archived_at__isnull=True,
    ).order_by("created_at")
    team_notes_by_unit = {}
    for tn in team_notes_qs:
        team_notes_by_unit.setdefault(tn.unit_id, []).append(tn.body)
    for ctx in unit_contexts:
        ctx["team_notes"] = team_notes_by_unit.get(ctx["unit_id"], [])

    user_prompt = build_leasing_prompt(
        portfolio.name, unit_contexts, period_start, period_end,
        prior_context=prior_context,
    )

    if dry_run:
        logger.info(
            "leasing_note_dry_run",
            extra={
                "portfolio_name": portfolio.name,
                "unit_count": len(unit_contexts),
            },
        )
        return {
            "status": "dry_run",
            "unit_contexts": unit_contexts,
            "prompt": user_prompt,
        }

    # --- Anthropic call ---
    voice_guide = _get_or_create_voice_guide("leasing")
    ai_result = _call_anthropic(voice_guide.instructions, user_prompt)

    # Strip sentences containing banned phrases from AI output
    if ai_result.get("intro"):
        ai_result["intro"] = _drop_banned_sentences(ai_result["intro"])
    for uid_key in list((ai_result.get("unit_summaries") or {}).keys()):
        raw = ai_result["unit_summaries"][uid_key]
        if raw:
            ai_result["unit_summaries"][uid_key] = _drop_banned_sentences(raw)

    # Build plain-text generated_note
    intro = ai_result.get("intro", "")
    unit_summaries = ai_result.get("unit_summaries", {})
    parts = []
    if intro:
        parts.append(intro)
    for ctx in unit_contexts:
        summary = unit_summaries.get(str(ctx["unit_id"]), "")
        if summary:
            parts.append(f"{ctx['address']}: {summary}")
    generated_note = "\n\n".join(parts)

    # Freeze snapshot
    frozen = {
        "unit_contexts": unit_contexts,
        "ai_result": ai_result,
    }

    # Preserve recommended_actions from an existing note so regeneration
    # does not silently wipe the action block out of notes_html.
    prior_actions = {}
    if existing is not None:
        prior_actions = existing.recommended_actions or {}

    # Render HTML fragment via shared function
    notes_html = render_leasing_notes_html_from_snapshot(
        frozen, recommended_actions=prior_actions,
    )

    # Upsert
    note, _ = PortfolioLeasingNote.objects.update_or_create(
        portfolio=portfolio,
        period_type=period_type,
        period_start=period_start,
        defaults={
            "period_end": period_end,
            "notes_html": notes_html,
            "generated_note": generated_note,
            "approved_generated_note": "",
            "unit_snapshot": frozen,
            "status": "draft",
            "is_edited": False,
        },
    )

    logger.info(
        "leasing_note_generated",
        extra={
            "portfolio_name": portfolio.name,
            "note_id": note.pk,
            "unit_count": len(unit_contexts),
        },
    )

    return {"status": "generated", "note_id": note.pk, "unit_count": len(unit_contexts)}
