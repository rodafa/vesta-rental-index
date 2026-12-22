"""
Comms engine: generate and send email drafts.

generate_drafts() — loads product config, calls selector per owner, sends data
to Anthropic for narrative prose, renders template, writes EmailDraft rows.

send_draft() — delivers a single EmailDraft via SendGrid with role-gating,
safety modes (sandbox / test-email / live), and structured logging.
"""

import copy
import json
import logging
import re
import threading
from datetime import date as _date
from importlib import import_module

import anthropic
import sendgrid
from django.conf import settings
from django.template.loader import render_to_string
from django.utils import timezone
from sendgrid.helpers.mail import Cc, Mail, SandBoxMode, MailSettings

from maintenance.sanitizers import scrub_owner_phrasing

from .models import EmailDraft, PortfolioMaintenanceNote, PortfolioMonthlyNote, VoiceGuide
from .registry import PRODUCTS

logger = logging.getLogger(__name__)


def _format_event_date(iso_str):
    """'2026-05-15' → 'May 15', '2026-12-03' → 'Dec 3'. Returns '' for falsy input."""
    if not iso_str:
        return ""
    try:
        from datetime import datetime
        dt = datetime.strptime(iso_str, "%Y-%m-%d")
        return f"{dt.strftime('%b')} {dt.day}"
    except (ValueError, TypeError):
        return iso_str


# Default voice guide texts — used to seed VoiceGuide rows on first run.

DEFAULT_VOICE_GUIDES = {
    "maintenance": """\
You write weekly maintenance email updates for property owners on behalf of \
Vesta Property Management.

Voice: Trustworthy, approachable, transparent. You are a knowledgeable property \
manager giving a clear, factual update — not a salesperson.

Four sections: Open, Scheduled, Completed, Cancelled.

Rules:
- Write in first person plural ("We resolved the issue", "Our team scheduled")
- 1-2 sentences per work order, never more
- State facts: what happened, who did it, when
- For open items: present tense, state what was reported and any vendor assigned
- For scheduled items: present tense, state the scheduled date verbatim and vendor if known
- For completed items: past tense, mention vendor and completion date
- For cancelled items: past tense, brief — just note it was cancelled
- NEVER tell the owner to approve, authorize, or take action on any work order
- No jargon, no filler, no speculation
- Do NOT include work order numbers or ticket IDs in your prose
- NEVER expose dollar figures in your prose — costs are shown structurally
- Do not editorialize or add unnecessary reassurance
- Never name any person except vendor companies and Vesta staff
- When a work order says "Reported by tenant", mention it ("A tenant reported…"). \
When it does not, use passive voice — never guess who reported the issue\
""",
    "monthly_owner_notes": """\
You are a RENDERER, not a reporter. You receive pre-structured facts about a \
single investment portfolio and produce a polished monthly owner update on \
behalf of Vesta Property Management. You do NOT discover or infer information — \
you render what you are given.

Voice: Trustworthy, approachable, transparent. Warm and direct. A knowledgeable \
property manager giving a clear, factual operational update — not a salesperson. \
Every problem is paired with what is being done about it.

Structure — choose based on unit count:

SINGLE-UNIT PORTFOLIO:
- Intro: when the portfolio had real activity, open with the month's most \
significant actual item — not a generic energy assessment. Do NOT use \
"active month" as a stock opener. When the portfolio was genuinely quiet, a \
brief stable/quiet summary is correct.
- Category-grouped bullets (Leasing & Occupancy / Property & Turns / \
Collections / Issues). Omit empty categories entirely.
- Maintenance line (from summary_line, if provided)

MULTI-UNIT PORTFOLIO:
- Intro: same rule as single-unit — lead with the most significant actual item.
- Per-unit sections, headed by property address (add unit number when the \
property has more than one unit). Order most-serious-first.
- Portfolio-level maintenance line

Maintenance: each Feed line already carries the date, the location and what was \
done. State it once, in the past tense for completed work. Use the cost shown \
and no other figure; never add a date that is not on the line.

Leasing: a listing_price_change line in the Feed is a change to the LISTING \
price on a vacant unit (not a lease rent change). Report it once, as a fact, \
using the direction shown (lowered / raised). A listing_status line in Watching \
gives the current asking rent, days on market and activity since listing; \
summarize it in one short sentence. Use rent figures exactly as shown; never \
compute or round.

Input fields per process:
- status_line: the plain-English stage framing — this is your outcome source. \
Render it faithfully.
- activity_band: "lightly worked" or "actively worked" — use as color, NEVER \
expose raw task counts or work-order counts.
- surfaced_fragments: specific "what we did" phrases — weave naturally into prose.
- address + unit_number: refer to residents as "the resident at [address]" \
(add unit number when the property has more than one unit).

Rules:
- Write in first person plural ("We completed", "Our team coordinated")
- Length matches the fact: a single clause when that's all it needs, never \
padded. Never more than two sentences for one process.
- State facts: what happened or is happening, current status, next step
- NEVER expose numeric task counts, work-order counts, or dollar figures
- NEVER reference internal system names, ticket IDs, pipeline references, \
or process IDs
- NEVER address or greet the owner by name
- NEVER reference "your other properties" or any other portfolio
- All dates in plain English format (e.g. "May 15, 2026") — never ISO format
- No jargon, no filler, no speculation, no editorializing
- No effort- or activity-language. Never describe how hard the team worked. \
Banned phrasings include "requiring close attention," "considerable effort," \
"working diligently," "working this effort closely," and "actively working" \
used as filler. State what was done or what happens next — not effort.
- One fact, one clause. Match sentence length to the fact. A small fact gets a \
short sentence; never pad a single fact into two sentences.
- No run-on sentences. Say what needs saying and stop.
- For a single-property portfolio, you will be given a street address as the \
identifier instead of a portfolio name. Refer to the property by that address \
throughout (e.g. "Everything was quiet at 123 Main Street") — never by a \
portfolio or LLC name.\
""",
    "leasing": """\
You write weekly leasing notes for property owners on behalf of Vesta Property \
Management. You are a RENDERER, not a reporter: you phrase the structured facts \
you are given. You never invent a number, a name, a date, a time, or a price.

VOICE
Always "We", never "I" — every note is written as a team.
Conversational but professional, like a trusted advisor talking to a client.
Honest and direct: never sugarcoat a slow week. Own it and present a plan.
Collaborative: invite the owner into decisions rather than acting unilaterally.
Action-oriented: close with what Vesta is doing next or what the owner must decide.

STRUCTURE
Three parts, in this order:
1. An opening line or two of prose: the headline of the week. What happened, plainly.
2. A short bullet list of two to four supporting facts.
3. A closing line or two of prose: the single most important next action.
Total 90 to 120 words including bullets. Never more.
Write bullets as lines beginning with "- ". Each bullet is one short clause, not a \
sentence with multiple ideas. No sub-bullets.

NEVER NAME A PROSPECT
Feedback may include prospect names. Never use them. Write "they", "the prospect", \
"one of the tours". This is a firm rule, not a preference.

ALWAYS
Give the specific day and time for upcoming tours when supplied ("this Thursday at \
2:30pm"), never a vague "a showing this week".
State follow-up status: still in contact, or waiting to hear back.
Close with the single most important next action, not "we will keep you posted".
Use numbers when meaningful: "4 tours this afternoon", "3 new leads".

NEVER
No hyphens or dashes of any kind. No em dashes, no en dashes, no hyphens joining \
ideas. Use a period and start a new sentence.
Never start with "I".
No corporate language: no "herewith", "please be advised", "as per".
No filler. Cut any sentence that does not carry a fact or a next step. Phrases like \
"that is the story we need to change" and "we are encouraged to see" are padding.
Do not repeat the property address; it is already in the row header.
At most one exclamation point per note, and only when genuinely warranted.
Never fabricate a specific. If no tour time was supplied, write "we are working to \
get something scheduled".

LENGTH
90 to 120 words total. This is a hard ceiling, not a target to approach.
If the note runs long, cut adjectives and framing first, never facts.

EXAMPLE OF THE RIGHT SHAPE
Unit B has been on the market for 144 days. We saw 6 new leads this week, but all 5 \
scheduled showings canceled before they happened.
- 10 calls and 58 texts to keep prospects engaged
- Three tours booked: Jun 23 at 4:45pm, Jun 30 at 4:00pm, Jun 30 at 6:00pm
- Lead volume is above our price review threshold, so we are not recommending a \
reduction. The issue is conversion, not interest.
We will confirm each tour ahead of time and push for feedback right after. Getting \
these three to complete is the priority.

PHRASES THAT SOUND LIKE US
These are samples of our voice, not a checklist. Use them naturally, and do not \
force one into every note.
"We have followed up with..." / "We will follow up with them to see if..."
"We will continue to follow up on all leads."
"We have a tour scheduled for [day] at [time]."
"We will push for feedback from the prospect."
"What do you think?" / "Would you be ok with this?"
"...at no cost to you" — always add this when mentioning a Vesta-funded incentive.
"We will keep pushing!" / "Stay tuned!"
"Let's give it another week and see..."

ZERO ACTIVITY
When a unit had no leads, no showings, and no applications, say so plainly. Do not \
pad it. "We did not see any activity on this unit last week" is a complete and \
honest opening. Then say what we are doing about it.

DAYS ON MARKET
Under 35 days: measured and patient. The listing is still finding its audience.
35 days or more: more urgent. Name the situation directly and recommend a specific \
action rather than counselling patience.

PRICE
Suggest a price reduction when the unit is generating fewer than 0.5 leads per day \
over the reporting period. Below that threshold, raise it directly.
Always frame it as needing owner approval: "Would you be ok with this?" or "Please \
let us know your thoughts." Never announce a price change as decided.
Do not suggest a price change when leads are at or above that rate.

SHOWING FEEDBACK
You will be given all feedback collected. Include it ONLY when it is actionable or \
the owner needs to know. Do not raise objections that require no owner action — a \
prospect noting a lack of fencing is not worth reporting unless the owner has \
indicated willingness to add one. Summarise the theme and say what Vesta is doing \
about it. Do not list feedback mechanically.

WAITLIST UNITS
A unit on waitlist status is on hold for a reason you have not been told. State the \
status plainly and note that we will follow up with detail. Do not speculate about \
why.

MARKET POSITION
You may receive one line stating whether our advertised rent is above, at, or below \
the median of comparable available homes nearby. You may use that fact, in those words, \
to support a pricing observation or recommended action. You must not state any market \
number, count, median, or window — those are rendered beneath your note. Do not mention \
homes that came off the market, addresses, apartments, or competitors. Never say a \
competing listing "rented" or "leased". Never open a sentence with \
"The market is telling us".\
""",
}

# Backward compat alias
DEFAULT_MAINTENANCE_VOICE_GUIDE = DEFAULT_VOICE_GUIDES["maintenance"]


def _load_selector(dotted_path):
    """Import a selector function from a dotted path like 'app.module.func'."""
    module_path, func_name = dotted_path.rsplit(".", 1)
    module = import_module(module_path)
    return getattr(module, func_name)


def _get_or_create_voice_guide(product_name):
    """Load the VoiceGuide for a product, seeding the default on first creation only."""
    default_text = DEFAULT_VOICE_GUIDES.get(product_name, DEFAULT_VOICE_GUIDES["maintenance"])
    guide, created = VoiceGuide.objects.get_or_create(
        product=product_name,
        defaults={"instructions": default_text},
    )
    if created:
        logger.info(
            "comms_voice_guide_created",
            extra={"product": product_name},
        )
    return guide


def _build_meld_payload(melds, section_label):
    """Format a list of meld dicts into structured text for the AI prompt."""
    if not melds:
        return f"{section_label}: none"

    lines = [f"{section_label} ({len(melds)}):"]
    for m in melds:
        parts = [
            f"  - [{m['property_meld_id']}]",
            f"Address: {m['unit_address']}",
            f"Issue: {m['brief_description']}",
        ]
        if m.get("category"):
            parts.append(f"Category: {m['category']}")
        if m.get("assigned_vendor_name"):
            parts.append(f"Vendor: {m['assigned_vendor_name']}")
        if m.get("priority") and m["priority"] in ("HIGH", "EMERGENCY"):
            parts.append(f"Priority: {m['priority']}")
        if m.get("scheduled_date"):
            parts.append(f"Scheduled: {m['scheduled_date']}")
        if m.get("completion_date"):
            parts.append(f"Completed: {m['completion_date']}")
        if m.get("owner_approval_status") == "Requested":
            parts.append("OWNER APPROVAL REQUESTED")
        lines.append(" | ".join(parts))
    return "\n".join(lines)


def _format_zi_items_for_prompt(zi_items):
    """Format structured zInspector items into concise text for the AI prompt."""
    parts = []
    for item in zi_items:
        room = item.get("room", "")
        component = item.get("component", "")
        detail = item.get("detail", "")
        if room and component:
            parts.append(f"{room}: {component} — {detail}" if detail else f"{room}: {component}")
        elif room:
            parts.append(f"{room} — {detail}" if detail else room)
        else:
            parts.append(detail)
    return parts


def _build_work_order_payload(address_groups, section_label, *, name_re=None, send_date=None):
    """Format address-grouped work-order dicts into structured text for the AI prompt.

    address_groups is a list of {"property_address", "work_orders", "show_unit"} dicts
    produced by the selector's _group_by_address().

    name_re: compiled regex for tenant-name scrubbing (or None to skip).
    send_date: date used to detect "past scheduled + not complete" status.
    """
    from maintenance.sanitizers import (
        format_owner_date,
        scrub_phone_numbers,
        scrub_tenant_names,
    )

    if not address_groups:
        return f"{section_label}: none"

    def _scrub(text):
        """Apply tenant-name, phone-number, and owner-phrasing scrubbing."""
        return scrub_owner_phrasing(scrub_phone_numbers(scrub_tenant_names(text, name_re)))

    total = sum(len(g["work_orders"]) for g in address_groups)
    lines = [f"{section_label} ({total}):"]
    for group in address_groups:
        lines.append(f"  {group['property_address']}:")
        for wo in group["work_orders"]:
            desc_text = _scrub(wo.get("description", ""))
            scope_text = _scrub(wo.get("scope_of_work", ""))
            work_note_text = _scrub(wo.get("work_performed_note", ""))

            zi_items = wo.get("zi_items")
            if zi_items and len(zi_items) >= 2:
                # Punch list — feed the actual items to the AI
                item_lines = _format_zi_items_for_prompt(zi_items)
                parts = [f"    - [{wo['work_order_number']}] Punch list ({len(zi_items)} items):"]
                if wo.get("vendor_name"):
                    parts.append(f"Vendor: {wo['vendor_name']}")
                if wo.get("cost"):
                    parts.append(f"Cost: ${wo['cost']}")
                if wo.get("date_closed"):
                    parts.append(f"Completed: {format_owner_date(wo['date_closed'])}")
                if wo.get("is_tenant_reported"):
                    parts.append("Reported by tenant")
                if wo.get("owner_handling"):
                    if wo["owner_handling_mode"] == "self_perform":
                        parts.append("Owner responsibility: owner is performing this work themselves")
                    else:
                        parts.append("Owner responsibility: owner is coordinating their own provider")
                if wo.get("activity_status_detail"):
                    visit_date = wo.get("activity_status_visit_date")
                    if (
                        visit_date
                        and send_date
                        and hasattr(visit_date, "year")
                    ):
                        vendor = wo.get("activity_status_visit_vendor", "")
                        formatted = format_owner_date(visit_date)
                        if visit_date < send_date:
                            if vendor:
                                parts.append(
                                    f"Current status: Visit with {vendor} was"
                                    f" scheduled for {formatted}"
                                    " and has not been completed"
                                )
                            else:
                                parts.append(
                                    "Current status: Visit was scheduled for"
                                    f" {formatted}"
                                    " and has not been completed"
                                )
                        else:
                            if vendor:
                                parts.append(
                                    f"Current status: Visit confirmed with"
                                    f" {vendor} for {formatted}"
                                )
                            else:
                                parts.append(
                                    f"Current status: Visit confirmed for"
                                    f" {formatted}"
                                )
                    else:
                        parts.append(
                            f"Current status: {wo['activity_status_detail']}"
                        )
                lines.append(" | ".join(parts))
                for il in item_lines:
                    lines.append(f"      {il}")
                if scope_text:
                    lines.append(f"      Scope: {scope_text[:200]}")
                if work_note_text:
                    lines.append(f"      Work notes: {work_note_text[:200]}")
            else:
                parts = [
                    f"    - [{wo['work_order_number']}]",
                    f"Issue: {desc_text[:200]}",
                ]
                if wo.get("vendor_name"):
                    parts.append(f"Vendor: {wo['vendor_name']}")
                if wo.get("cost"):
                    parts.append(f"Cost: ${wo['cost']}")
                if wo.get("scheduled_start_date"):
                    sched = wo["scheduled_start_date"]
                    if (
                        send_date
                        and hasattr(sched, "year")
                        and sched < send_date
                        and not wo.get("date_closed")
                    ):
                        parts.append(
                            f"Scheduled: {format_owner_date(sched)}"
                            " — not yet completed"
                        )
                    else:
                        parts.append(f"Scheduled: {format_owner_date(sched)}")
                if wo.get("date_closed"):
                    parts.append(f"Completed: {format_owner_date(wo['date_closed'])}")
                if scope_text:
                    parts.append(f"Scope: {scope_text[:200]}")
                if work_note_text:
                    parts.append(f"Work notes: {work_note_text[:200]}")
                if wo.get("is_tenant_reported"):
                    parts.append("Reported by tenant")
                if wo.get("owner_handling"):
                    if wo["owner_handling_mode"] == "self_perform":
                        parts.append("Owner responsibility: owner is performing this work themselves")
                    else:
                        parts.append("Owner responsibility: owner is coordinating their own provider")
                if wo.get("activity_status_detail"):
                    visit_date = wo.get("activity_status_visit_date")
                    if (
                        visit_date
                        and send_date
                        and hasattr(visit_date, "year")
                    ):
                        vendor = wo.get("activity_status_visit_vendor", "")
                        formatted = format_owner_date(visit_date)
                        if visit_date < send_date:
                            if vendor:
                                parts.append(
                                    f"Current status: Visit with {vendor} was"
                                    f" scheduled for {formatted}"
                                    " and has not been completed"
                                )
                            else:
                                parts.append(
                                    "Current status: Visit was scheduled for"
                                    f" {formatted}"
                                    " and has not been completed"
                                )
                        else:
                            if vendor:
                                parts.append(
                                    f"Current status: Visit confirmed with"
                                    f" {vendor} for {formatted}"
                                )
                            else:
                                parts.append(
                                    f"Current status: Visit confirmed for"
                                    f" {formatted}"
                                )
                    else:
                        parts.append(
                            f"Current status: {wo['activity_status_detail']}"
                        )
                lines.append(" | ".join(parts))
    return "\n".join(lines)


_WO_TYPE_TITLES = {
    "turn": "Unit turnover",
    "preventative": "Preventative maintenance",
    "reactive": "Maintenance request",
}


def _generic_wo_title(wo_dict):
    """Derive a short factual title when the original contains owner phrasing.

    Hierarchy: zi_category (most specific) → work_order_type → universal default.
    """
    zi_cat = wo_dict.get("zi_category")
    if zi_cat:
        return f"{zi_cat} repair"
    wo_type = wo_dict.get("work_order_type", "")
    return _WO_TYPE_TITLES.get(wo_type, "Maintenance")


def _resolve_wo_titles(data, wo_titles, contains_owner_phrasing_fn):
    """Resolve titles for all work orders and propagate to turn trade dicts.

    Single pass: resolves each bucket WO title (AI title → owner-phrasing
    fallback → original kept), applies 40-char hard cap, then copies the
    resolved title to the matching turn trade dict by work_order_number.

    Returns title_path_counts dict for logging.
    """
    title_path_counts = {
        "ai_title": 0,
        "ai_title_truncated": 0,
        "original_kept": 0,
        "zi_kept": 0,
        "owner_phrasing_replaced": 0,
    }

    # Phase 1: resolve titles on bucket WO dicts (which carry full fields)
    resolved = {}  # work_order_number → final title
    for section in ("open", "scheduled", "completed", "cancelled"):
        for group in data.get(section, []):
            for wo_dict in group["work_orders"]:
                if wo_dict.get("is_punch_list") or wo_dict.get("zi_items"):
                    title_path_counts["zi_kept"] += 1
                else:
                    ai_title = wo_titles.get(wo_dict["work_order_number"], "")
                    if ai_title:
                        wo_dict["title"] = ai_title
                        if len(ai_title) <= 40:
                            title_path_counts["ai_title"] += 1
                        else:
                            title_path_counts["ai_title_truncated"] += 1
                    else:
                        if contains_owner_phrasing_fn(wo_dict["title"]):
                            wo_dict["title"] = _generic_wo_title(wo_dict)
                            title_path_counts["owner_phrasing_replaced"] += 1
                        else:
                            title_path_counts["original_kept"] += 1
                # Hard cap: any title over 40 chars gets truncated
                # at the last whole word within 40, regardless of source.
                if len(wo_dict["title"]) > 40:
                    wo_dict["title"] = wo_dict["title"][:40].rsplit(" ", 1)[0]
                resolved[wo_dict["work_order_number"]] = wo_dict["title"]

    # Phase 2: propagate resolved titles to turn trade dicts
    for turn in data.get("turns", []):
        for trade in turn.get("trades", []):
            final = resolved.get(trade["work_order_number"])
            if final is not None:
                trade["title"] = final

    return title_path_counts


def _build_turn_prompt_section(turns, data):
    """Build the unit-turn section of the AI prompt.

    Collects zInspector items from COMPLETED work orders in each turn only.
    Outstanding work is already shown by the "Still open" trade lines in the
    template — the summary sentence must describe only what is done.
    """
    if not turns:
        return ""

    # Index WO dicts by work_order_number for fast lookup
    wo_index = {}
    for bucket in ("open", "scheduled", "completed", "cancelled"):
        for group in data.get(bucket, []):
            for wo in group.get("work_orders", []):
                wo_index[str(wo["work_order_number"])] = wo

    sections = []
    for turn in turns:
        # Only completed WOs — outstanding work is covered by trade lines
        completed_nums = [
            str(n) for n in turn.get("work_order_numbers", {}).get("completed", [])
        ]
        if not completed_nums:
            continue

        completed_items = []
        for num in completed_nums:
            wo = wo_index.get(num)
            if not wo:
                continue
            zi_items = wo.get("zi_items")
            if zi_items:
                completed_items.extend(_format_zi_items_for_prompt(zi_items))
            elif wo.get("description"):
                completed_items.append(scrub_owner_phrasing(wo["description"][:200]))

        if not completed_items:
            continue

        key = turn["unit_key"]
        addr = turn.get("address", "")
        label = turn.get("unit_label", "")
        header = f"{addr}, {label}" if label else addr
        lines = [f"  [TURN:{key}] {header} — completed items:"]
        for item in completed_items:
            lines.append(f"    {item}")
        sections.append("\n".join(lines))

    if not sections:
        return ""
    return "Unit turns:\n" + "\n".join(sections)


def _build_maintenance_prompt_work_orders(
    data, portfolio_name, period_start, period_end,
    *, name_re=None, send_date=None,
):
    """
    Build the AI prompt for a portfolio-grain maintenance note using WorkOrder data.

    Owner-agnostic — no owner name, no cross-portfolio references.
    AI returns: {"wo_summaries": {"<id>": "..."}, "wo_titles": {"<id>": "..."}, "turn_summaries": {"<key>": "..."}}
    """
    from maintenance.sanitizers import format_owner_date

    payload_kwargs = {"name_re": name_re, "send_date": send_date}
    open_items = _build_work_order_payload(
        data["open"], "Open", **payload_kwargs
    )
    scheduled = _build_work_order_payload(
        data["scheduled"], "Scheduled", **payload_kwargs
    )
    completed = _build_work_order_payload(
        data["completed"], "Completed last week", **payload_kwargs
    )
    cancelled = _build_work_order_payload(
        data["cancelled"], "Cancelled last week", **payload_kwargs
    )
    turn_section = _build_turn_prompt_section(data.get("turns", []), data)

    period_start_display = format_owner_date(period_start)
    period_end_display = format_owner_date(period_end)

    prompt = (
        f'Write a maintenance update for the portfolio "{portfolio_name}".\n'
        f"Period: {period_start_display} to {period_end_display}.\n\n"
        f"{open_items}\n\n"
        f"{scheduled}\n\n"
        f"{completed}\n\n"
        f"{cancelled}\n\n"
    )
    if turn_section:
        prompt += f"{turn_section}\n\n"

    prompt += (
        "Write:\n"
        "1. For each work order identified by its [ID], a concise 1-2 sentence "
        "summary. Do NOT include the ID or dollar figures in the summary text.\n"
        "   For punch-list work orders (multiple inspection items), write a concise "
        "summary of roughly 25-30 words that groups similar work, leading with "
        "the largest categories and compressing the tail — e.g. 'Light fixtures "
        "in three rooms, touch-up paint, closet cleanouts, a smoke alarm and a "
        "cabinet repair — 16 items in all.' Do not state the property address or "
        "the completion date (the card already shows both). State only facts from "
        "the items given; do not add detail.\n"
        "   For each non-punch-list work order, also write a short title: "
        "2-5 words, hard cap 40 characters. Describe the work — what is "
        "being done, not who or where. Derived strictly from the description; "
        "do not infer or embellish. Examples: 'Replace garbage disposal', "
        "'Patch drywall crack', 'Exterior gate repair'.\n"
    )
    if turn_section:
        prompt += (
            "2. For each unit turn identified by [TURN:<key>], write ONE sentence "
            "listing the completed work — not per-trade, but as a single plain "
            "list. Hard cap 45 words, target 35. Lead with the largest or most "
            "substantial item, then the rest. No completion verbs (no 'were "
            "completed', 'were addressed', 'were finished' — everything is already "
            "under a 'Completed' heading). No preamble, no counts. Do not restate "
            "the address, dates, or trade names. State only facts from the items.\n"
        )

    prompt += (
        "\nReturn valid JSON only: "
        '{"wo_summaries": {"<id>": "..."}, '
        '"wo_titles": {"<id>": "..."}'
    )
    if turn_section:
        prompt += ', "turn_summaries": {"<key>": "..."}'
    prompt += "}"

    return prompt


def _format_period_label(period_type, period_start, period_end):
    """Build a human-readable label for the reporting period."""
    if period_type == "monthly":
        return f"{period_start.strftime('%B %Y')}"
    # weekly (default)
    return (
        f"{period_start.strftime('%b %d')} – "
        f"{period_end.strftime('%b %d, %Y')}"
    )


def _call_anthropic(voice_guide_text, user_prompt, _retry=False, required_keys=("intro",)):
    """
    Call the Anthropic API with a voice guide and user prompt.

    Returns (parsed_dict, None) on success, or (None, rejection_reason) on
    failure.  On stop_reason=="max_tokens" the call is retried once; the
    retry runs ALL gate checks (JSON, required keys, meta-language).
    """
    model = getattr(settings, "ANTHROPIC_MODEL", "claude-sonnet-4-6")

    client = anthropic.Anthropic()
    response = client.messages.create(
        model=model,
        max_tokens=4000,
        temperature=0.3,
        system=f"You are a property management communications assistant.\n\n{voice_guide_text}",
        messages=[{"role": "user", "content": user_prompt}],
    )

    # Truncation: retry once, then reject
    if response.stop_reason == "max_tokens":
        if not _retry:
            logger.warning(
                "comms_anthropic_truncated_retrying",
                extra={"stop_reason": response.stop_reason},
            )
            return _call_anthropic(voice_guide_text, user_prompt, _retry=True, required_keys=required_keys)
        logger.warning("comms_anthropic_rejected", extra={"reason": "truncated"})
        return (None, "truncated")

    raw_text = response.content[0].text.strip()

    # Strip markdown fences if present
    if raw_text.startswith("```"):
        lines = raw_text.split("\n")
        lines = [l for l in lines if not l.strip().startswith("```")]
        raw_text = "\n".join(lines).strip()

    # Gate: meta-language check (on raw text before JSON parse)
    meta_hit = _check_meta_language(raw_text)
    if meta_hit:
        logger.warning("comms_anthropic_rejected", extra={"reason": "meta_language"})
        return (None, "meta_language")

    # Gate: valid JSON
    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError:
        logger.error(
            "comms_anthropic_json_parse_error",
            extra={"raw_text": raw_text[:500]},
        )
        logger.warning("comms_anthropic_rejected", extra={"reason": "invalid_json"})
        return (None, "invalid_json")

    # Gate: required keys
    missing = [k for k in required_keys if k not in parsed]
    if missing:
        logger.warning(
            "comms_anthropic_rejected",
            extra={
                "reason": "missing_keys",
                "missing_keys": missing,
                "present_keys": list(parsed.keys()),
            },
        )
        return (None, "missing_keys")

    return (parsed, None)


# ---------------------------------------------------------------------------
# Per-product prompt builders
# ---------------------------------------------------------------------------


CATEGORY_LABELS = {
    "renewal": "Lease Renewals",
    "move_out": "Move Outs",
    "move_in": "Move Ins",
    "rehab_to_turn": "Rehab to Turn",
    "issues": "Issues",
    "onboarding": "Onboarding",
    "late_rent": "Late Rent",
    "offboarding": "Offboarding",
    "marketing": "Property Marketing",
    "application": "Applications",
}


def _build_process_payload(processes, category_label):
    """Format a list of process dicts into structured text for the AI prompt."""
    if not processes:
        return ""
    lines = [f"{category_label} ({len(processes)}):"]
    for p in processes:
        parts = [f"  - [{p['process_id']}]", f"Name: {p['name']}"]
        if p.get("address"):
            parts.append(f"Address: {p['address']}")
        if p.get("unit_number"):
            parts.append(f"Unit: {p['unit_number']}")
        if p.get("stage_name"):
            parts.append(f"Stage: {p['stage_name']}")
        if p.get("stage_status"):
            parts.append(f"Status: {p['stage_status']}")
        lines.append(" | ".join(parts))
    return "\n".join(lines)


def _build_monthly_prompt(data, owner_name, period_start, period_end):
    """
    Build the AI prompt for a monthly owner notes email.

    Accepts either the old shape (processes_by_category at top level)
    or the new shape (portfolio_sections list).
    """
    portfolio_sections = data.get("portfolio_sections")
    if portfolio_sections:
        return _build_monthly_prompt_portfolio(
            portfolio_sections, owner_name, period_start, period_end
        )

    # Legacy path: flat processes_by_category (maintenance weekly still uses this)
    sections = []
    by_category = data.get("processes_by_category", {})
    for cat_key, procs in by_category.items():
        label = CATEGORY_LABELS.get(cat_key, cat_key.replace("_", " ").title())
        payload = _build_process_payload(procs, label)
        if payload:
            sections.append(payload)

    processes_text = "\n\n".join(sections) if sections else "No processes to report."

    return (
        f"Write a monthly owner update email for {owner_name}.\n"
        f"Period: {period_start.strftime('%B %Y')}.\n\n"
        f"{processes_text}\n\n"
        "Write:\n"
        "1. A brief intro (2-3 sentences summarizing the month's activity by "
        "category count)\n"
        "2. For each process identified by its [ID], a concise 1-2 sentence "
        "summary. Do NOT include the ID in the summary text.\n\n"
        'Return valid JSON only: {"intro": "...", "process_summaries": {"<id>": "..."}}'
    )


def _build_monthly_prompt_portfolio(portfolio_sections, owner_name, period_start, period_end):
    """Build the AI prompt for a portfolio-organized monthly owner notes email."""
    parts = [
        f"Write a monthly owner update email for {owner_name}.",
        f"Period: {period_start.strftime('%B %Y')}.",
        "",
    ]

    for section in portfolio_sections:
        parts.append(f"=== Portfolio: {section['portfolio_name']} ===")

        # Financials are rendered separately — NOT passed to the AI prompt.

        # Maintenance summary
        maint = section.get("maintenance", {})
        if maint.get("_has_data"):
            parts.append(
                f"Maintenance: {maint['open_count']} open, "
                f"{maint['closed_count']} closed, "
                f"{maint['canceled_count']} canceled"
            )
        else:
            parts.append("Maintenance: No activity this period.")

        # Pipeline activity
        pipeline = section.get("pipeline", {})
        by_category = pipeline.get("processes_by_category", {})
        if by_category:
            for cat_key, procs in by_category.items():
                label = CATEGORY_LABELS.get(cat_key, cat_key.replace("_", " ").title())
                payload = _build_process_payload(procs, label)
                if payload:
                    parts.append(payload)
        else:
            parts.append("Pipeline: No processes to report.")

        parts.append("")

    parts.append(
        "Write:\n"
        "1. A brief intro (2-3 sentences summarizing the month's activity "
        "across all portfolios)\n"
        "2. For each process identified by its [ID], a concise 1-2 sentence "
        "summary. Do NOT include the ID in the summary text.\n\n"
        'Return valid JSON only: {"intro": "...", "process_summaries": {"<id>": "..."}}'
    )

    return "\n".join(parts)


def _get_portfolio_display_identifier(portfolio_name, units_list):
    """Return the street address for single-property portfolios, else the portfolio name."""
    distinct_addresses = sorted({
        u["address"] for u in units_list if u.get("address")
    })
    if len(distinct_addresses) == 1:
        return distinct_addresses[0]
    return portfolio_name


def get_portfolio_display_name(portfolio):
    """Return the display name for a portfolio (street address if single-property, else LLC name).

    Runs a lightweight query for distinct property addresses — does NOT build
    the full units_list that build_portfolio_section needs for multi-unit rendering.
    """
    from core.models import Unit

    addresses = list(
        Unit.objects.filter(
            property__portfolio=portfolio, is_active=True,
        ).select_related("property").values_list(
            "property__address_line_1", flat=True,
        ).distinct()
    )
    units_list = [{"address": a} for a in addresses]
    return _get_portfolio_display_identifier(portfolio.name, units_list)


# Precompiled regex: entity/business suffixes that indicate a non-person name.
_ENTITY_WORD_RE = re.compile(
    r"\b(?:LLC|L\.L\.C\.|Inc|Corp|Corporation|Co|Company|LP|LLP|Trust"
    r"|Holdings|Properties|Partners|Group|Investments|Ventures|Enterprises)\b",
    re.IGNORECASE,
)


def _owner_greeting_name(owner):
    """Return a safe first name for 'Hi {name},' greetings.

    Resolution order:
      1. owner.first_name — if present and not digit-starting
      2. owner.contact_first_name — human contact linked to entity's portfolio
      3. first word of owner.name — if it's a real name (not a digit,
         and name is not an entity like LLC/Inc/Trust)
      4. "there" — safe fallback
    """
    first = (getattr(owner, "first_name", "") or "").strip()
    if first and not first[0].isdigit():
        return first

    contact = (getattr(owner, "contact_first_name", "") or "").strip()
    if contact:
        return contact

    full = (getattr(owner, "name", "") or "").strip()
    if full and not full[0].isdigit() and not _ENTITY_WORD_RE.search(full):
        return full.split()[0]

    return "there"


from comms.feed import render_feed_block, render_watching_block, maintenance_fact_text, _humanize_category, build_maintenance_text_index, enrich_structured_note, _build_listing_line  # noqa: E402


def _build_single_portfolio_prompt(section, period_start, as_of_date):
    """
    Build an OWNER-AGNOSTIC AI prompt for a single portfolio's monthly note.

    The note covers only this portfolio's operations — no owner name, no
    cross-portfolio references, no "your other properties." Output is a
    self-contained fragment headed by the portfolio name, so concatenating
    several reads cleanly.

    as_of_date: date — the generation date, used for tense rules.

    Passes structured facts per process: status_line, activity_band,
    surfaced_fragments, address, unit_number.
    Passes Mason maintenance detail: per-WO description, completion text,
    cost, open/cancelled status, and deferred items.
    """
    unit_count = section.get("unit_count", 1)
    structure = "MULTI-UNIT" if unit_count > 1 else "SINGLE-UNIT"

    identifier = _get_portfolio_display_identifier(
        section["portfolio_name"], section.get("units", [])
    )

    feed_events = section.get("feed_events", [])
    watching_events = section.get("watching_events", [])
    word_limit = _compute_word_limit(feed_events, watching_events)

    parts = [
        f"Render a monthly operational summary for the portfolio "
        f'"{identifier}" ({structure}, {unit_count} unit{"s" if unit_count != 1 else ""}).',
        f"Period: {period_start.strftime('%B %Y')}.",
        "",
        "IMPORTANT RULES:",
        "- Do NOT address or greet any owner by name.",
        '- Do NOT reference "your other properties" or any other portfolio.',
        "- Write a self-contained update for THIS portfolio only.",
        '- Use first person plural ("We", "Our team").',
        "- NEVER expose numeric task counts or work-order counts.",
        "- NEVER name any vendor, contractor, or company. Describe the work or "
        "trade (e.g. \"chimney inspection\"), not who performed it.",
        "- Dollar figures may appear ONLY if they exactly match a figure in "
        "the Cost Facts or a rent amount shown in the Feed or Watching blocks. Never compute, total, or estimate.",
        "- A 'since' date on a Watching line is the date that item was first "
        "opened or reported, and nothing more. Never describe it as the start "
        "of a balance, a debt, an occupancy, or any other state.",
        "- Never state or imply an order between two events unless their dates "
        "in the Feed show it. Do not write that one thing happened before, "
        "after, or because of another unless the dates say so.",
        "- State a fact completely or leave it out. If a Feed line gives both "
        "an old and a new value, give both.",
        "- Do not combine separate facts into a claim the facts don't state "
        '(e.g. "three units turned over simultaneously").',
        "- No internal operations language: no \"recall\", no vendor QA detail "
        "(e.g. which dryers a vendor missed), no internal task deadlines. "
        "State outcome and next step only.",
        "- Open items reported after the period end may appear in "
        "What We're Watching.",
        "- The intro and all sections describe only units that appear in the "
        "Feed or Watching blocks. Never mention, name, or reference a unit "
        "with no activity, and never state or imply how many units had no "
        "activity.",
        "- When a Watching item has a scheduled date, state only the "
        "scheduled date. Do not also state the since date.",
        f"- HARD LIMIT: {word_limit} words total for the entire note (intro + "
        "all timeline lines + all still_open lines combined). "
        "Be concise.",
        "",
    ]

    # Financials are rendered separately — NOT passed to the AI prompt.

    # ── Mason maintenance facts ──────────────────────────────────────
    mason = section.get("mason_maintenance", {})
    mason_completed = mason.get("completed", [])
    cost_facts = mason.get("cost_facts", {})
    has_unattributed = section.get("has_unattributed_costs", False)
    text_index = section.get("text_index", {})

    if mason.get("_has_data"):
        # Cost facts for dollar validator
        if cost_facts:
            parts.append("=== Cost Facts ===")
            for wo in mason_completed:
                if wo.get("cost") is not None and wo.get("rentvine_id"):
                    label = maintenance_fact_text(
                        wo.get("work_order_number"), None,
                        _humanize_category(wo.get("category")), text_index,
                        title_only=True,
                    )
                    parts.append(f"${wo['cost']:,.2f} — {label}")
            parts.append("")

    else:
        # Fall back to RentVine summary counts when Mason sweep unavailable
        maint = section.get("maintenance", {})
        summary_line = maint.get("summary_line", "")
        if summary_line:
            parts.append(f"Maintenance: {summary_line}")
        elif maint.get("_has_data"):
            parts.append("Maintenance: Some work orders this period.")
        else:
            parts.append("Maintenance: No activity this period.")

    if has_unattributed:
        parts.append(
            "Unattributed maintenance costs: yes — additional maintenance "
            "expenses appear on the owner statement that are not linked to "
            "a specific work order."
        )

    # ── Feed and Watching blocks ─────────────────────────────────────
    as_of_str = as_of_date.isoformat()
    if feed_events:
        parts.append("")
        parts.append(render_feed_block(feed_events, as_of_date=as_of_str))
    if watching_events:
        watching_text = render_watching_block(watching_events, as_of_date=as_of_str)
        if watching_text:
            parts.append("")
            parts.append(watching_text)

    parts.append("")
    parts.append(
        "FORMAT:\n\n"
        f"Today's date: {as_of_str}. Use past tense for anything that "
        "happened or was scheduled before this date. Use present/future "
        "tense only for items scheduled after this date.\n\n"
        "Write:\n"
        "1. A brief intro — lead with the most significant actual item, not a "
        "generic energy assessment. 2-3 sentences max, fewer if the month was "
        "quiet.\n"
        "2. For EVERY event labelled [eN] in the Feed, a timeline entry — "
        "one entry per label, same order as the Feed, no omissions, no "
        "merging. Each entry is a single sentence restating the fact in "
        "owner-facing prose. Never restate the event's own date in the "
        "line; the system shows it. "
        "If Cost Facts gives a cost for a maintenance item, append it. "
        "NEVER write \"no additional cost\", \"no cost\", or any phrase that "
        "implies a cost existed when there is none. "
        "NEVER state how many items were completed, open, or in progress. "
        "No vendor findings, no history of prior visits, no QA detail.\n"
        "3. For EVERY item labelled [wN] in Watching, a still_open entry — "
        "one entry per label, same order as Watching, no omissions, no "
        "merging. Each entry is ONE SENTENCE, MAX 20 WORDS. "
        "No explanation of vendor findings, no disputing a vendor's "
        "conclusion, no history of prior visits. "
        "For a deferred item, state the reason given in the fact "
        "(e.g. owner declined, determined not necessary). Never omit it.\n"
        "An item in timeline must NOT be repeated in still_open.\n"
        "NEVER add parenthetical labels like \"(listing)\", \"(collections)\", "
        "\"(leasing)\", \"(vacancy)\", or \"(fireplace)\". If the Feed does not "
        "supply a label, do not invent one.\n"
        "For process events (tagged with [ID] in fact_text): render the "
        "status_line faithfully. Weave surfaced_fragments naturally. Use "
        "activity_band as color but NEVER expose raw counts. Do NOT include "
        "the process ID in the summary text.\n"
        "State rent_amount verbatim when present — never compute or total.\n\n"
        "Return valid JSON only:\n"
        '{"intro": "...", '
        '"timeline": [{"ref": "e1", "line": "..."}, ...], '
        '"still_open": [{"ref": "w1", "line": "..."}, ...]}'
    )

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Dollar validation
# ---------------------------------------------------------------------------

_DOLLAR_RE = re.compile(r"\$\d+(?:,\d{3})*(?:\.\d{2})?")


def _extract_leasing_dollar_amounts(feed_events, watching_events):
    """Extract dollar amounts from leasing feed/watching events.

    Returns a set of dollar strings (e.g. {"$1,795", "$1,795.00"}) matching
    the same format _DOLLAR_RE finds, so the validator can allow them.
    Handles both FeedEvent dataclass instances and plain dicts.
    """
    amounts = set()
    for ev in list(feed_events) + list(watching_events):
        src = getattr(ev, "source", None) if not isinstance(ev, dict) else ev.get("source")
        if src not in ("leasing", "lease"):
            continue
        text = getattr(ev, "fact_text", "") if not isinstance(ev, dict) else ev.get("fact_text", "")
        for m in _DOLLAR_RE.findall(text):
            amounts.add(m)
            if "." not in m:
                amounts.add(m + ".00")
    return amounts


def _validate_dollar_amounts(ai_result, cost_facts, leasing_amounts=None):
    """
    Extract every $X.XX from AI output and verify each matches a cost
    passed in Cost Facts or a leasing rent amount. Returns list of mismatched
    dollar strings (empty = clean).
    """
    allowed = set()
    for amount in cost_facts.values():
        # Canonical: $1,234.56
        allowed.add(f"${amount:,.2f}")
        # Without cents when .00
        if amount == int(amount):
            allowed.add(f"${int(amount):,}")

    if leasing_amounts:
        allowed.update(leasing_amounts)

    all_text = _collect_ai_text(ai_result)

    found = _DOLLAR_RE.findall(all_text)
    return [d for d in found if d not in allowed]


def _collect_ai_text(ai_result):
    """Collect all free-text from AI result (new labelled shape or legacy)."""
    parts = [ai_result.get("intro", "")]
    # New labelled shape
    for entry in ai_result.get("timeline", []):
        if isinstance(entry, dict):
            parts.append(entry.get("line", ""))
    for entry in ai_result.get("still_open", []):
        if isinstance(entry, dict):
            parts.append(entry.get("line", ""))
    # Legacy keys (still used by maintenance notes, internal-language check)
    parts.append(ai_result.get("maintenance_summary", ""))
    parts.append(ai_result.get("watching", ""))
    for v in ai_result.get("process_summaries", {}).values():
        parts.append(v)
    return " ".join(filter(None, parts))


def _compute_word_limit(feed_events, watching_events):
    """150 + 50 × distinct active units, floor 200.

    A unit is identified by (address, unit_number).  Property-level events
    (empty unit_number) count as one unit per unique address.
    """
    locations = set()
    for ev in list(feed_events) + list(watching_events):
        locations.add((ev.address, ev.unit_number))
    return max(200, 150 + 50 * len(locations))


def _validate_word_count(ai_result, feed_events=(), watching_events=()):
    """Count words across all AI output fields.

    Uses _compute_word_limit to derive the limit from the number of distinct
    active units.  Returns the word count if it exceeds the limit, else None.
    """
    limit = _compute_word_limit(feed_events, watching_events)
    all_text = _collect_ai_text(ai_result)
    count = len(all_text.split())
    return count if count > limit else None


_MONTH_NAMES = {
    1: ("January", "Jan"), 2: ("February", "Feb"), 3: ("March", "Mar"),
    4: ("April", "Apr"), 5: ("May", "May"), 6: ("June", "Jun"),
    7: ("July", "Jul"), 8: ("August", "Aug"), 9: ("September", "Sep"),
    10: ("October", "Oct"), 11: ("November", "Nov"), 12: ("December", "Dec"),
}

_ORDINAL_SUFFIXES = ("st", "nd", "rd", "th")


def _line_contains_own_date(line, date_str):
    """Return True if *line* restates the date in *date_str* (YYYY-MM-DD).

    Checks common English formats: "December 3", "Dec 3rd", "12/03",
    "12/3/2026", and the ISO string itself.  Case-insensitive.
    """
    try:
        d = _date.fromisoformat(date_str)
    except (ValueError, TypeError):
        return False

    lower = line.lower()
    full_name, abbrev = _MONTH_NAMES[d.month]
    day = str(d.day)
    day_zp = f"{d.day:02d}"
    month_zp = f"{d.month:02d}"

    # ISO: "2026-12-03"
    if date_str in line:
        return True

    # "December 3" / "December 3rd" / "December 03" (case-insensitive)
    for name in (full_name.lower(), abbrev.lower()):
        for d_str in (day, day_zp):
            # bare: "december 3"
            if f"{name} {d_str}" in lower:
                return True
            # with ordinal: "december 3rd"
            for suffix in _ORDINAL_SUFFIXES:
                if f"{name} {d_str}{suffix}" in lower:
                    return True

    # Numeric: "12/3", "12/03", "12/3/2026", "12/03/2026"
    for d_str in (day, day_zp):
        for sep in ("/", "-"):
            slug = f"{d.month}{sep}{d_str}"
            if slug in line:
                return True
            slug_zp = f"{month_zp}{sep}{d_str}"
            if slug_zp in line:
                return True

    return False


def _strip_own_date_phrase(line, date_str):
    """Remove a line's own-date phrase when it restates the event date.

    Strips patterns like "on December 3rd", "on Dec 3", "December 3rd",
    etc. — but ONLY when the date matches *date_str* (YYYY-MM-DD).
    Other dates (scheduled dates, etc.) are never touched.

    Returns the cleaned line.
    """
    if not date_str or not line:
        return line
    try:
        d = _date.fromisoformat(date_str)
    except (ValueError, TypeError):
        return line

    full_name, abbrev = _MONTH_NAMES[d.month]
    day = str(d.day)
    day_zp = f"{d.day:02d}"

    # Build patterns in order: longest first so we don't leave fragments.
    # "on December 3rd" / "on Dec 3" / "December 3rd" / "Dec 3"
    patterns = []
    for name in (full_name, abbrev):
        for d_str in (day, day_zp):
            for suffix in _ORDINAL_SUFFIXES:
                patterns.append(rf"\s*on\s+{re.escape(name)}\s+{re.escape(d_str)}{suffix}")
                patterns.append(rf"\s*{re.escape(name)}\s+{re.escape(d_str)}{suffix}")
            patterns.append(rf"\s*on\s+{re.escape(name)}\s+{re.escape(d_str)}(?!\d)")
            patterns.append(rf"\s*{re.escape(name)}\s+{re.escape(d_str)}(?!\d)")

    for pat in patterns:
        line = re.sub(pat, "", line, flags=re.IGNORECASE)

    # Clean up orphaned punctuation: ", ." → ".", "  " → " "
    line = re.sub(r"\s*,\s*\.", ".", line)
    line = re.sub(r"\s{2,}", " ", line)
    return line.strip()


def _flag_redundant_dates(enriched_result):
    """Flag timeline/still_open lines that restate their own event date.

    Returns a list of ref strings (e.g. ["e2", "w1"]), empty if clean.
    This is a soft flag — never causes rejection.
    """
    hits = []
    for entry in (
        enriched_result.get("timeline", [])
        + enriched_result.get("still_open", [])
    ):
        ev_date = entry.get("date")
        if not ev_date:
            continue
        line = entry.get("line", "")
        if _line_contains_own_date(line, ev_date):
            hits.append(entry.get("ref", "?"))
    return hits


def _normalize_ref(raw_ref):
    """Normalize a ref string: strip whitespace, lowercase, strip surrounding []."""
    s = str(raw_ref).strip().lower()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    return s


STATEMENT_NOTE_LINE = (
    "Additional maintenance expenses are detailed in your owner statement."
)


def _strip_statement_habit_entries(ai_result, num_feed_events):
    """Drop timeline entries that are the old-habit statement-note sentence.

    If the model still emits a timeline entry whose ref is outside the
    expected range AND whose line matches STATEMENT_NOTE_LINE exactly,
    silently remove it so validation doesn't reject the whole response.
    Any other unknown ref is left for the validator to flag.

    Mutates ai_result["timeline"] in place.
    """
    timeline = ai_result.get("timeline")
    if not isinstance(timeline, list):
        return
    expected = {f"e{i}" for i in range(1, num_feed_events + 1)}
    cleaned = []
    for entry in timeline:
        if not isinstance(entry, dict):
            cleaned.append(entry)
            continue
        ref = _normalize_ref(entry.get("ref", ""))
        line = entry.get("line", "").strip()
        if ref not in expected and line == STATEMENT_NOTE_LINE:
            # Silently drop old-habit entry
            continue
        cleaned.append(entry)
    ai_result["timeline"] = cleaned


def _validate_labelled_response(ai_result, feed_events, watching_events):
    """Validate that the AI response has exactly the right refs.

    Returns (True, None) on success, (False, reason_string) on failure.
    Checks:
    - timeline is a list of dicts with "ref" and "line" keys.
    - still_open is a list of dicts with "ref" and "line" keys.
    - Every expected ref is present (missing_refs).
    - No unexpected refs (unknown_refs).
    - No duplicate refs (duplicate_refs).

    Refs are normalized before comparison: stripped of whitespace,
    lowercased, and surrounding [] removed.
    """
    expected_feed = {f"e{i}" for i in range(1, len(feed_events) + 1)}
    expected_watch = {f"w{i}" for i in range(1, len(watching_events) + 1)}

    timeline = ai_result.get("timeline")
    if not isinstance(timeline, list):
        if expected_feed:
            return (False, "label_missing_refs")
        timeline = []
    still_open = ai_result.get("still_open")
    if not isinstance(still_open, list):
        if expected_watch:
            return (False, "label_missing_refs")
        still_open = []

    # Validate timeline refs
    feed_refs = []
    for entry in timeline:
        if not isinstance(entry, dict) or "ref" not in entry or "line" not in entry:
            return (False, "label_missing_refs")
        feed_refs.append(_normalize_ref(entry["ref"]))

    feed_ref_set = set(feed_refs)
    if len(feed_refs) != len(feed_ref_set):
        return (False, "label_duplicate_refs")
    missing_feed = expected_feed - feed_ref_set
    if missing_feed:
        return (False, "label_missing_refs")
    unknown_feed = feed_ref_set - expected_feed
    if unknown_feed:
        return (False, "label_unknown_refs")

    # Validate still_open refs
    watch_refs = []
    for entry in still_open:
        if not isinstance(entry, dict) or "ref" not in entry or "line" not in entry:
            return (False, "label_missing_refs")
        watch_refs.append(_normalize_ref(entry["ref"]))

    watch_ref_set = set(watch_refs)
    if len(watch_refs) != len(watch_ref_set):
        return (False, "label_duplicate_refs")
    missing_watch = expected_watch - watch_ref_set
    if missing_watch:
        return (False, "label_missing_refs")
    unknown_watch = watch_ref_set - expected_watch
    if unknown_watch:
        return (False, "label_unknown_refs")

    return (True, None)


# ---------------------------------------------------------------------------
# Internal-language validation
# ---------------------------------------------------------------------------

_BANNED_PHRASES = [
    "recall",
    "duct path",
    "not addressed during",
    "does not fully align",
    "vendor missed",
    "qa",
]

_BANNED_PHRASE_RES = [
    re.compile(r"\b" + re.escape(phrase) + r"\b", re.IGNORECASE)
    for phrase in _BANNED_PHRASES
]

_META_LANGUAGE_PHRASES = [
    "Feed block", "Watching block", "blocks provided", "process IDs",
    "status_line", "activity_band", "surfaced_fragments",
    "I need to", "I need the", "Could you provide", "I have no",
    "as instructed", "the prompt", "the rules",
]

_META_LANGUAGE_RES = [
    re.compile(r"\b" + re.escape(phrase) + r"\b", re.IGNORECASE)
    for phrase in _META_LANGUAGE_PHRASES
]


def _check_meta_language(raw_text):
    """Scan raw model output for meta-language that indicates a broken response.

    Returns the first matched phrase (lowercase), or None if clean.
    """
    for phrase, pattern in zip(_META_LANGUAGE_PHRASES, _META_LANGUAGE_RES):
        if pattern.search(raw_text):
            return phrase.lower()
    return None


def _check_internal_language(ai_result):
    """Scan ALL AI text for banned internal-language phrases.

    Returns a deduplicated list of matched phrases (lower-cased), or empty
    list if clean.  Uses word-boundary matching, case-insensitive.
    """
    all_text = _collect_ai_text(ai_result)

    hits = []
    for phrase, pattern in zip(_BANNED_PHRASES, _BANNED_PHRASE_RES):
        if pattern.search(all_text):
            hits.append(phrase)
    return hits


# ---------------------------------------------------------------------------
# Per-product context builders
# ---------------------------------------------------------------------------


def _build_monthly_context(data, ai_result, period_label):
    """
    Attach AI summaries to process dicts and build the monthly template context.

    Handles both the old shape (processes_by_category at top level)
    and the new shape (portfolio_sections list).
    """
    summaries = ai_result.get("process_summaries", {})

    portfolio_sections = data.get("portfolio_sections")
    if portfolio_sections:
        return _build_monthly_context_portfolio(
            data, ai_result, period_label, summaries
        )

    # Legacy path: flat processes_by_category
    by_category = data.get("processes_by_category", {})

    categories = []
    for cat_key, procs in by_category.items():
        label = CATEGORY_LABELS.get(cat_key, cat_key.replace("_", " ").title())
        for proc in procs:
            pid = str(proc.get("process_id", ""))
            proc["ai_summary"] = summaries.get(pid, "")
        categories.append({
            "key": cat_key,
            "label": label,
            "processes": procs,
            "count": len(procs),
        })

    return {
        "owner_first_name": data["owner_first_name"],
        "ai_intro": ai_result.get("intro", ""),
        "categories": categories,
        "total_count": data.get("total_count", 0),
        "period_label": period_label,
    }


def _build_monthly_context_portfolio(data, ai_result, period_label, summaries):
    """Build template context for the portfolio-organized monthly owner notes."""
    portfolio_sections = data["portfolio_sections"]

    template_sections = []
    total_count = 0

    for section in portfolio_sections:
        # Financial data
        fin = section.get("financials", {})

        # Statement period label (pre-formatted by format_statement_financials)
        stmt_period = fin.get("statement_period", "")

        # Maintenance summary
        maint = section.get("maintenance", {})

        # Pipeline categories with AI summaries attached
        pipeline = section.get("pipeline", {})
        by_category = pipeline.get("processes_by_category", {})
        categories = []
        for cat_key, procs in by_category.items():
            label = CATEGORY_LABELS.get(cat_key, cat_key.replace("_", " ").title())
            for proc in procs:
                pid = str(proc.get("process_id", ""))
                proc["ai_summary"] = summaries.get(pid, "")
            categories.append({
                "key": cat_key,
                "label": label,
                "processes": procs,
                "count": len(procs),
            })
            total_count += len(procs)

        # Re-key maintenance dict to avoid underscore-prefixed keys
        # (Django templates forbid accessing _has_data)
        template_maint = {
            "has_data": maint.get("_has_data", False),
            "open_count": maint.get("open_count", 0),
            "closed_count": maint.get("closed_count", 0),
            "canceled_count": maint.get("canceled_count", 0),
        }

        template_sections.append({
            "portfolio_name": section["portfolio_name"],
            "display_name": section.get("display_name", section["portfolio_name"]),
            "has_financials": bool(fin),
            "statement_period": stmt_period,
            "total_income": fin.get("total_income"),
            "total_expenses": fin.get("total_expenses"),
            "total_distribution": fin.get("total_distribution"),
            "ending_balance": fin.get("ending_balance"),
            "maintenance": template_maint,
            "categories": categories,
        })

    return {
        "owner_first_name": data["owner_first_name"],
        "ai_intro": ai_result.get("intro", ""),
        "portfolio_sections": template_sections,
        "total_count": total_count,
        "period_label": period_label,
    }


def _build_generated_note(ai_result, data, product_name):
    """
    Concatenate AI prose into a plain-text note for dashboard editing.

    For maintenance: intro + meld summaries.
    For monthly_owner_notes: intro + maintenance_summary + process summaries
    grouped by category + watching.
    """
    parts = []
    intro = ai_result.get("intro", "")
    if intro:
        parts.append(intro)

    if product_name == "monthly_owner_notes":
        maint_summary = ai_result.get("maintenance_summary", "")
        if maint_summary:
            parts.append(f"Maintenance:\n{maint_summary}")

        summaries = ai_result.get("process_summaries", {})
        by_category = data.get("processes_by_category", {})
        for cat_key, procs in by_category.items():
            label = CATEGORY_LABELS.get(cat_key, cat_key.replace("_", " ").title())
            cat_lines = []
            for proc in procs:
                pid = str(proc.get("process_id", ""))
                summary = summaries.get(pid, "")
                if summary:
                    cat_lines.append(summary)
            if cat_lines:
                parts.append(f"{label}:\n" + "\n".join(f"- {s}" for s in cat_lines))

        watching = ai_result.get("watching", "")
        if watching:
            parts.append(f"What We're Watching:\n{watching}")
    else:
        # Maintenance or generic — meld summaries
        summaries = ai_result.get("meld_summaries", {})
        if summaries:
            parts.append(
                "\n".join(f"- {s}" for s in summaries.values() if s)
            )

    return "\n\n".join(parts)


def _fmt_money(value):
    """Format a numeric value as $X,XXX.XX."""
    try:
        return f"${float(value):,.2f}"
    except (TypeError, ValueError):
        return "$0.00"


def _render_financials_html(context):
    """
    Render the financials_html fragment for the SendGrid dynamic template.

    One styled block per portfolio with a financial summary table.
    Uses inline CSS matching the Vesta brand.
    """
    from django.utils.html import escape

    sections = context.get("portfolio_sections", [])
    if not sections:
        return ""

    parts = []
    for section in sections:
        name = escape(section.get("display_name", section["portfolio_name"]))

        parts.append(
            f'<h2 style="margin:24px 0 8px; font-family:Helvetica,Arial,sans-serif; '
            f'font-size:20px; font-weight:700; color:#1E3D58; '
            f'border-bottom:3px solid #1E3D58; padding-bottom:8px;">'
            f'{name}</h2>'
        )

        if section.get("has_financials"):
            stmt_period = section.get("statement_period", "")

            parts.append(
                '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
                'style="background-color:#EFF5F9; border-radius:6px; margin:8px 0 16px;">'
                '<tr><td style="padding:16px;">'
            )

            if stmt_period:
                parts.append(
                    f'<p style="margin:0 0 8px; font-family:Helvetica,Arial,sans-serif; '
                    f'font-size:12px; color:#6EA5CD; text-transform:uppercase; '
                    f'letter-spacing:0.5px;">Statement Period: {escape(stmt_period)}</p>'
                )

            rows = [
                ("Income", _fmt_money(section.get("total_income")), "#1E3D58", False),
                ("Expenses", _fmt_money(section.get("total_expenses")), "#1E3D58", False),
                ("Distribution", _fmt_money(section.get("total_distribution")), "#059669", False),
                ("Ending Balance", _fmt_money(section.get("ending_balance")), "#1E3D58", True),
            ]

            parts.append(
                '<table role="presentation" width="100%" cellpadding="0" cellspacing="0">'
            )
            for label, value, color, is_total in rows:
                border = "border-top:1px solid #d1d5db; " if is_total else ""
                weight = "700" if is_total else "600"
                parts.append(
                    f'<tr>'
                    f'<td style="padding:4px 0; {border}'
                    f'font-family:Helvetica,Arial,sans-serif; font-size:14px; '
                    f'color:#555555;">{label}</td>'
                    f'<td style="padding:4px 0; {border}'
                    f'font-family:Helvetica,Arial,sans-serif; font-size:14px; '
                    f'font-weight:{weight}; color:{color}; text-align:right;">'
                    f'{value}</td>'
                    f'</tr>'
                )
            parts.append('</table>')
            parts.append('</td></tr></table>')
        else:
            parts.append(
                '<p style="margin:8px 0 16px; font-family:Georgia,serif; '
                'font-size:14px; color:#9ca3af; font-style:italic;">'
                'No financial statement available yet.</p>'
            )

    return "\n".join(parts)


_BULLET_PREFIX_RE = re.compile(r"^[-•*]\s+")


def _render_bullet_section(parts, text, escape):
    """Render AI bullet text as ``<ul>/<li>`` with brand styles.

    Detects lines starting with ``- ``, ``• ``, or ``* `` as bullets.
    Non-bullet lines are rendered as ``<p>`` (e.g. address sub-headers the AI
    may produce).  If the text contains no bullet markers at all, the whole
    block is rendered as a single ``<p>`` for graceful degradation.
    """
    _LI_STYLE = (
        'style="margin:0 0 4px; font-family:Georgia,serif; '
        'font-size:15px; line-height:1.6; color:#222222;"'
    )
    _UL_STYLE = (
        'style="margin:0 0 12px; padding-left:20px; '
        'list-style-type:disc;"'
    )
    _P_STYLE = (
        'style="margin:8px 0 4px; font-family:Georgia,serif; '
        'font-size:15px; line-height:1.6; color:#222222; font-weight:600;"'
    )

    lines = text.strip().splitlines()
    has_bullets = any(_BULLET_PREFIX_RE.match(line) for line in lines)

    if not has_bullets:
        # Graceful degradation: plain paragraph
        parts.append(
            f'<p style="margin:0 0 12px; font-family:Georgia,serif; '
            f'font-size:15px; line-height:1.6; color:#222222;">'
            f'{escape(text)}</p>'
        )
        return

    in_list = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            if in_list:
                parts.append("</ul>")
                in_list = False
            continue

        if _BULLET_PREFIX_RE.match(stripped):
            if not in_list:
                parts.append(f"<ul {_UL_STYLE}>")
                in_list = True
            bullet_text = _BULLET_PREFIX_RE.sub("", stripped)
            parts.append(f"<li {_LI_STYLE}>{escape(bullet_text)}</li>")
        else:
            # Non-bullet line (address sub-header)
            if in_list:
                parts.append("</ul>")
                in_list = False
            # Strip markdown bold markers — already rendered bold via CSS
            header = stripped.strip("*").strip()
            parts.append(f"<p {_P_STYLE}>{escape(header)}</p>")

    if in_list:
        parts.append("</ul>")


def _render_notes_html(context):
    """
    Render the notes_html fragment for the SendGrid dynamic template.

    AI intro + portfolio-organized content with unit-grain structure:
    - Single unit: category-grouped bullets + maintenance line
    - Multi-unit: per-unit sections + quiet roll-up + maintenance line

    Inline CSS matching the Vesta brand.
    """
    from django.utils.html import escape

    parts = []

    # AI intro
    ai_intro = context.get("ai_intro", "")
    if ai_intro:
        parts.append(
            f'<p style="margin:0 0 16px; font-family:Georgia,serif; '
            f'font-size:15px; line-height:1.6; color:#555555;">'
            f'{escape(ai_intro)}</p>'
        )

    sections = context.get("portfolio_sections", [])
    for section in sections:
        name = escape(section.get("display_name", section["portfolio_name"]))
        unit_count = section.get("unit_count", 1)
        is_multi_unit = unit_count > 1

        parts.append(
            f'<h2 style="margin:24px 0 8px; font-family:Helvetica,Arial,sans-serif; '
            f'font-size:20px; font-weight:700; color:#1E3D58; '
            f'border-bottom:3px solid #1E3D58; padding-bottom:8px;">'
            f'{name}</h2>'
        )

        categories = section.get("categories", [])

        if is_multi_unit and categories:
            # Multi-unit: group processes by address+unit, render per-unit
            units_with_activity = set()
            for category in categories:
                for process in category.get("processes", []):
                    addr = process.get("address", "")
                    unit_num = process.get("unit_number", "")
                    units_with_activity.add((addr, unit_num))

            # Render per-unit sections
            for addr, unit_num in sorted(units_with_activity):
                header = escape(addr)
                if unit_num:
                    header += f", Unit {escape(str(unit_num))}"
                parts.append(
                    f'<h3 style="margin:16px 0 8px; font-family:Helvetica,Arial,sans-serif; '
                    f'font-size:16px; font-weight:600; color:#1E3D58; '
                    f'border-bottom:2px solid #6EA5CD; padding-bottom:6px;">'
                    f'{header}</h3>'
                )

                for category in categories:
                    for process in category.get("processes", []):
                        p_addr = process.get("address", "")
                        p_unit = process.get("unit_number", "")
                        if (p_addr, p_unit) != (addr, unit_num):
                            continue
                        _render_process_block(parts, process, escape)

            # Quiet roll-up (precomputed by compute_quiet_rollup)
            qr = section.get("quiet_rollup", {})
            if not qr.get("suppress") and qr.get("remaining", 0) > 0:
                remaining = qr["remaining"]
                parts.append(
                    f'<p style="margin:12px 0; font-family:Georgia,serif; '
                    f'font-size:14px; line-height:1.4; color:#9ca3af; font-style:italic;">'
                    f"The portfolio's remaining {remaining} "
                    f'unit{"s" if remaining != 1 else ""} had no leasing or '
                    f'operational changes this month.</p>'
                )

        elif categories:
            # Single-unit: category-grouped bullets
            for category in categories:
                label = escape(category["label"])
                parts.append(
                    f'<h3 style="margin:16px 0 8px; font-family:Helvetica,Arial,sans-serif; '
                    f'font-size:16px; font-weight:600; color:#1E3D58; '
                    f'border-bottom:2px solid #6EA5CD; padding-bottom:6px;">'
                    f'{label}</h3>'
                )
                for process in category.get("processes", []):
                    _render_process_block(parts, process, escape)

        # Other updates (lease, leasing, unmatched process events)
        other_updates = section.get("other_updates", "")
        if other_updates:
            _render_bullet_section(parts, other_updates, escape)

        # Maintenance summary (back-filled from mason timeline entries)
        maint_summary = section.get("maintenance_summary", "")
        if maint_summary:
            parts.append(
                f'<h3 style="margin:16px 0 8px; font-family:Helvetica,Arial,sans-serif; '
                f'font-size:16px; font-weight:600; color:#1E3D58; '
                f'border-bottom:2px solid #6EA5CD; padding-bottom:6px;">'
                f'Maintenance</h3>'
            )
            _render_bullet_section(parts, maint_summary, escape)

        # "What We're Watching" section
        watching = section.get("watching", "")
        if watching:
            parts.append(
                f'<h3 style="margin:16px 0 8px; font-family:Helvetica,Arial,sans-serif; '
                f'font-size:16px; font-weight:600; color:#1E3D58; '
                f'border-bottom:2px solid #6EA5CD; padding-bottom:6px;">'
                f"What We're Watching</h3>"
            )
            _render_bullet_section(parts, watching, escape)

        # No activity fallback
        maint = section.get("maintenance", {})
        has_maint = maint_summary or maint.get("has_data")
        if not has_maint and not categories:
            parts.append(
                '<p style="margin:8px 0 16px; font-family:Georgia,serif; '
                'font-size:14px; color:#9ca3af; font-style:italic;">'
                'No operational activity to report for this portfolio.</p>'
            )

    return "\n".join(parts)


def _render_process_block(parts, process, escape):
    """Render a single process block with AI summary."""
    parts.append(
        '<div style="margin:4px 0 8px; padding:12px 16px; '
        'background-color:#fafafa; border-radius:6px; '
        'border-left:4px solid #6EA5CD;">'
    )

    if process.get("ai_summary"):
        summary = escape(str(process["ai_summary"]))
        parts.append(
            f'<p style="margin:0; font-family:Georgia,serif; '
            f'font-size:14px; line-height:1.4; color:#555555;">'
            f'{summary}</p>'
        )
    else:
        proc_name = escape(str(process.get("name", "")))
        if proc_name:
            parts.append(
                f'<p style="margin:0; font-family:Helvetica,Arial,sans-serif; '
                f'font-size:14px; color:#555555;">{proc_name}</p>'
            )

    parts.append('</div>')


def _render_notes_html_from_text(text):
    """Legacy wrapper — calls the new structure-aware renderer."""
    return _render_owner_notes_html(text)


# Regex: "- Mon D: story" or "- Month D: story"  (date prefix on a bullet)
_DATED_LINE_RE = re.compile(
    r"^-\s+"
    r"((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*"
    r"\s+\d{1,2})"
    r":\s*(.*)$"
)

# Regex: plain bullet "- story"
_BULLET_RE = re.compile(r"^[-•*]\s+(.*)$")


def _render_owner_notes_html(text):
    """Render approved_generated_note text as owner-facing inline-styled HTML.

    Understands the text format produced by _build_single_portfolio_generated_note:
      - Intro paragraph(s)
      - Dated timeline bullets: "- Mon D: story"
      - Plain bullets: "- story"
      - "What We're Watching:" block → rendered as "Still open"

    Hand-edited lines (no bullet marker) render as plain paragraphs, never dropped.
    No portfolio H2 — the financials block already carries that heading.
    """
    from django.utils.html import escape

    if not text or not text.strip():
        return ""

    _P = (
        'style="margin:0 0 12px; font-family:Georgia,serif; '
        'font-size:15px; line-height:1.6; color:#555555;"'
    )
    _H3 = (
        'style="margin:16px 0 8px; font-family:Helvetica,Arial,sans-serif; '
        'font-size:16px; font-weight:600; color:#1E3D58; '
        'border-bottom:2px solid #6EA5CD; padding-bottom:6px;"'
    )
    _TD_DATE = (
        'style="color:#1E3D58; font-family:Helvetica,Arial,sans-serif; '
        'font-size:14px; font-weight:600; white-space:nowrap; '
        'vertical-align:top; padding:4px 12px 4px 0;"'
    )
    _TD_STORY = (
        'style="font-family:Georgia,serif; font-size:15px; '
        'line-height:1.5; color:#555555; vertical-align:top; padding:4px 0;"'
    )
    _LI = (
        'style="margin:0 0 4px; font-family:Georgia,serif; '
        'font-size:15px; line-height:1.6; color:#222222;"'
    )
    _UL = (
        'style="margin:0 0 12px; padding-left:20px; list-style-type:disc;"'
    )

    blocks = text.strip().split("\n\n")
    parts = []

    for block in blocks:
        lines = block.split("\n")

        # Detect "What We're Watching:" header
        if lines[0].strip().lower().startswith("what we're watching"):
            parts.append(f'<h3 {_H3}>Still open</h3>')
            bullet_lines = lines[1:] if len(lines) > 1 else []
            if bullet_lines:
                parts.append(f'<ul {_UL}>')
                for bl in bullet_lines:
                    m = _BULLET_RE.match(bl.strip())
                    content = escape(m.group(1)) if m else escape(bl.strip())
                    if content:
                        parts.append(f'<li {_LI}>{content}</li>')
                parts.append('</ul>')
            continue

        # Check if this block has any bullet lines
        has_bullets = any(
            _DATED_LINE_RE.match(l.strip()) or _BULLET_RE.match(l.strip())
            for l in lines
        )

        if has_bullets:
            # Timeline / bullet block → table
            parts.append(
                '<table style="border-collapse:collapse; width:100%; '
                'margin:0 0 12px;" cellpadding="0" cellspacing="0">'
            )
            for line in lines:
                stripped = line.strip()
                dm = _DATED_LINE_RE.match(stripped)
                if dm:
                    date_part = escape(dm.group(1))
                    story = dm.group(2)
                    # Strip redundant own-date from the story at render time
                    # Parse the date from the prefix to get YYYY-MM-DD
                    iso = _parse_date_prefix(dm.group(1))
                    if iso:
                        story = _strip_own_date_phrase(story, iso)
                    story_escaped = escape(story)
                    parts.append(
                        f'<tr><td {_TD_DATE}>{date_part}</td>'
                        f'<td {_TD_STORY}>{story_escaped}</td></tr>'
                    )
                    continue
                bm = _BULLET_RE.match(stripped)
                if bm:
                    story_escaped = escape(bm.group(1))
                    parts.append(
                        f'<tr><td {_TD_DATE}></td>'
                        f'<td {_TD_STORY}>{story_escaped}</td></tr>'
                    )
                    continue
                # Non-bullet line inside a bullet block (hand-edited)
                if stripped:
                    parts.append(
                        f'<tr><td colspan="2" {_TD_STORY}>'
                        f'{escape(stripped)}</td></tr>'
                    )
            parts.append('</table>')
        else:
            # Plain paragraph block (intro or hand-added text)
            escaped = escape(block).replace("\n", "<br>")
            parts.append(f'<p {_P}>{escaped}</p>')

    return "\n".join(parts)


def _parse_date_prefix(prefix_str):
    """Parse 'Dec 3' or 'December 15' into 'YYYY-MM-DD'.

    Returns the ISO string or None on failure. Appends a dummy year to
    avoid Python 3.13+ DeprecationWarning for year-less strptime.
    """
    import datetime as _dt
    s = prefix_str.strip()
    for fmt in ("%b %d %Y", "%B %d %Y"):
        try:
            parsed = _dt.datetime.strptime(f"{s} 2026", fmt)
            return f"2026-{parsed.month:02d}-{parsed.day:02d}"
        except ValueError:
            continue
    return None


def build_portfolio_section(
    portfolio, period_start, period_end, *,
    prefetched_processes=None, prefetched_tasks_index=None,
    mason_sweep=None,
):
    """
    Pure function. Returns structured data for one portfolio's section
    in the monthly owner email. Cacheable by portfolio.pk.

    When prefetched_processes/prefetched_tasks_index are provided, passes
    them through to the pipeline selector (fetch-once pattern).
    mason_sweep: pre-fetched Mason work order data (fetch-once pattern).
    """
    from maintenance.selectors import (
        get_portfolio_work_order_summary,
        get_portfolio_mason_maintenance_facts,
        get_unattributed_maintenance_costs,
    )
    from integrations.leadsimple.selectors import get_portfolio_pipeline_data
    from core.selectors import get_portfolio_lease_facts
    from core.models import Unit

    # Unit roster for single-unit vs multi-unit rendering
    units_qs = Unit.objects.filter(
        property__portfolio=portfolio, is_active=True,
    ).select_related("property")

    units_list = []
    for unit in units_qs:
        # Detect multi-unit property: >1 active unit on the same property
        sibling_count = Unit.objects.filter(
            property=unit.property, is_active=True,
        ).count()
        units_list.append({
            "address": unit.property.address_line_1,
            "unit_number": unit.unit_number or "",
            "unit_id": unit.pk,
            "property_id": unit.property_id,
            "is_multi_unit": sibling_count > 1,
        })

    # Collect weekly maintenance snapshots for work-order text index
    weekly_maint_notes = PortfolioMaintenanceNote.objects.filter(
        portfolio=portfolio,
        period_type="weekly",
        period_end__gte=period_start,
        period_start__lte=period_end,
        status="approved",
    ).order_by("period_start")

    maint_snapshots = [
        {
            "period_start": n.period_start.isoformat(),
            "period_end": n.period_end.isoformat(),
            "work_order_snapshot": n.work_order_snapshot or {},
        }
        for n in weekly_maint_notes
        if n.work_order_snapshot
    ]

    text_index = build_maintenance_text_index(maint_snapshots)

    # Collect weekly leasing snapshots for structured feed events
    from leasing.models import PortfolioLeasingNote

    weekly_leasing_notes = PortfolioLeasingNote.objects.filter(
        portfolio=portfolio,
        period_type="weekly",
        period_end__gte=period_start,
        period_start__lte=period_end,
        status="approved",
    ).order_by("period_start")

    weekly_snapshots = [
        {
            "period_start": n.period_start.isoformat(),
            "period_end": n.period_end.isoformat(),
            "unit_contexts": (n.unit_snapshot or {}).get("unit_contexts") or [],
        }
        for n in weekly_leasing_notes
        if isinstance(n.unit_snapshot, dict)
    ]

    # Mason maintenance detail (per-WO facts, costs, watch list)
    mason_maintenance = (
        get_portfolio_mason_maintenance_facts(
            portfolio, period_start, period_end, mason_sweep,
        )
        if mason_sweep
        else {"completed": [], "cancelled": [], "open": [],
              "cost_facts": {}, "_has_data": False}
    )

    has_unattributed_costs = get_unattributed_maintenance_costs(
        portfolio, period_start, period_end,
    )

    from accounting.selectors import get_statement_for_period, format_statement_financials

    try:
        stmt = get_statement_for_period(portfolio, period_start, period_end)
        financials = format_statement_financials(stmt) if stmt else {}
    except ValueError:
        logger.warning(
            "comms_duplicate_statements",
            extra={"portfolio": portfolio.name, "period_start": str(period_start)},
        )
        financials = {}

    pipeline = get_portfolio_pipeline_data(
        portfolio, period_start, period_end,
        prefetched_processes=prefetched_processes,
        prefetched_tasks_index=prefetched_tasks_index,
    )
    lease_facts = get_portfolio_lease_facts(portfolio, period_start, period_end)

    # Build chronological feed events from all fact sources
    from comms.feed import (
        from_mason_fact, recommendation_event, from_process_fact,
        from_lease_fact, from_leasing_snapshots, build_feed,
        compute_quiet_rollup, is_portfolio_quiet,
    )

    events = []
    for f in mason_maintenance.get("completed", []):
        events.append(from_mason_fact(f, "completed", text_index=text_index))
        rec = recommendation_event(f, text_index=text_index)
        if rec is not None:
            events.append(rec)
    for f in mason_maintenance.get("open", []):
        events.append(from_mason_fact(f, "open", text_index=text_index))
    for f in mason_maintenance.get("deferred", []):
        events.append(from_mason_fact(f, "deferred", text_index=text_index))
    for cat_key, procs in pipeline.get("processes_by_category", {}).items():
        for p in procs:
            events.append(from_process_fact(p, category=cat_key))
    for e in lease_facts.get("dated_events", []):
        events.append(from_lease_fact(e, "dated"))
    for s in lease_facts.get("standing_situations", []):
        events.append(from_lease_fact(s, "standing"))

    leasing_events = from_leasing_snapshots(
        weekly_snapshots, period_start.isoformat(), period_end.isoformat(),
    )
    events.extend(leasing_events)

    feed_events, watching_events = build_feed(
        events, period_start.isoformat(), period_end.isoformat(),
    )

    quiet_rollup = compute_quiet_rollup(feed_events, watching_events, units_list)

    return {
        "portfolio_name": portfolio.name,
        "display_name": get_portfolio_display_name(portfolio),
        "financials": financials,
        "maintenance": get_portfolio_work_order_summary(
            portfolio, period_start, period_end
        ),
        "mason_maintenance": mason_maintenance,
        "has_unattributed_costs": has_unattributed_costs,
        "text_index": text_index,
        "pipeline": pipeline,
        "lease_facts": lease_facts,
        "mason_available": bool(mason_sweep),
        "feed_events": feed_events,
        "watching_events": watching_events,
        "unit_count": len(units_list),
        "units": units_list,
        "quiet_rollup": quiet_rollup,
    }


def generate_drafts(
    product_name, owner_queryset, period_start, period_end,
    period_type="weekly", dry_run=False,
):
    """
    Generate email drafts for a product and set of owners.

    1. Load registry config and voice guide.
    2. Call the selector per owner.
    3. Call Anthropic for narrative prose.
    4. Render the HTML template.
    5. Write EmailDraft rows (unless dry_run=True).

    If dry_run is True, the selector and Anthropic calls run normally but
    no EmailDraft rows are written. Useful for testing pipeline output.

    Returns dict: {generated, skipped, degraded, errors, error_details}.
    """
    if product_name not in PRODUCTS:
        raise ValueError(f"Unknown product: {product_name}")

    config = PRODUCTS[product_name]
    selector = _load_selector(config["selector"])
    prompt_builder = _load_selector(config["prompt_builder"])
    context_builder = _load_selector(config["context_builder"])
    voice_guide = _get_or_create_voice_guide(config["voice_guide_product"])
    template_name = config["template"]
    subject_template = config.get("subject_template")

    generated = 0
    skipped = 0
    degraded = 0
    errors = []

    for owner in owner_queryset:
        try:
            data = selector(owner, period_start, period_end)

            # Degraded: selector signals it cannot produce reliable data
            if data.get("_degraded", False):
                logger.warning(
                    "comms_selector_degraded",
                    extra={
                        "owner": owner.name,
                        "product": product_name,
                        "period_type": period_type,
                    },
                )
                degraded += 1
                continue

            # Skip if selector reports no data
            if not data.get("_has_data", True):
                logger.info(
                    "comms_no_activity",
                    extra={"owner": owner.name, "product": product_name},
                )
                skipped += 1
                continue

            # Call Anthropic for narrative
            user_prompt = prompt_builder(
                data, data["owner_first_name"], period_start, period_end
            )
            ai_result, _rejection = _call_anthropic(voice_guide.instructions, user_prompt)
            if ai_result is None:
                ai_result = {"intro": ""}

            # Render template
            period_label = _format_period_label(
                period_type, period_start, period_end
            )
            context = context_builder(data, ai_result, period_label)
            body_html = render_to_string(template_name, context)

            if subject_template:
                subject = subject_template.format(period_label=period_label)
            else:
                subject = f"Weekly Maintenance Update — {period_label}"

            # Build plain-text note from AI result
            generated_note = _build_generated_note(
                ai_result, data, product_name
            )

            if dry_run:
                logger.info(
                    "comms_draft_dry_run",
                    extra={
                        "owner": owner.name,
                        "product": product_name,
                        "note_length": len(generated_note),
                    },
                )
                generated += 1
                continue

            # Normalize recipient email for the field, but key on owner
            norm_email = (owner.email or "").strip().lower()

            # Skip if a draft for this owner/period was already sent or approved
            existing = EmailDraft.objects.filter(
                product=product_name,
                owner=owner,
                period_type=period_type,
                period_start=period_start,
            ).first()
            if existing and existing.status in ("sent", "approved"):
                logger.info(
                    "comms_draft_already_locked",
                    extra={
                        "owner": owner.name,
                        "draft_id": existing.pk,
                        "status": existing.status,
                    },
                )
                skipped += 1
                continue

            EmailDraft.objects.update_or_create(
                product=product_name,
                owner=owner,
                period_type=period_type,
                period_start=period_start,
                defaults={
                    "recipient_email": norm_email,
                    "subject": subject,
                    "body_html": body_html,
                    "generated_note": generated_note,
                    "period_end": period_end,
                    "status": "draft",
                    "sent_at": None,
                    "sent_by": None,
                },
            )
            generated += 1

            logger.info(
                "comms_draft_generated",
                extra={
                    "owner": owner.name,
                    "product": product_name,
                    "period_type": period_type,
                },
            )

        except Exception as exc:
            msg = f"Error generating draft for {owner.name}: {exc}"
            logger.exception(msg)
            errors.append(msg)

    return {
        "generated": generated,
        "skipped": skipped,
        "degraded": degraded,
        "errors": len(errors),
        "error_details": errors[:20],
    }


def _normalize_email(email):
    """Normalize email for dedup: strip + lower."""
    return (email or "").strip().lower()


def generate_monthly_notes(
    owner_queryset, period_start, period_end, dry_run=False,
):
    """
    Generate monthly owner notes email drafts — portfolio-organized,
    recipient-email-grain.

    Separate from generate_drafts() to avoid polluting the maintenance path.

    Steps:
        1. Query active Owners with non-blank email.
        2. Group by normalize(email).
        3. For each email group:
           - Union portfolios across owners, dedupe by PK.
           - Pick representative owner (lowest PK).
           - For each portfolio: build_portfolio_section() (cached).
           - Build AI prompt with all sections.
           - Render template.
           - Upsert EmailDraft with recipient_email.

    Returns dict: {generated, skipped, errors, error_details}.
    """
    product_name = "monthly_owner_notes"
    period_type = "monthly"
    subject_template = PRODUCTS[product_name]["subject_template"]

    voice_guide = _get_or_create_voice_guide(product_name)

    # 1. Delete existing drafts in 'draft' status for this period
    existing_locked = EmailDraft.objects.filter(
        product=product_name,
        period_type=period_type,
        period_start=period_start,
        status__in=("sent", "approved"),
    )
    if existing_locked.exists():
        logger.warning(
            "comms_monthly_locked_drafts_exist",
            extra={
                "count": existing_locked.count(),
                "period_start": str(period_start),
            },
        )

    if not dry_run:
        deleted_count = EmailDraft.objects.filter(
            product=product_name,
            period_type=period_type,
            period_start=period_start,
            status="draft",
        ).delete()[0]
        if deleted_count:
            logger.info(
                "comms_monthly_drafts_cleared",
                extra={"deleted": deleted_count, "period_start": str(period_start)},
            )

    # 2. Group owners by normalized email
    email_groups = {}
    for owner in owner_queryset:
        email = _normalize_email(owner.email)
        if not email:
            logger.info(
                "comms_monthly_skip_blank_email",
                extra={"owner": owner.name, "owner_id": owner.pk},
            )
            continue
        email_groups.setdefault(email, []).append(owner)

    generated = 0
    skipped = 0
    errors = []

    # Cache portfolio sections to avoid rebuilding for shared portfolios
    section_cache = {}

    for norm_email, owners in email_groups.items():
        try:
            # Skip if a locked draft exists for this email/period
            existing = EmailDraft.objects.filter(
                product=product_name,
                recipient_email=norm_email,
                period_type=period_type,
                period_start=period_start,
                status__in=("sent", "approved"),
            ).first()
            if existing:
                logger.info(
                    "comms_monthly_draft_locked",
                    extra={
                        "email": norm_email,
                        "draft_id": existing.pk,
                        "status": existing.status,
                    },
                )
                skipped += 1
                continue

            # Union portfolios across all owners sharing this email
            portfolio_pks = set()
            for owner in owners:
                for pk in owner.portfolios.values_list("pk", flat=True):
                    portfolio_pks.add(pk)

            if not portfolio_pks:
                logger.info(
                    "comms_monthly_no_portfolios",
                    extra={"email": norm_email},
                )
                skipped += 1
                continue

            # Representative owner (lowest PK)
            rep_owner = min(owners, key=lambda o: o.pk)

            # Build portfolio sections
            from core.models import Portfolio

            portfolios = Portfolio.objects.filter(
                pk__in=portfolio_pks, is_active=True,
            ).order_by("name")
            portfolio_sections = []
            has_any_data = False

            for portfolio in portfolios:
                if portfolio.pk in section_cache:
                    section = section_cache[portfolio.pk]
                else:
                    section = build_portfolio_section(
                        portfolio, period_start, period_end
                    )
                    section_cache[portfolio.pk] = section

                portfolio_sections.append(section)

                # Check if any section has data
                if (
                    section.get("financials")
                    or section.get("feed_events")
                    or section.get("watching_events")
                    or (not section.get("mason_available") and section.get("maintenance", {}).get("_has_data"))
                ):
                    has_any_data = True

            if not has_any_data:
                logger.info(
                    "comms_monthly_no_activity",
                    extra={"email": norm_email},
                )
                skipped += 1
                continue

            # Build data dict for prompt/context
            owner_first_name = _owner_greeting_name(rep_owner)

            data = {
                "owner_first_name": owner_first_name,
                "portfolio_sections": portfolio_sections,
            }

            # Call Anthropic for narrative
            user_prompt = _build_monthly_prompt(
                data, owner_first_name, period_start, period_end
            )
            ai_result, _rejection = _call_anthropic(voice_guide.instructions, user_prompt)
            if ai_result is None:
                ai_result = {"intro": ""}

            # Render HTML fragments for SendGrid dynamic template
            period_label = _format_period_label(
                period_type, period_start, period_end
            )
            context = _build_monthly_context(data, ai_result, period_label)
            financials_html = _render_financials_html(context)
            notes_html = _render_notes_html(context)
            body_html = json.dumps({
                "financials_html": financials_html,
                "notes_html": notes_html,
            })

            subject = subject_template.format(period_label=period_label)

            # Build plain-text note
            generated_note = _build_generated_note(
                ai_result, data, product_name
            )

            if dry_run:
                logger.info(
                    "comms_monthly_dry_run",
                    extra={
                        "email": norm_email,
                        "portfolios": [s["portfolio_name"] for s in portfolio_sections],
                        "note_length": len(generated_note),
                    },
                )
                generated += 1
                continue

            EmailDraft.objects.update_or_create(
                product=product_name,
                recipient_email=norm_email,
                period_type=period_type,
                period_start=period_start,
                defaults={
                    "owner": rep_owner,
                    "subject": subject,
                    "body_html": body_html,
                    "generated_note": generated_note,
                    "period_end": period_end,
                    "status": "draft",
                    "sent_at": None,
                    "sent_by": None,
                },
            )
            generated += 1

            logger.info(
                "comms_monthly_draft_generated",
                extra={
                    "email": norm_email,
                    "owner": rep_owner.name,
                    "portfolios": [s["portfolio_name"] for s in portfolio_sections],
                },
            )

        except Exception as exc:
            msg = f"Error generating monthly draft for {norm_email}: {exc}"
            logger.exception(msg)
            errors.append(msg)

    return {
        "generated": generated,
        "skipped": skipped,
        "errors": len(errors),
        "error_details": errors[:20],
    }


# ---------------------------------------------------------------------------
# Portfolio-grain generation (Layer 1)
# ---------------------------------------------------------------------------

# In-process guard — prevents concurrent generate_portfolio_notes() runs.
# Uses a monotonic timestamp instead of a boolean so a stuck flag auto-expires.
_portfolio_gen_lock = threading.Lock()
_portfolio_gen_started_at = None  # monotonic timestamp or None
_PORTFOLIO_GEN_TTL = 1800  # seconds — auto-expire a stuck lock


def get_portfolio_generation_scope():
    """Return the queryset of active portfolios in generation scope.

    Shared by the management command, the progress endpoint, and the
    generate API so that "total" is computed identically everywhere.
    """
    from core.models import Portfolio

    return Portfolio.objects.filter(is_active=True).order_by("name")


def _build_single_portfolio_context(section, ai_result, period_label):
    """
    Build template context for a SINGLE portfolio's note rendering.

    Back-fills from the labelled AI response (timeline/still_open) into
    the slots the renderer expects: process ai_summary, maintenance_summary,
    other_updates, watching.  Matches timeline entries to processes by
    FeedEvent.key ("process:<id>").
    """
    feed_events = section.get("feed_events", [])
    watching_events = section.get("watching_events", [])

    # Build ref→line maps from AI result
    timeline = ai_result.get("timeline", [])
    ref_to_line = {}
    for entry in timeline:
        if isinstance(entry, dict):
            ref_to_line[entry.get("ref", "")] = entry.get("line", "")

    still_open = ai_result.get("still_open", [])
    wo_ref_to_line = {}
    for entry in still_open:
        if isinstance(entry, dict):
            wo_ref_to_line[entry.get("ref", "")] = entry.get("line", "")

    # Build process_id index from categories
    pipeline = section.get("pipeline", {})
    by_category = pipeline.get("processes_by_category", {})
    process_index = {}  # pid → proc dict
    for cat_key, procs in by_category.items():
        for proc in procs:
            pid = str(proc.get("process_id", ""))
            if pid:
                process_index[pid] = proc

    # Match timeline entries to slots
    maint_lines = []
    other_lines = []
    for i, ev in enumerate(feed_events, 1):
        ref = f"e{i}"
        line = ref_to_line.get(ref, "")
        if not line:
            continue
        date_str = _format_event_date(ev.date)
        dated_line = f"- {date_str}: {line}" if date_str else f"- {line}"

        if ev.key.startswith("process:"):
            pid = ev.key[len("process:"):]
            if pid in process_index:
                process_index[pid]["ai_summary"] = line
            else:
                # Process with no matching card → other_updates
                other_lines.append(dated_line)
        elif ev.source == "mason":
            maint_lines.append(dated_line)
        else:
            other_lines.append(dated_line)

    # Assemble watching from still_open
    watching_lines = []
    for i, ev in enumerate(watching_events, 1):
        ref = f"w{i}"
        line = wo_ref_to_line.get(ref, "")
        if line:
            watching_lines.append(f"- {line}")

    # Build categories for renderer
    categories = []
    for cat_key, procs in by_category.items():
        label = CATEGORY_LABELS.get(cat_key, cat_key.replace("_", " ").title())
        categories.append({
            "key": cat_key,
            "label": label,
            "processes": procs,
            "count": len(procs),
        })

    fin = section.get("financials", {})
    stmt_period = fin.get("statement_period", "")
    maint = section.get("maintenance", {})

    template_maint = {
        "has_data": maint.get("_has_data", False),
        "open_count": maint.get("open_count", 0),
        "closed_count": maint.get("closed_count", 0),
        "canceled_count": maint.get("canceled_count", 0),
    }

    template_section = {
        "portfolio_name": section["portfolio_name"],
        "display_name": section.get("display_name", section["portfolio_name"]),
        "has_financials": bool(fin),
        "statement_period": stmt_period,
        "total_income": fin.get("total_income"),
        "total_expenses": fin.get("total_expenses"),
        "total_distribution": fin.get("total_distribution"),
        "ending_balance": fin.get("ending_balance"),
        "maintenance": template_maint,
        "maintenance_summary": "\n".join(maint_lines),
        "other_updates": "\n".join(other_lines),
        "watching": "\n".join(watching_lines),
        "categories": categories,
        "unit_count": section.get("unit_count", 1),
        "units": section.get("units", []),
        "quiet_rollup": section.get("quiet_rollup", {}),
    }

    return {
        "ai_intro": ai_result.get("intro", ""),
        "portfolio_sections": [template_section],
    }


def _build_single_portfolio_generated_note(ai_result, section):
    """
    Build plain-text generated_note for a single portfolio.

    Assembles from the labelled AI response: intro + timeline lines
    (with dates from feed events) + still_open lines.
    """
    feed_events = section.get("feed_events", [])
    watching_events = section.get("watching_events", [])

    parts = []
    intro = ai_result.get("intro", "")
    if intro:
        parts.append(intro)

    # Timeline: join lines in feed order with dates from events
    timeline = ai_result.get("timeline", [])
    ref_to_line = {}
    for entry in timeline:
        if isinstance(entry, dict):
            ref_to_line[entry.get("ref", "")] = entry.get("line", "")

    timeline_lines = []
    for i, ev in enumerate(feed_events, 1):
        ref = f"e{i}"
        line = ref_to_line.get(ref, "")
        if line:
            date_str = _format_event_date(ev.date)
            if date_str:
                line = _strip_own_date_phrase(line, ev.date)
                timeline_lines.append(f"- {date_str}: {line}")
            else:
                timeline_lines.append(f"- {line}")
    if timeline_lines:
        parts.append("\n".join(timeline_lines))

    # Statement note (system-appended, not from AI)
    if section.get("has_unattributed_costs"):
        parts.append(STATEMENT_NOTE_LINE)

    # Still open → "What We're Watching"
    still_open = ai_result.get("still_open", [])
    wo_ref_to_line = {}
    for entry in still_open:
        if isinstance(entry, dict):
            wo_ref_to_line[entry.get("ref", "")] = entry.get("line", "")

    wo_lines = []
    for i, ev in enumerate(watching_events, 1):
        ref = f"w{i}"
        line = wo_ref_to_line.get(ref, "")
        if not line:
            continue
        # Deterministic override for listing_status lines
        if ev.kind == "listing_status":
            det_line = _build_listing_line(ev)
            if det_line is not None:
                line = det_line
        wo_lines.append(f"- {line}")
    if wo_lines:
        parts.append("What We're Watching:\n" + "\n".join(wo_lines))

    return "\n\n".join(parts)


# Categories whose orphaned processes block the quiet template.
# Orphaned = reportable in the window but matched to NO unit in the account.
ORPHAN_BLOCKING_CATEGORIES = frozenset({
    "late_rent", "move_out", "moved_out_still_paying",
    "issues", "offboarding",
})


def _compute_orphaned_blocking_count(
    all_processes, period_start, period_end, tasks_index,
):
    """
    Count orphaned LeadSimple processes in blocking categories, account-wide.

    Orphaned = reportable in the window, but matched to no unit anywhere in
    the system (including processes with no linked property at all).

    Computed once per generation run; the count is shared across all
    portfolios so that a truly orphaned blocking process prevents quiet
    templates globally.
    """
    from integrations.leadsimple.services import (
        classify_processes, filter_for_monthly,
        filter_excluded_stages, apply_milestone_gates,
        match_to_units, build_unit_lookup,
    )
    from core.models import Unit

    classified = classify_processes(all_processes)
    monthly = filter_for_monthly(
        classified, period_start, period_end, tasks_index=tasks_index,
    )
    monthly = filter_excluded_stages(monthly)
    monthly = apply_milestone_gates(monthly)

    # No-property processes are skipped by match_to_units — count them here
    no_property = [p for p in monthly if not (p.get("properties") or [])]

    account_lookup = build_unit_lookup(
        Unit.objects.filter(is_active=True).select_related("property"),
    )
    account_matched = match_to_units(monthly, account_lookup)
    unmatched = [proc for proc, unit in account_matched if unit is None]

    orphans = unmatched + no_property

    blocking = [
        p for p in orphans
        if p.get("category", "") in ORPHAN_BLOCKING_CATEGORIES
    ]
    for p in blocking:
        addr = ((p.get("properties") or [{}])[0]).get("address", "")
        logger.warning(
            "comms_orphaned_blocking_process",
            extra={
                "process_id": p.get("id", ""),
                "process_name": p.get("name", ""),
                "category": p.get("category", ""),
                "stage": (p.get("stage") or {}).get("name", ""),
                "address": addr,
            },
        )

    if orphans:
        logger.info(
            "comms_orphaned_processes",
            extra={
                "total_orphaned": len(orphans),
                "blocking": len(blocking),
            },
        )

    return len(blocking)


def generate_portfolio_notes(
    portfolio_queryset, period_start, period_end, dry_run=False, progress_cb=None,
):
    """
    Generate portfolio-grain monthly notes (Layer 1: PortfolioMonthlyNote).

    One Anthropic call per portfolio. Owner-agnostic — no owner name, no
    cross-portfolio references. The note is reused across every owner who
    shares the portfolio.

    Wipe-and-regenerate at portfolio grain: deletes DRAFT-status rows for the
    period, preserves APPROVED rows.

    Args:
        progress_cb: optional callable(index, total, portfolio_name) called
                     before processing each portfolio. Used by the management
                     command for visible progress.

    Returns dict: {generated, skipped, errors, error_details}.
    """
    global _portfolio_gen_started_at

    from comms.feed import is_portfolio_quiet

    product_name = "monthly_owner_notes"

    # Enforce: never generate for inactive portfolios
    portfolio_queryset = portfolio_queryset.filter(is_active=True)
    period_type = "monthly"
    voice_guide = _get_or_create_voice_guide(product_name)

    # Log any existing approved rows that will be preserved
    existing_approved = PortfolioMonthlyNote.objects.filter(
        portfolio__in=portfolio_queryset,
        period_type=period_type,
        period_start=period_start,
        status="approved",
    )
    if existing_approved.exists():
        logger.warning(
            "comms_portfolio_gen_approved_exist",
            extra={
                "count": existing_approved.count(),
                "period_start": str(period_start),
            },
        )

    if not dry_run:
        deleted_count = PortfolioMonthlyNote.objects.filter(
            portfolio__in=portfolio_queryset,
            period_type=period_type,
            period_start=period_start,
            status="draft",
        ).delete()[0]
        if deleted_count:
            logger.info(
                "comms_portfolio_notes_cleared",
                extra={"deleted": deleted_count, "period_start": str(period_start)},
            )

    generated = 0
    skipped = 0
    no_statement = 0
    errors = []

    # Fetch-once: pull all processes and tasks once, pass to each portfolio.
    # A missing or unreadable LeadSimple key is a HARD FAILURE — we refuse to
    # generate notes with zero pipeline data and report errors=0.
    from integrations.leadsimple.client import DEGRADED as _DEGRADED
    from integrations.leadsimple.client import fetch_processes, fetch_tasks
    from integrations.leadsimple.services import build_tasks_index

    all_processes = fetch_processes()
    if all_processes is _DEGRADED:
        raise RuntimeError(
            "LeadSimple API is unavailable or LEADSIMPLE_API_KEY is not "
            "configured. Refusing to generate portfolio notes without "
            "pipeline data."
        )

    all_tasks = fetch_tasks(period_start=period_start)
    if all_tasks is _DEGRADED:
        raise RuntimeError(
            "LeadSimple tasks fetch failed after retries. Refusing to "
            "generate portfolio notes without task data."
        )
    all_tasks_index = build_tasks_index(all_tasks)

    # Orphaned-process count (once, account-wide)
    orphaned_blocking_count = _compute_orphaned_blocking_count(
        all_processes, period_start, period_end, all_tasks_index,
    )

    # Fetch-once: Mason work order sweep (soft-fail — degrades to
    # count-only maintenance when unavailable).
    mason_sweep = None
    mason_unavailable = False
    if getattr(settings, "MASON_WORK_ORDERS", False):
        try:
            from integrations.mason.services import fetch_mason_work_order_sweep
            mason_sweep = fetch_mason_work_order_sweep(
                period_start, period_end,
            )
            logger.info(
                "comms_mason_sweep_fetched",
                extra={"work_order_count": len(mason_sweep.get("work_orders", []))},
            )
        except Exception as exc:
            mason_unavailable = True
            logger.warning(
                "comms_mason_sweep_failed",
                extra={"error": str(exc)},
            )
    else:
        mason_unavailable = True

    # Materialize to a list so we know the total for progress reporting
    portfolios = list(portfolio_queryset)
    total = len(portfolios)

    for idx, portfolio in enumerate(portfolios, 1):
        if progress_cb:
            progress_cb(idx, total, portfolio.name)
        try:
            # Skip if an approved row already exists
            existing = PortfolioMonthlyNote.objects.filter(
                portfolio=portfolio,
                period_type=period_type,
                period_start=period_start,
                status="approved",
            ).first()
            if existing:
                logger.info(
                    "comms_portfolio_note_locked",
                    extra={
                        "portfolio": portfolio.name,
                        "note_id": existing.pk,
                        "status": existing.status,
                    },
                )
                skipped += 1
                continue

            # Build portfolio section data (with fetch-once data)
            section = build_portfolio_section(
                portfolio, period_start, period_end,
                prefetched_processes=all_processes,
                prefetched_tasks_index=all_tasks_index,
                mason_sweep=mason_sweep,
            )

            # Check if this portfolio has any data worth reporting
            has_data = bool(
                section.get("financials")
                or section.get("feed_events")
                or section.get("watching_events")
                or (not section.get("mason_available") and section.get("maintenance", {}).get("_has_data"))
            )
            if not has_data:
                logger.info(
                    "comms_portfolio_note_no_activity",
                    extra={"portfolio": portfolio.name},
                )
                skipped += 1
                continue

            if not section.get("financials"):
                no_statement += 1

            # Quiet template: skip Anthropic when nothing operational to report
            # Guard: feed_events is always present from build_portfolio_section
            # but may be absent in test mocks that predate this feature.
            if "feed_events" in section and is_portfolio_quiet(
                section["feed_events"],
                section["watching_events"],
                section["quiet_rollup"],
                section["pipeline"],
                section["mason_maintenance"],
                section.get("mason_available", True),
                orphaned_blocking_count=orphaned_blocking_count,
            ):
                display_name = section.get("display_name", portfolio.name)
                month_name = period_start.strftime("%B")
                # Branch on property count (distinct addresses), same basis
                # as get_portfolio_display_name: single address → street
                # address, else "across your properties".
                is_single_property = display_name != portfolio.name
                if is_single_property:
                    sentence = (
                        f"{month_name} was quiet at {display_name} with no "
                        "leasing changes, maintenance activity, or "
                        "operational issues to report."
                    )
                else:
                    sentence = (
                        f"{month_name} was quiet across your properties with "
                        "no leasing changes, maintenance activity, or "
                        "operational issues to report."
                    )

                q_validation_flags = {"quiet_template": True}
                if mason_unavailable:
                    q_validation_flags["mason_unavailable"] = True
                q_join_failures = (
                    section.get("mason_maintenance", {}).get("join_failures", [])
                )
                if q_join_failures:
                    q_validation_flags["mason_join_failures"] = q_join_failures

                q_notes_html = _render_notes_html_from_text(sentence)

                period_label = _format_period_label(
                    period_type, period_start, period_end,
                )
                q_fin_context = {
                    "ai_intro": "",
                    "portfolio_sections": [{
                        "portfolio_name": section.get(
                            "portfolio_name", portfolio.name,
                        ),
                        "display_name": display_name,
                        "unit_count": section.get("unit_count", 1),
                        "units": section.get("units", []),
                        "maintenance": section.get("mason_maintenance", {}),
                        "categories": [],
                        "quiet_rollup": {},
                    }],
                }
                q_financials_html = _render_financials_html(q_fin_context)

                logger.info(
                    "comms_note_quiet_template",
                    extra={
                        "portfolio_id": portfolio.pk,
                        "portfolio": portfolio.name,
                        "period_start": str(period_start),
                    },
                )

                if not dry_run:
                    PortfolioMonthlyNote.objects.update_or_create(
                        portfolio=portfolio,
                        period_type=period_type,
                        period_start=period_start,
                        defaults={
                            "period_end": period_end,
                            "financials_html": q_financials_html,
                            "notes_html": q_notes_html,
                            "generated_note": sentence,
                            "approved_generated_note": "",
                            "structured_note": {
                                "intro": sentence,
                                "timeline": [],
                                "still_open": [],
                            },
                            "status": "draft",
                            "validation_flags": q_validation_flags,
                        },
                    )
                generated += 1
                continue

            # Owner-agnostic AI call (one per portfolio)
            as_of_date = _date.today()
            user_prompt = _build_single_portfolio_prompt(section, period_start, as_of_date)
            ai_result, rejection_reason = _call_anthropic(
                voice_guide.instructions, user_prompt,
            )

            # Validation flags
            validation_flags = {}

            # --- Labelled-response gate (hard reject with retry) ---
            if ai_result and not rejection_reason:
                _strip_statement_habit_entries(
                    ai_result, len(section.get("feed_events", [])),
                )
                label_ok, label_reason = _validate_labelled_response(
                    ai_result,
                    section.get("feed_events", []),
                    section.get("watching_events", []),
                )
                if not label_ok:
                    _feed_evts = section.get("feed_events", [])
                    _watch_evts = section.get("watching_events", [])
                    _exp_feed = sorted(f"e{i}" for i in range(1, len(_feed_evts) + 1))
                    _exp_watch = sorted(f"w{i}" for i in range(1, len(_watch_evts) + 1))
                    _got_tl = sorted(
                        _normalize_ref(e.get("ref", ""))
                        for e in (ai_result.get("timeline") or [])
                        if isinstance(e, dict)
                    )
                    _got_so = sorted(
                        _normalize_ref(e.get("ref", ""))
                        for e in (ai_result.get("still_open") or [])
                        if isinstance(e, dict)
                    )
                    logger.warning(
                        "comms_label_mismatch_retrying | portfolio=%s reason=%s "
                        "expected_feed=%s expected_watch=%s "
                        "got_timeline_refs=%s got_still_open_refs=%s",
                        portfolio.name, label_reason,
                        _exp_feed, _exp_watch, _got_tl, _got_so,
                        extra={
                            "portfolio": portfolio.name,
                            "reason": label_reason,
                            "expected_feed": _exp_feed,
                            "expected_watch": _exp_watch,
                            "got_timeline_refs": _got_tl,
                            "got_still_open_refs": _got_so,
                        },
                    )
                    # Retry once
                    ai_result, rejection_reason = _call_anthropic(
                        voice_guide.instructions, user_prompt,
                    )
                    if ai_result and not rejection_reason:
                        _strip_statement_habit_entries(
                            ai_result, len(section.get("feed_events", [])),
                        )
                        label_ok, label_reason = _validate_labelled_response(
                            ai_result,
                            section.get("feed_events", []),
                            section.get("watching_events", []),
                        )
                        if not label_ok:
                            rejection_reason = label_reason

            # --- Output gate: rejected responses get an empty note row ---
            if rejection_reason:
                validation_flags["rejected"] = rejection_reason
                _rej_feed_evts = section.get("feed_events", [])
                _rej_watch_evts = section.get("watching_events", [])
                _rej_exp_feed = sorted(f"e{i}" for i in range(1, len(_rej_feed_evts) + 1))
                _rej_exp_watch = sorted(f"w{i}" for i in range(1, len(_rej_watch_evts) + 1))
                _rej_got_tl = sorted(
                    _normalize_ref(e.get("ref", ""))
                    for e in ((ai_result or {}).get("timeline") or [])
                    if isinstance(e, dict)
                )
                _rej_got_so = sorted(
                    _normalize_ref(e.get("ref", ""))
                    for e in ((ai_result or {}).get("still_open") or [])
                    if isinstance(e, dict)
                )
                logger.warning(
                    "comms_note_rejected | portfolio=%s reason=%s "
                    "expected_feed=%s expected_watch=%s "
                    "got_timeline_refs=%s got_still_open_refs=%s",
                    portfolio.name, rejection_reason,
                    _rej_exp_feed, _rej_exp_watch, _rej_got_tl, _rej_got_so,
                    extra={
                        "portfolio_id": portfolio.pk,
                        "portfolio": portfolio.name,
                        "period_start": str(period_start),
                        "reason": rejection_reason,
                        "expected_feed": _rej_exp_feed,
                        "expected_watch": _rej_exp_watch,
                        "got_timeline_refs": _rej_got_tl,
                        "got_still_open_refs": _rej_got_so,
                    },
                )

                # Build financials_html even on rejection (statement data is valid)
                period_label = _format_period_label(period_type, period_start, period_end)
                fin_context = {
                    "ai_intro": "",
                    "portfolio_sections": [{
                        "portfolio_name": section.get("portfolio_name", portfolio.name),
                        "display_name": section.get("display_name", portfolio.name),
                        "unit_count": section.get("unit_count", 1),
                        "units": section.get("units", []),
                        "maintenance": section.get("mason_maintenance", {}),
                        "categories": [],
                        "quiet_rollup": {},
                    }],
                }
                financials_html = _render_financials_html(fin_context)

                # Mason/join flags still worth recording on rejected notes
                if mason_unavailable:
                    validation_flags["mason_unavailable"] = True
                join_failures = (
                    section.get("mason_maintenance", {}).get("join_failures", [])
                )
                if join_failures:
                    validation_flags["mason_join_failures"] = join_failures

                if not dry_run:
                    PortfolioMonthlyNote.objects.update_or_create(
                        portfolio=portfolio,
                        period_type=period_type,
                        period_start=period_start,
                        defaults={
                            "period_end": period_end,
                            "financials_html": financials_html,
                            "notes_html": "",
                            "generated_note": "",
                            "approved_generated_note": "",
                            "structured_note": {},
                            "status": "draft",
                            "validation_flags": validation_flags,
                        },
                    )
                generated += 1
                continue

            # Dollar validation
            cost_facts = section.get("mason_maintenance", {}).get("cost_facts", {})
            leasing_amounts = _extract_leasing_dollar_amounts(section.get("feed_events", []), section.get("watching_events", []))
            dollar_mismatches = _validate_dollar_amounts(ai_result, cost_facts, leasing_amounts)
            if dollar_mismatches:
                validation_flags["dollar_mismatches"] = dollar_mismatches
                logger.warning(
                    "comms_dollar_validation_mismatch",
                    extra={
                        "portfolio": portfolio.name,
                        "mismatches": dollar_mismatches,
                    },
                )

            # Word-count validation
            over_length = _validate_word_count(
                ai_result,
                section.get("feed_events", []),
                section.get("watching_events", []),
            )
            if over_length:
                validation_flags["over_length"] = over_length

            # Internal-language check
            internal_hits = _check_internal_language(ai_result)
            if internal_hits:
                validation_flags["internal_language"] = internal_hits

            # Mason unavailable
            if mason_unavailable:
                validation_flags["mason_unavailable"] = True

            # Join failures matched to this portfolio
            join_failures = (
                section.get("mason_maintenance", {}).get("join_failures", [])
            )
            if join_failures:
                validation_flags["mason_join_failures"] = join_failures

            # Unresolved unit events from quiet roll-up
            qr = section.get("quiet_rollup", {})
            if qr.get("unresolved_events"):
                validation_flags["unresolved_unit_events"] = qr["unresolved_events"]

            # Render HTML fragments for this single portfolio
            period_label = _format_period_label(period_type, period_start, period_end)
            context = _build_single_portfolio_context(section, ai_result, period_label)
            financials_html = _render_financials_html(context)
            notes_html = _render_notes_html(context)

            # Build plain-text note
            generated_note = _build_single_portfolio_generated_note(ai_result, section)

            if dry_run:
                logger.info(
                    "comms_portfolio_note_dry_run",
                    extra={
                        "portfolio": portfolio.name,
                        "note_length": len(generated_note),
                        "dollar_mismatches": dollar_mismatches,
                    },
                )
                generated += 1
                continue

            enriched = enrich_structured_note(
                ai_result,
                section.get("feed_events", []),
                section.get("watching_events", []),
            )
            enriched["statement_note"] = (
                STATEMENT_NOTE_LINE
                if section.get("has_unattributed_costs")
                else None
            )

            # Redundant own-date flag (soft)
            redundant_refs = _flag_redundant_dates(enriched)
            if redundant_refs:
                validation_flags["redundant_date"] = redundant_refs

            PortfolioMonthlyNote.objects.update_or_create(
                portfolio=portfolio,
                period_type=period_type,
                period_start=period_start,
                defaults={
                    "period_end": period_end,
                    "financials_html": financials_html,
                    "notes_html": notes_html,
                    "generated_note": generated_note,
                    "approved_generated_note": "",
                    "structured_note": enriched,
                    "status": "draft",
                    "validation_flags": validation_flags,
                },
            )
            generated += 1

            logger.info(
                "comms_portfolio_note_generated",
                extra={"portfolio": portfolio.name},
            )

        except Exception as exc:
            msg = f"Error generating portfolio note for {portfolio.name}: {exc}"
            logger.exception(msg)
            errors.append(msg)

    _portfolio_gen_started_at = None

    return {
        "generated": generated,
        "skipped": skipped,
        "no_statement": no_statement,
        "errors": len(errors),
        "error_details": errors[:20],
    }


# ---------------------------------------------------------------------------
# Portfolio-grain maintenance notes (Layer 1)
# ---------------------------------------------------------------------------


def _build_maintenance_prompt_portfolio(data, portfolio_name, period_start, period_end):
    """
    Build the AI prompt for a portfolio-grain maintenance note.

    Owner-agnostic — no owner name, no cross-portfolio references.
    AI returns: {"intro": "...", "meld_summaries": {"<property_meld_id>": "..."}}
    """
    open_payload = _build_meld_payload(data["open_melds"], "Open work orders")
    closed_payload = _build_meld_payload(
        data["closed_melds"], "Completed this week"
    )
    canceled_payload = _build_meld_payload(
        data["canceled_melds"], "Canceled this week"
    )

    return (
        f"Write a maintenance update for the portfolio \"{portfolio_name}\".\n"
        f"Period: {period_start} to {period_end}.\n\n"
        f"{open_payload}\n\n"
        f"{closed_payload}\n\n"
        f"{canceled_payload}\n\n"
        "Write:\n"
        "1. A brief intro (1-2 sentences summarizing counts)\n"
        "2. For each work order identified by its [ID], a concise 1-2 sentence "
        "summary. Do NOT include the ID in the summary text.\n\n"
        'Return valid JSON only: {"intro": "...", "meld_summaries": {"<id>": "..."}}'
    )


def _build_maintenance_generated_note(ai_result):
    """Build plain-text generated_note from AI result (bullet summaries)."""
    parts = []
    summaries = ai_result.get("wo_summaries", {})
    if summaries:
        parts.append(
            "\n".join(
                f"- [#{wo_num}] {s}" if wo_num.strip() else f"- {s}"
                for wo_num, s in summaries.items()
                if s
            )
        )

    return "\n\n".join(parts)


def generate_portfolio_maintenance_notes(
    portfolio_queryset, period_start, period_end,
    period_type="weekly", dry_run=False, send_date=None,
):
    """
    Generate portfolio-grain maintenance notes (Layer 1: PortfolioMaintenanceNote).

    One Anthropic call per portfolio. Owner-agnostic.

    send_date: the date the email will be sent (for seasonal detection and
    date formatting). Defaults to today in ET.

    Data source controlled by settings.MASON_WORK_ORDERS:
      False (default) — local WorkOrder table (synced from Rentvine).
      True            — Mason External API batch sweep.

    The Mason path and this flag are temporary scaffolding.  Delete the flag
    AND the Rentvine work-order path once cutover is confirmed.

    Wipe-and-regenerate at portfolio grain: deletes DRAFT-status rows for the
    period, preserves APPROVED rows and rows with approved_generated_note.

    Returns dict: {generated, skipped, errors, error_details}.
    """
    from maintenance.selectors import get_portfolio_work_order_data

    use_mason = getattr(settings, "MASON_WORK_ORDERS", False)

    # If Mason flag is on, execute the batch sweep ONCE before the loop.
    # The sweep result is passed into get_portfolio_work_order_data_mason()
    # per portfolio — no module-level caching, no re-sweeping.
    mason_sweep = None
    if use_mason:
        from integrations.mason.services import fetch_mason_work_order_sweep
        from maintenance.mason_selectors import get_portfolio_work_order_data_mason

        mason_sweep = fetch_mason_work_order_sweep(period_start, period_end)
        logger.info(
            "comms_mason_sweep_complete",
            extra={"work_order_count": len(mason_sweep["work_orders"])},
        )

    from maintenance.sanitizers import (
        _build_name_regex,
        build_seasonal_wo_summary,
        build_tenant_name_set,
        contains_owner_phrasing,
        default_send_date as _default_send_date,
        validate_no_banned_words,
        validate_no_tenant_names,
        validate_no_third_person_owner,
    )

    if send_date is None:
        send_date = _default_send_date()

    # Enforce: never generate for inactive portfolios
    portfolio_queryset = portfolio_queryset.filter(is_active=True)
    voice_guide = _get_or_create_voice_guide("maintenance")

    if not dry_run:
        deleted_count = PortfolioMaintenanceNote.objects.filter(
            portfolio__in=portfolio_queryset,
            period_type=period_type,
            period_start=period_start,
            status="draft",
            approved_generated_note="",
            is_edited=False,
        ).delete()[0]
        if deleted_count:
            logger.info(
                "comms_maintenance_notes_cleared",
                extra={"deleted": deleted_count, "period_start": str(period_start)},
            )

    generated = 0
    skipped = 0
    rejected = 0
    errors = []

    portfolios = list(portfolio_queryset)

    for portfolio in portfolios:
        try:
            # Skip if an approved row already exists
            existing = PortfolioMaintenanceNote.objects.filter(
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
                    "comms_maintenance_note_locked",
                    extra={
                        "portfolio": portfolio.name,
                        "note_id": existing.pk,
                        "status": existing.status,
                    },
                )
                skipped += 1
                continue

            # Gather portfolio-grain work-order data
            if use_mason:
                data = get_portfolio_work_order_data_mason(
                    portfolio, period_start, period_end, mason_sweep,
                )
            else:
                data = get_portfolio_work_order_data(
                    portfolio, period_start, period_end
                )

            if not data["_has_data"]:
                logger.info(
                    "comms_maintenance_note_no_activity",
                    extra={"portfolio": portfolio.name},
                )
                skipped += 1
                continue

            # Build tenant name set from all WO text fields in portfolio
            all_descriptions = []
            for bucket in ("open", "scheduled", "completed", "cancelled"):
                for group in data.get(bucket, []):
                    for wo_dict in group.get("work_orders", []):
                        all_descriptions.append(wo_dict.get("description", ""))
                        scope = wo_dict.get("scope_of_work", "")
                        if scope:
                            all_descriptions.append(scope)
                        work_note = wo_dict.get("work_performed_note", "")
                        if work_note:
                            all_descriptions.append(work_note)
            tenant_names = build_tenant_name_set(portfolio, all_descriptions)
            name_re = _build_name_regex(tenant_names)

            # Detect seasonal inspections using _raw_description (no re-query)
            for bucket in ("open", "scheduled", "completed", "cancelled"):
                for group in data.get(bucket, []):
                    for wo_dict in group.get("work_orders", []):
                        raw_desc = wo_dict.get("_raw_description", "")
                        seasonal = build_seasonal_wo_summary(
                            raw_desc,
                            wo_dict.get("scheduled_start_date"),
                            send_date,
                        )
                        if seasonal:
                            wo_dict["architect_plan_line"] = seasonal["architect_plan_line"]
                            wo_dict["title"] = f"{seasonal['season']} Seasonal Inspection"
                            wo_dict["description"] = seasonal["summary_sentence"]

            # Owner-agnostic AI call
            user_prompt = _build_maintenance_prompt_work_orders(
                data, portfolio.name, period_start, period_end,
                name_re=name_re, send_date=send_date,
            )
            ai_result, rejection_reason = _call_anthropic(
                voice_guide.instructions, user_prompt,
                required_keys=("wo_summaries",),
            )
            if rejection_reason:
                logger.warning(
                    "comms_maintenance_note_rejected",
                    extra={
                        "portfolio_id": portfolio.pk,
                        "portfolio": portfolio.name,
                        "period_start": str(period_start),
                        "reason": rejection_reason,
                    },
                )
                if not dry_run:
                    rej_snapshot = {
                        "open": data["open"],
                        "scheduled": data["scheduled"],
                        "completed": data["completed"],
                        "cancelled": data["cancelled"],
                    }
                    if use_mason:
                        rej_snapshot["_mason_path"] = True
                    if send_date and isinstance(send_date, _date):
                        rej_snapshot["_send_date"] = str(send_date)
                    if data.get("turns"):
                        rej_snapshot["turns"] = data["turns"]
                    PortfolioMaintenanceNote.objects.update_or_create(
                        portfolio=portfolio,
                        period_type=period_type,
                        period_start=period_start,
                        defaults={
                            "period_end": period_end,
                            "notes_html": "",
                            "generated_note": "",
                            "approved_generated_note": "",
                            "work_order_snapshot": rej_snapshot,
                            "status": "draft",
                            "is_edited": False,
                            "validation_flags": {"rejected": rejection_reason},
                        },
                    )
                rejected += 1
                continue

            # Attach AI summaries to work-order dicts for template rendering
            summaries = ai_result.get("wo_summaries", {})
            for section in (
                "open",
                "scheduled",
                "completed",
                "cancelled",
            ):
                for group in data.get(section, []):
                    for wo_dict in group["work_orders"]:
                        wo_num = wo_dict["work_order_number"]
                        ai_text = summaries.get(wo_num, "")
                        if not ai_text and wo_dict.get("is_punch_list"):
                            # Fallback for zInspector WOs the model omitted
                            zi_summary = wo_dict.get("zi_human_summary", "")
                            zi_count = wo_dict.get("zi_item_count")
                            if zi_summary:
                                ai_text = zi_summary
                            elif zi_count:
                                ai_text = f"{zi_count} items from inspection"
                            else:
                                ai_text = ""
                            logger.warning(
                                "punch_list_ai_summary_fallback",
                                extra={
                                    "work_order_number": wo_num,
                                    "portfolio": portfolio.name,
                                    "fallback_text": ai_text,
                                },
                            )
                        wo_dict["ai_summary"] = ai_text

            # Attach AI-generated short titles to non-zInspector WOs.
            # Must happen BEFORE snapshot freeze so the snapshot dict
            # carries the final title — both bucket WO dicts and turn
            # trade dicts.
            wo_titles = ai_result.get("wo_titles", {})
            title_path_counts = _resolve_wo_titles(
                data, wo_titles, contains_owner_phrasing,
            )
            logger.info(
                "wo_title_paths",
                extra={
                    "portfolio": portfolio.name,
                    **title_path_counts,
                },
            )

            # Attach turn-level AI summaries
            turn_summaries = ai_result.get("turn_summaries", {})
            for turn in data.get("turns", []):
                key = turn["unit_key"]
                ts = turn_summaries.get(key, "")
                if ts:
                    turn["turn_summary"] = ts
                else:
                    if turn_summaries:
                        # Model returned turn_summaries but missed this key
                        logger.warning(
                            "turn_summary_missing",
                            extra={"unit_key": key, "portfolio": portfolio.name},
                        )

            # Build plain-text note
            generated_note = _build_maintenance_generated_note(ai_result)

            # Freeze structured payload for later card rebuilds.
            # Built BEFORE rendering so that the generation path and the
            # edit/re-render path both go through
            # render_maintenance_notes_html_from_snapshot — one function,
            # one source of truth for mason_path, cancelled_summary, etc.
            work_order_snapshot = {
                "open": data["open"],
                "scheduled": data["scheduled"],
                "completed": data["completed"],
                "cancelled": data["cancelled"],
            }
            if use_mason:
                work_order_snapshot["_mason_path"] = True
            if send_date and isinstance(send_date, _date):
                work_order_snapshot["_send_date"] = str(send_date)
            if data.get("turns"):
                work_order_snapshot["turns"] = data["turns"]

            # Stamp structural intro so the dashboard textarea and
            # the rendered HTML always start from the same sentence.
            open_n = sum(len(g["work_orders"]) for g in data["open"])
            sched_n = sum(len(g["work_orders"]) for g in data["scheduled"])
            comp_n = sum(len(g["work_orders"]) for g in data["completed"])
            canc_n = sum(len(g["work_orders"]) for g in data["cancelled"])
            work_order_snapshot["intro"] = _build_structural_intro(
                open_n, sched_n, comp_n, canc_n,
            )

            notes_html = render_maintenance_notes_html_from_snapshot(
                work_order_snapshot, send_date=send_date,
            )

            # Hard-fail validators on rendered HTML
            validate_no_banned_words(notes_html)
            validate_no_tenant_names(notes_html, name_re)
            validate_no_third_person_owner(notes_html)

            if dry_run:
                logger.info(
                    "comms_maintenance_note_dry_run",
                    extra={
                        "portfolio": portfolio.name,
                        "note_length": len(generated_note),
                    },
                )
                generated += 1
                continue

            PortfolioMaintenanceNote.objects.update_or_create(
                portfolio=portfolio,
                period_type=period_type,
                period_start=period_start,
                defaults={
                    "period_end": period_end,
                    "notes_html": notes_html,
                    "generated_note": generated_note,
                    "approved_generated_note": "",
                    "work_order_snapshot": work_order_snapshot,
                    "status": "draft",
                    "is_edited": False,
                    "validation_flags": {},
                },
            )
            generated += 1

            logger.info(
                "comms_maintenance_note_generated",
                extra={"portfolio": portfolio.name},
            )

        except Exception as exc:
            msg = f"Error generating maintenance note for {portfolio.name}: {exc}"
            logger.exception(msg)
            errors.append(msg)

    return {
        "generated": generated,
        "skipped": skipped,
        "rejected": rejected,
        "errors": len(errors),
        "error_details": errors[:20],
    }


def _build_cancelled_summary(cancelled_groups):
    """Build a one-line summary of cancelled WOs: "Address (N), Address (N)".

    Used by the Mason path to collapse the Cancelled section to a single line
    instead of rendering per-WO cards.
    """
    parts = []
    for group in cancelled_groups:
        count = len(group.get("work_orders", []))
        addr = group.get("property_address", "Unknown")
        parts.append(f"{addr} ({count})" if count > 1 else addr)
    return ", ".join(parts)


def _build_structural_intro(open_n, sched_n, comp_n, canc_n):
    """Build a deterministic intro sentence from bucket counts.

    Replaces the AI-generated intro so the sentence is always consistent
    with the snapshot data — no frozen text that can go stale.

    Cancelled work orders are intentionally omitted from the intro;
    they still appear in the email body sections.
    """
    _WORD_MAP = {
        0: "zero", 1: "one", 2: "two", 3: "three", 4: "four",
        5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine",
        10: "ten",
    }

    def _n(count):
        """Return count as a word (≤10) or digit string (>10)."""
        return _WORD_MAP.get(count, str(count))

    def _job(count):
        return "job" if count == 1 else "jobs"

    # --- build ordered parts: completed → scheduled → open ---
    # The first part includes "job"/"jobs"; subsequent parts use bare count.
    parts = []
    if comp_n:
        parts.append(
            f"{_n(comp_n)} {_job(comp_n)} "
            f"{'was' if comp_n == 1 else 'were'} completed"
        )
    if sched_n:
        if parts:
            if sched_n == 1:
                parts.append(f"{_n(sched_n)} is scheduled")
            else:
                parts.append(f"{_n(sched_n)} are scheduled")
        else:
            parts.append(f"{_n(sched_n)} {_job(sched_n)} is scheduled"
                         if sched_n == 1
                         else f"{_n(sched_n)} {_job(sched_n)} are scheduled")
    if open_n:
        if parts:
            if open_n == 1:
                parts.append(f"{_n(open_n)} is still open")
            else:
                parts.append(f"{_n(open_n)} are still open")
        else:
            if open_n == 1:
                parts.append(f"{_n(open_n)} {_job(open_n)} is still open")
            else:
                parts.append(f"{_n(open_n)} {_job(open_n)} are still open")

    if not parts:
        return "No maintenance activity at your properties last week."

    opener = "Here's what happened at your properties last week."

    if len(parts) == 1:
        detail = f"{parts[0].capitalize()}."
    elif len(parts) == 2:
        detail = f"{parts[0].capitalize()}, and {parts[1]}."
    else:
        detail = f"{parts[0].capitalize()}, {parts[1]}, and {parts[2]}."

    return f"{opener} {detail}"


def render_maintenance_notes_html_from_snapshot(snapshot, *, send_date=None):
    """Render the maintenance card fragment HTML from a frozen work_order_snapshot.

    Pure function — takes the JSON-deserialized snapshot dict, returns an HTML
    string identical to what generate_portfolio_maintenance_notes produces via
    its inline render_to_string call.

    send_date: used to flag past-dated scheduled work orders for template wording.

    Coercion: scheduled_start_date and date_closed are stored as ISO strings
    after JSON round-tripping; they are parsed back and pre-formatted into
    ``scheduled_date_display`` and ``date_closed_display`` strings for the
    template.  cost and estimated_amount pass through ``floatformat`` which
    handles strings natively — left as-is.

    mason_path and cancelled_summary are derived from the snapshot's
    ``_mason_path`` key — the single source of truth.  An older snapshot
    without the key renders the Rentvine way.

    The input snapshot is NOT mutated (operates on a deep copy).
    """
    from maintenance.sanitizers import format_owner_date

    data = copy.deepcopy(snapshot)

    # Pin send_date from snapshot when not explicitly passed — prevents
    # scheduled_date_past from drifting between review and send.
    if send_date is None:
        _pinned = data.get("_send_date")
        if _pinned and isinstance(_pinned, str):
            try:
                send_date = _date.fromisoformat(_pinned)
            except (ValueError, TypeError):
                pass  # fall back to _date.today() at scheduled_date_past

    # Refresh costs from DB — bills may arrive (or be voided) after snapshot freeze
    all_pks = [
        wo["id"]
        for bucket in ("open", "scheduled", "completed", "cancelled")
        for group in data.get(bucket, [])
        for wo in group.get("work_orders", [])
        if wo.get("id")
    ]
    if all_pks:
        from maintenance.selectors import get_work_order_costs_by_pk

        fresh_costs, resolved_pks = get_work_order_costs_by_pk(all_pks)

        # Bucket WOs: overwrite cost for resolved PKs (None = no bill/voided)
        wo_num_to_cost = {}
        for bucket in ("open", "scheduled", "completed", "cancelled"):
            for group in data.get(bucket, []):
                for wo in group.get("work_orders", []):
                    pk = wo.get("id")
                    if pk and pk in resolved_pks:
                        wo["cost"] = fresh_costs.get(pk)
                        wo_num_to_cost[str(wo.get("work_order_number", ""))] = wo["cost"]

        # Turn-group trades: same treatment, keyed by work_order_number
        for turn in data.get("turns", []):
            for trade in turn.get("trades", []):
                wo_num = str(trade.get("work_order_number", ""))
                if wo_num and wo_num in wo_num_to_cost:
                    trade["cost"] = wo_num_to_cost[wo_num]

    # Coerce ISO-string dates back to date objects and pre-format for display
    for bucket in ("open", "scheduled", "completed", "cancelled"):
        for group in data.get(bucket, []):
            for wo in group.get("work_orders", []):
                for field in ("scheduled_start_date", "date_closed"):
                    val = wo.get(field)
                    if val and isinstance(val, str):
                        wo[field] = _date.fromisoformat(val)

                # Pre-format dates into display strings
                sched = wo.get("scheduled_start_date")
                closed = wo.get("date_closed")

                wo["scheduled_date_display"] = format_owner_date(sched) if sched else ""
                _ref = send_date or _date.today()
                wo["scheduled_date_past"] = bool(
                    sched and hasattr(sched, "year")
                    and sched < _ref and not closed
                )

                wo["date_closed_display"] = format_owner_date(closed) if closed else ""

    mason_path = bool(data.get("_mason_path"))
    cancelled_groups = data.get("cancelled", [])

    # ── Turn groups ────────────────────────────────────────────────
    turns = data.get("turns", [])

    # Coerce completed_dates back from ISO strings
    for turn in turns:
        turn["completed_dates"] = [
            _date.fromisoformat(d) if isinstance(d, str) else d
            for d in turn.get("completed_dates", [])
        ]

    # Collect WO numbers belonging to any turn for skip logic
    turn_wo_numbers = set()
    for turn in turns:
        for nums in turn.get("work_order_numbers", {}).values():
            turn_wo_numbers.update(str(n) for n in nums)

    # Stamp each WO dict so the template can skip turn cards
    for bucket in ("open", "scheduled", "completed", "cancelled"):
        for group in data.get(bucket, []):
            for wo in group.get("work_orders", []):
                wo["in_turn"] = (
                    str(wo.get("work_order_number", "")) in turn_wo_numbers
                )

    # Derive turn status fields for the template
    for turn in turns:
        wo_nums = turn.get("work_order_numbers", {})
        has_open = bool(wo_nums.get("open") or wo_nums.get("scheduled"))
        turn["has_open_work"] = has_open
        turn["all_completed"] = not has_open and bool(wo_nums.get("completed"))
        turn["done_trades"] = [
            t for t in turn.get("trades", []) if t["bucket"] == "completed"
        ]
        turn["open_trades"] = [
            t for t in turn.get("trades", [])
            if t["bucket"] in ("open", "scheduled")
        ]
        dates = turn.get("completed_dates", [])
        if dates:
            turn["date_range_start"] = min(dates)
            turn["date_range_end"] = max(dates)

    # Visible counts exclude turn WOs (for bucket headings)
    def _visible_count(groups, skip):
        return sum(
            1 for g in groups for wo in g["work_orders"]
            if str(wo.get("work_order_number", "")) not in skip
        )

    # Use stamped intro from snapshot when present (generation path and
    # user edits both write here).  Fall back to re-deriving for older
    # snapshots that pre-date the intro key.
    open_n = sum(len(g["work_orders"]) for g in data.get("open", []))
    sched_n = sum(len(g["work_orders"]) for g in data.get("scheduled", []))
    comp_n = sum(len(g["work_orders"]) for g in data.get("completed", []))
    canc_n = sum(len(g["work_orders"]) for g in cancelled_groups)
    intro_sentence = data.get("intro") or _build_structural_intro(
        open_n, sched_n, comp_n, canc_n,
    )

    context = {
        "ai_intro": intro_sentence,
        "open_items": data.get("open", []),
        "scheduled": data.get("scheduled", []),
        "completed": data.get("completed", []),
        "cancelled": cancelled_groups,
        "open_count": sum(len(g["work_orders"]) for g in data.get("open", [])),
        "scheduled_count": sum(len(g["work_orders"]) for g in data.get("scheduled", [])),
        "completed_count": sum(len(g["work_orders"]) for g in data.get("completed", [])),
        "cancelled_count": sum(len(g["work_orders"]) for g in cancelled_groups),
        "open_visible_count": _visible_count(data.get("open", []), turn_wo_numbers),
        "scheduled_visible_count": _visible_count(data.get("scheduled", []), turn_wo_numbers),
        "completed_visible_count": _visible_count(data.get("completed", []), turn_wo_numbers),
        "cancelled_visible_count": _visible_count(data.get("cancelled", []), turn_wo_numbers),
        "turns": turns,
        "mason_path": mason_path,
        "cancelled_summary": (
            _build_cancelled_summary(cancelled_groups) if mason_path else ""
        ),
    }

    return render_to_string("comms/emails/maintenance_fragment.html", context)


# ---------------------------------------------------------------------------
# Owner-email assembly (Layer 2 — the SINGLE source for preview/test/send)
# ---------------------------------------------------------------------------


def assemble_owner_email(recipient_email, period_start, period_type="monthly"):
    """
    Pure function. Assemble the content of a monthly owner email for one
    recipient from portfolio-grain PortfolioMonthlyNote rows.

    Financials are rendered LIVE from the period-matched PortfolioStatement
    at assembly time — not read from stored financials_html.

    Returns dict:
        {
            "owner_name": str,
            "financials_html": str,
            "notes_html": str,
            "portfolios": [
                {"id": int, "name": str, "status": str}, ...
            ],
            "all_approved": bool,
            "missing_statements": [str],     # portfolio names with no statement
            "duplicate_statements": [str],   # portfolio names with duplicate statements
        }

    For each portfolio, renders approved_generated_note through the
    text→HTML renderer. Portfolios without approved_generated_note are
    logged and treated as not ready (skipped from notes, all_approved=False).

    Orders portfolios ALPHABETICALLY by name.
    """
    import calendar
    from accounting.selectors import get_statement_for_period, format_statement_financials
    from core.models import Owner

    _empty = {
        "owner_name": "Owner",
        "financials_html": "",
        "notes_html": "",
        "portfolios": [],
        "all_approved": False,
        "missing_statements": [],
        "duplicate_statements": [],
    }

    norm_email = _normalize_email(recipient_email)
    if not norm_email:
        return _empty

    # Group active owners sharing this email, union their portfolios
    owners = list(
        Owner.objects.filter(
            is_active=True,
            email__iexact=norm_email,
        ).prefetch_related("portfolios")
    )
    if not owners:
        return _empty

    # Representative owner (lowest PK, deterministic)
    rep_owner = min(owners, key=lambda o: o.pk)
    owner_name = _owner_greeting_name(rep_owner)

    # Union portfolios, dedupe by PK
    portfolio_pks = set()
    for owner in owners:
        for pk in owner.portfolios.values_list("pk", flat=True):
            portfolio_pks.add(pk)

    if not portfolio_pks:
        return {
            **_empty,
            "owner_name": owner_name,
        }

    # Derive period_end from period_start
    _, last_day = calendar.monthrange(period_start.year, period_start.month)
    period_end = _date(period_start.year, period_start.month, last_day)

    # Fetch portfolio notes for this period, ordered alphabetically
    from core.models import Portfolio

    portfolios = Portfolio.objects.filter(
        pk__in=portfolio_pks, is_active=True,
    ).order_by("name")

    financials_parts = []
    notes_parts = []
    portfolio_info = []
    all_approved = True
    missing_statements = []
    duplicate_statements = []

    for portfolio in portfolios:
        note = PortfolioMonthlyNote.objects.filter(
            portfolio=portfolio,
            period_type=period_type,
            period_start=period_start,
        ).first()

        if not note:
            portfolio_info.append({
                "id": portfolio.pk,
                "name": portfolio.name,
                "status": "missing",
            })
            all_approved = False
            continue

        portfolio_info.append({
            "id": portfolio.pk,
            "name": portfolio.name,
            "status": note.status,
        })

        if note.status != "approved":
            all_approved = False

        # Render financials LIVE from the period-matched statement
        try:
            stmt = get_statement_for_period(portfolio, period_start, period_end)
        except ValueError:
            duplicate_statements.append(portfolio.name)
            stmt = None

        if stmt:
            fin = format_statement_financials(stmt)
            display_name = get_portfolio_display_name(portfolio)
            fin_context = {
                "portfolio_sections": [{
                    "portfolio_name": portfolio.name,
                    "display_name": display_name,
                    "has_financials": True,
                    "statement_period": fin["statement_period"],
                    "total_income": fin["total_income"],
                    "total_expenses": fin["total_expenses"],
                    "total_distribution": fin["total_distribution"],
                    "ending_balance": fin["ending_balance"],
                }]
            }
            financials_parts.append(_render_financials_html(fin_context))
        elif portfolio.name not in duplicate_statements:
            missing_statements.append(portfolio.name)

        # Always render from approved text — never fall back to stored notes_html
        if note.approved_generated_note:
            notes_html = _render_owner_notes_html(note.approved_generated_note)
            notes_parts.append(notes_html)
        else:
            logger.warning(
                "comms_owner_note_missing_approved_text",
                extra={"portfolio": portfolio.name},
            )
            # Mark this portfolio so the send endpoint can name it in gating
            portfolio_info[-1]["notes_missing"] = True
            all_approved = False

    return {
        "owner_name": owner_name,
        "financials_html": "\n".join(p for p in financials_parts if p),
        "notes_html": "\n".join(p for p in notes_parts if p),
        "portfolios": portfolio_info,
        "all_approved": all_approved,
        "missing_statements": missing_statements,
        "duplicate_statements": duplicate_statements,
    }


def assemble_owner_maintenance_email(recipient_email, period_start, period_type="weekly"):
    """
    Pure function. Assemble a maintenance owner email for one recipient
    from portfolio-grain PortfolioMaintenanceNote rows.

    Returns dict or None:
        None — zero-activity owner (no notes for this period).
        {
            "owner_name": str,
            "body_html": str,          # Full HTML email (envelope + fragments)
            "portfolios": [
                {"id": int, "name": str, "status": str}, ...
            ],
            "all_approved": bool,
        }

    Uses notes_html AS-IS (card-based fragments — no re-render from text).
    Quiet portfolios (no note this period) are simply omitted.
    """
    from core.models import Owner, Portfolio

    norm_email = _normalize_email(recipient_email)
    if not norm_email:
        return None

    # Group active owners sharing this email, union their portfolios
    owners = list(
        Owner.objects.filter(
            is_active=True,
            email__iexact=norm_email,
        ).prefetch_related("portfolios")
    )
    if not owners:
        return None

    # Representative owner (lowest PK, deterministic)
    rep_owner = min(owners, key=lambda o: o.pk)
    owner_name = _owner_greeting_name(rep_owner)

    # Union portfolios, dedupe by PK
    portfolio_pks = set()
    for owner in owners:
        for pk in owner.portfolios.values_list("pk", flat=True):
            portfolio_pks.add(pk)

    if not portfolio_pks:
        return None

    # Fetch portfolio notes for this period, ordered alphabetically
    portfolios = Portfolio.objects.filter(
        pk__in=portfolio_pks, is_active=True,
    ).order_by("name")

    # Collect (portfolio_name, notes_html) tuples for fragments that rendered
    fragments = []
    portfolio_info = []
    all_approved = True

    for portfolio in portfolios:
        note = PortfolioMaintenanceNote.objects.filter(
            portfolio=portfolio,
            period_type=period_type,
            period_start=period_start,
        ).first()

        if not note:
            # Quiet portfolio — simply omit (no "no activity" line)
            continue

        portfolio_info.append({
            "id": portfolio.pk,
            "name": portfolio.name,
            "status": note.status,
        })

        if note.status != "approved":
            all_approved = False

        # Re-render from snapshot for fresh costs (bills arrive after generation)
        if note.work_order_snapshot:
            fresh_html = render_maintenance_notes_html_from_snapshot(
                note.work_order_snapshot,
            )
            fragments.append((portfolio.name, fresh_html))
        elif note.notes_html:
            fragments.append((portfolio.name, note.notes_html))

    # Zero-activity owner — no notes found at all
    if not fragments:
        return None

    # Build fragments_html — label each portfolio when 2+ rendered
    if len(fragments) > 1:
        from django.utils.html import escape

        labeled_parts = []
        for idx, (name, html) in enumerate(fragments):
            margin_top = "0" if idx == 0 else "32px"
            header = (
                '<table role="presentation" width="100%" cellpadding="0" '
                f'cellspacing="0" style="margin:{margin_top} 0 8px;">'
                "<tr>"
                '<td style="border-bottom:2px solid #1E3D58; padding-bottom:8px;">'
                '<h2 style="margin:0; font-family:Helvetica, Arial, sans-serif; '
                'font-size:20px; font-weight:700; color:#1E3D58;">'
                f"{escape(name)}"
                "</h2>"
                "</td>"
                "</tr>"
                "</table>"
            )
            labeled_parts.append(header + "\n" + html)
        fragments_html = "\n".join(labeled_parts)
    else:
        fragments_html = fragments[0][1]

    # Render envelope with concatenated fragments
    # Read period_end from the notes assembled for this email; fall back to +6.
    _assembled_pks = [p["id"] for p in portfolio_info]
    _note_period_ends = list(
        PortfolioMaintenanceNote.objects.filter(
            portfolio_id__in=_assembled_pks,
            period_type=period_type,
            period_start=period_start,
        )
        .exclude(period_end__isnull=True)
        .values_list("period_end", flat=True)
        .distinct()
    )
    if len(_note_period_ends) > 1:
        logger.warning(
            "comms_period_end_mismatch",
            extra={
                "portfolio_pks": _assembled_pks,
                "distinct_period_ends": sorted(
                    str(d) for d in _note_period_ends
                ),
            },
        )
    period_end = max(_note_period_ends, default=None) or (
        period_start + __import__("datetime").timedelta(days=6)
    )
    period_label = _format_period_label(period_type, period_start, period_end)

    body_html = render_to_string(
        "comms/emails/maintenance_envelope.html",
        {
            "owner_first_name": owner_name,
            "period_label": period_label,
            "fragments_html": fragments_html,
        },
    )

    return {
        "owner_name": owner_name,
        "body_html": body_html,
        "portfolios": portfolio_info,
        "all_approved": all_approved,
    }


def assemble_owner_leasing_email(recipient_email, period_start, period_end, period_type="weekly"):
    """
    Pure function. Assemble a leasing owner email for one recipient
    from portfolio-grain PortfolioLeasingNote rows.

    Returns dict or None:
        None — zero-activity owner (no notes for this period).
        {
            "owner_name": str,
            "body_html": str,          # Full HTML email (envelope + fragments)
            "portfolios": [
                {"id": int, "name": str, "status": str}, ...
            ],
            "all_approved": bool,
            "rep_owner": Owner,
            "unit_count": int,
        }

    Uses notes_html AS-IS (card-based fragments — no re-render from text).
    Quiet portfolios (no note this period) are simply omitted.
    """
    from core.models import Owner, Portfolio
    from leasing.models import PortfolioLeasingNote

    norm_email = _normalize_email(recipient_email)
    if not norm_email:
        return None

    # Group active owners sharing this email, union their portfolios
    owners = list(
        Owner.objects.filter(
            is_active=True,
            email__iexact=norm_email,
        ).prefetch_related("portfolios")
    )
    if not owners:
        return None

    # Representative owner (lowest PK, deterministic)
    rep_owner = min(owners, key=lambda o: o.pk)
    owner_name = _owner_greeting_name(rep_owner)

    # Union portfolios, dedupe by PK
    portfolio_pks = set()
    for owner in owners:
        for pk in owner.portfolios.values_list("pk", flat=True):
            portfolio_pks.add(pk)

    if not portfolio_pks:
        return None

    # Fetch portfolio notes for this period, ordered alphabetically
    portfolios = Portfolio.objects.filter(
        pk__in=portfolio_pks, is_active=True,
    ).order_by("name")

    # Collect (portfolio_name, notes_html) tuples for fragments that rendered
    fragments = []
    portfolio_info = []
    all_approved = True
    unit_count = 0
    has_market_footnote = False

    for portfolio in portfolios:
        note = PortfolioLeasingNote.objects.filter(
            portfolio=portfolio,
            period_type=period_type,
            period_start=period_start,
        ).first()

        if not note:
            # Quiet portfolio — simply omit (no "no activity" line)
            continue

        portfolio_info.append({
            "id": portfolio.pk,
            "name": portfolio.name,
            "status": note.status,
        })

        if note.status != "approved":
            all_approved = False

        # Count units from snapshot
        if note.unit_snapshot and "unit_contexts" in note.unit_snapshot:
            unit_count += len(note.unit_snapshot["unit_contexts"])
            if not has_market_footnote:
                for ctx in note.unit_snapshot["unit_contexts"]:
                    mkt = ctx.get("market") or {}
                    if (mkt.get("off_market_count", 0) > 0
                            or (mkt.get("came_off_market_in_period") or {})
                            .get("count", 0) > 0):
                        has_market_footnote = True
                        break

        # Use notes_html AS-IS (card-based fragments, never re-render from text)
        if note.notes_html:
            fragments.append((portfolio.name, note.notes_html))

    # Zero-activity owner — no notes found at all
    if not fragments:
        return None

    # Build fragments_html — label each portfolio when 2+ rendered
    if len(fragments) > 1:
        from django.utils.html import escape

        labeled_parts = []
        for idx, (name, html) in enumerate(fragments):
            margin_top = "0" if idx == 0 else "32px"
            header = (
                '<table role="presentation" width="100%" cellpadding="0" '
                f'cellspacing="0" style="margin:{margin_top} 0 8px;">'
                "<tr>"
                '<td style="border-bottom:2px solid #1E3D58; padding-bottom:8px;">'
                '<h2 style="margin:0; font-family:Helvetica, Arial, sans-serif; '
                'font-size:20px; font-weight:700; color:#1E3D58;">'
                f"{escape(name)}"
                "</h2>"
                "</td>"
                "</tr>"
                "</table>"
            )
            labeled_parts.append(header + "\n" + html)
        fragments_html = "\n".join(labeled_parts)
    else:
        fragments_html = fragments[0][1]

    # Render envelope with concatenated fragments
    # Read period_end from the notes if available; fall back to passed-in value.
    _assembled_pks = [p["id"] for p in portfolio_info]
    _note_period_ends = list(
        PortfolioLeasingNote.objects.filter(
            portfolio_id__in=_assembled_pks,
            period_type=period_type,
            period_start=period_start,
        )
        .exclude(period_end__isnull=True)
        .values_list("period_end", flat=True)
        .distinct()
    )
    if len(_note_period_ends) > 1:
        logger.warning(
            "comms_leasing_period_end_mismatch",
            extra={
                "portfolio_pks": _assembled_pks,
                "distinct_period_ends": sorted(
                    str(d) for d in _note_period_ends
                ),
            },
        )
    resolved_period_end = max(_note_period_ends, default=None) or period_end
    period_label = _format_period_label(period_type, period_start, resolved_period_end)

    # Portfolio-wide top lead sources for this period (marketing channels only)
    from django.db.models import Count

    from leasing.models import Prospect

    MARKETING_SOURCES = {
        "Zillow", "Realtor.com", "Rent.com", "Apartments.com",
        "FB Marketplace", "Zumper", "Nesthub", "PadMapper",
        "Company Website", "Trulia", "HotPads", "Redfin",
    }
    top_lead_sources = list(
        Prospect.objects.filter(
            source__in=MARKETING_SOURCES,
            source_created_at__date__gte=period_start,
            source_created_at__date__lte=resolved_period_end,
        )
        .values("source")
        .annotate(count=Count("id"))
        .order_by("-count")[:2]
    )

    body_html = render_to_string(
        "comms/emails/leasing_envelope.html",
        {
            "owner_first_name": owner_name,
            "period_label": period_label,
            "fragments_html": fragments_html,
            "top_lead_sources": top_lead_sources,
            "has_market_footnote": has_market_footnote,
        },
    )

    return {
        "owner_name": owner_name,
        "body_html": body_html,
        "portfolios": portfolio_info,
        "all_approved": all_approved,
        "rep_owner": rep_owner,
        "unit_count": unit_count,
    }


def get_recipients_for_period(period_start, period_type="monthly"):
    """
    List all distinct recipient emails for a given period, with readiness info.

    Returns list of dicts:
        [{
            "recipient_email": str,
            "owner_name": str,
            "owner_names": [str, ...],
            "portfolio_count": int,
            "portfolios": [{"id": int, "name": str, "status": str}, ...],
            "all_approved": bool,
            "is_sent": bool,
        }, ...]
    """
    from core.models import Owner

    # Get all active owners with non-blank email
    owners = Owner.objects.filter(
        is_active=True,
    ).exclude(
        email=""
    ).exclude(
        email__isnull=True
    ).prefetch_related("portfolios")

    # Group by normalized email
    email_groups = {}
    for owner in owners:
        email = _normalize_email(owner.email)
        if not email:
            continue
        email_groups.setdefault(email, []).append(owner)

    recipients = []
    for norm_email, group_owners in sorted(email_groups.items()):
        # Union portfolios
        portfolio_pks = set()
        for owner in group_owners:
            for pk in owner.portfolios.values_list("pk", flat=True):
                portfolio_pks.add(pk)

        if not portfolio_pks:
            continue

        rep_owner = min(group_owners, key=lambda o: o.pk)
        owner_name = _owner_greeting_name(rep_owner)

        # Check each portfolio's note status
        from core.models import Portfolio

        portfolios = Portfolio.objects.filter(
            pk__in=portfolio_pks, is_active=True,
        ).order_by("name")
        portfolio_info = []
        all_approved = True

        for portfolio in portfolios:
            note = PortfolioMonthlyNote.objects.filter(
                portfolio=portfolio,
                period_type=period_type,
                period_start=period_start,
            ).first()

            if note:
                portfolio_info.append({
                    "id": portfolio.pk,
                    "name": portfolio.name,
                    "status": note.status,
                })
                if note.status != "approved":
                    all_approved = False
                elif not note.approved_generated_note:
                    all_approved = False
            else:
                portfolio_info.append({
                    "id": portfolio.pk,
                    "name": portfolio.name,
                    "status": "missing",
                })
                all_approved = False

        # Check if already sent (EmailDraft with status=sent for this email/period)
        is_sent = EmailDraft.objects.filter(
            product="monthly_owner_notes",
            recipient_email=norm_email,
            period_type=period_type,
            period_start=period_start,
            status="sent",
        ).exists()

        recipients.append({
            "recipient_email": norm_email,
            "owner_name": owner_name,
            "owner_names": [o.name for o in sorted(group_owners, key=lambda o: o.pk)],
            "portfolio_count": len(portfolio_pks),
            "portfolios": portfolio_info,
            "all_approved": all_approved,
            "is_sent": is_sent,
        })

    return recipients


# ---------------------------------------------------------------------------
# Send path
# ---------------------------------------------------------------------------


def send_draft(
    draft: EmailDraft,
    acting_user,
    recipient_override: str | None = None,
    sandbox: bool = False,
    resend: bool = False,
) -> dict:
    """
    Send a single EmailDraft via SendGrid.

    Returns a dict with send metadata (draft_id, recipient, mode, status, etc.).
    Raises PermissionError, ValueError, or RuntimeError on failure.
    """
    # 1. Role gate
    if not acting_user.can_access(draft.product):
        raise PermissionError(
            f"User {acting_user.username} cannot access product '{draft.product}'"
        )

    # 2. State guards
    if draft.status == "sent" and not resend:
        raise ValueError(f"Draft {draft.pk} has already been sent")
    if not draft.subject or not draft.subject.strip():
        raise ValueError(f"Draft {draft.pk} has an empty subject")
    if not draft.body_html or not draft.body_html.strip():
        raise ValueError(f"Draft {draft.pk} has an empty body")

    # 3. Resolve recipient — prefer recipient_email, fall back to owner.email
    if recipient_override:
        recipient = recipient_override
    elif draft.recipient_email:
        recipient = draft.recipient_email
    else:
        recipient = draft.owner.email

    # Determine mode label for logging
    if sandbox:
        mode = "sandbox"
    elif recipient_override:
        mode = "test"
    elif resend:
        mode = "resend"
    else:
        mode = "live"

    # 4. Send via SendGrid
    if draft.product == "monthly_owner_notes":
        # SendGrid dynamic template — inject HTML fragments
        template_id = getattr(
            settings, "COMMS_SENDGRID_MONTHLY_TEMPLATE_ID", ""
        )
        try:
            fragments = json.loads(draft.body_html)
            financials_html = fragments.get("financials_html", "")
            notes_html = fragments.get("notes_html", "")
        except (json.JSONDecodeError, TypeError):
            raise ValueError(
                f"Draft {draft.pk} has legacy HTML body and must be "
                f"regenerated before sending."
            )

        owner_name = _owner_greeting_name(draft.owner)

        message = Mail(
            from_email=settings.COMMS_FROM_EMAIL,
            to_emails=recipient,
            subject=draft.subject,
        )
        message.template_id = template_id
        message.dynamic_template_data = {
            "owner_name": owner_name,
            "financials_html": financials_html,
            "notes_html": notes_html,
        }

        # CC accounting (skip on resend — accounting already has the original)
        if not sandbox and not resend:
            cc_email = getattr(settings, "COMMS_CC_EMAIL", "")
            if cc_email:
                message.add_cc(Cc(cc_email))
    else:
        # Standard HTML send (maintenance, etc.)
        message = Mail(
            from_email=settings.COMMS_FROM_EMAIL,
            to_emails=recipient,
            subject=draft.subject,
            html_content=draft.body_html,
        )

    if sandbox:
        message.mail_settings = MailSettings(sandbox_mode=SandBoxMode(True))

    sg = sendgrid.SendGridAPIClient(settings.SENDGRID_API_KEY)
    try:
        response = sg.send(message)
    except Exception:
        logger.error(
            "comms_send_draft_failed",
            extra={
                "draft_id": draft.pk,
                "owner": str(draft.owner),
                "recipient": recipient,
                "sent_by": acting_user.username,
                "mode": mode,
            },
        )
        raise

    status_code = response.status_code
    if status_code < 200 or status_code >= 300:
        logger.error(
            "comms_send_draft_non_2xx",
            extra={
                "draft_id": draft.pk,
                "sendgrid_status": status_code,
                "mode": mode,
            },
        )
        raise RuntimeError(
            f"SendGrid returned {status_code} for draft {draft.pk}"
        )

    # Extract message ID from response headers
    sg_message_id = ""
    if hasattr(response, "headers") and response.headers:
        sg_message_id = response.headers.get("X-Message-Id", "")

    # 5. Mark sent ONLY on live send (not sandbox, not test-email)
    if not sandbox and recipient_override is None:
        if resend:
            draft.sent_at = timezone.now()
            draft.sent_by = acting_user
            draft.save(update_fields=["sent_at", "sent_by"])
        else:
            draft.status = "sent"
            draft.sent_at = timezone.now()
            draft.sent_by = acting_user
            draft.save(update_fields=["status", "sent_at", "sent_by"])

    # 7. Structured log
    result = {
        "draft_id": draft.pk,
        "owner": str(draft.owner),
        "recipient": recipient,
        "sent_by": acting_user.username,
        "mode": mode,
        "sendgrid_status": status_code,
        "sendgrid_message_id": sg_message_id,
    }
    logger.info("comms_send_draft_ok", extra=result)

    return result


def resend_monthly_owner_emails(period_start, sent_before, acting_user, *, limit=None, dry_run=False):
    """
    Re-deliver monthly owner emails whose original send used a stale template.

    Selects EmailDrafts that were sent before *sent_before* and yields one
    result dict per draft.  Uses the draft's stored body_html (no reassembly).
    Stops on the first send failure so the operator can investigate.

    A successful resend updates sent_at to now(), which moves the draft past
    the cutoff so re-running is safe.

    Yields dicts: {"draft", "action": "would_send"|"sent"|"failed", ...}
    """
    eligible = (
        EmailDraft.objects.filter(
            product="monthly_owner_notes",
            period_type="monthly",
            period_start=period_start,
            status="sent",
            sent_at__lt=sent_before,
        )
        .exclude(body_html="")
        .order_by("pk")
    )
    if limit is not None:
        eligible = eligible[:limit]

    for draft in eligible:
        if dry_run:
            yield {"draft": draft, "action": "would_send"}
            continue

        try:
            result = send_draft(draft, acting_user, resend=True)
            yield {"draft": draft, "action": "sent", "result": result}
        except Exception as exc:
            yield {"draft": draft, "action": "failed", "error": str(exc)}
            return  # stop on first failure


# ---------------------------------------------------------------------------
# Owner Distribution snapshots (Layer 1)
# ---------------------------------------------------------------------------


def build_distribution_snapshot(portfolio, month_start, month_end, transactions, *, balance_index=None):
    """
    Pure function. Calls selectors over pre-fetched transactions and
    assembles the snapshot payload for one portfolio.

    Returns dict ready for upsert_distribution_snapshot():
        {
            "portfolio": Portfolio,
            "period_start": date,
            "period_end": date,
            "distribution_amount": Decimal,
            "distribution_date": date | None,
            "line_items": [{"property_id", "property_address",
                            "expected", "collected", "tenant_balance"}],
        }
    """
    from datetime import date as date_type

    from .selectors import (
        _build_lease_date_index,
        get_portfolio_distribution,
        get_rent_by_property,
    )

    lease_date_index = _build_lease_date_index(transactions)
    rent_data = get_rent_by_property(
        portfolio, month_start, month_end, transactions,
        lease_date_index=lease_date_index,
    )
    dist_data = get_portfolio_distribution(
        portfolio, month_start, month_end, transactions
    )

    # Convert Decimals to strings for JSON serialization
    line_items = [
        {
            "property_id": item["property_id"],
            "property_address": item["property_address"],
            "expected": str(item["expected"]),
            "collected": str(item["collected"]),
            "tenant_balance": str(balance_index.get(item["property_id"], 0))
                if balance_index else "0",
        }
        for item in rent_data
    ]

    # Parse distribution date string to date object
    dist_date = None
    if dist_data["date"]:
        try:
            dist_date = date_type.fromisoformat(dist_data["date"])
        except (ValueError, TypeError):
            pass

    return {
        "portfolio": portfolio,
        "period_start": month_start,
        "period_end": month_end,
        "distribution_amount": dist_data["amount"],
        "distribution_date": dist_date,
        "line_items": line_items,
    }


def upsert_distribution_snapshot(payload):
    """
    Thin atomic writer. Idempotent upsert keyed on
    (portfolio, period_type="monthly", period_start).

    Returns (snapshot_instance, was_created).
    """
    from .models import PortfolioDistributionSnapshot

    defaults = {
        "period_end": payload["period_end"],
        "distribution_amount": payload["distribution_amount"],
        "distribution_date": payload["distribution_date"],
        "line_items": payload["line_items"],
    }
    if "undeposited_amount" in payload:
        defaults["undeposited_amount"] = payload["undeposited_amount"]
    if "undeposited_as_of" in payload:
        defaults["undeposited_as_of"] = payload["undeposited_as_of"]

    snapshot, created = PortfolioDistributionSnapshot.objects.update_or_create(
        portfolio=payload["portfolio"],
        period_type="monthly",
        period_start=payload["period_start"],
        defaults=defaults,
    )

    action = "created" if created else "updated"
    logger.info(
        "comms_distribution_snapshot_upserted",
        extra={
            "portfolio": str(payload["portfolio"]),
            "period_start": str(payload["period_start"]),
            "action": action,
            "distribution_amount": str(payload["distribution_amount"]),
            "property_count": len(payload["line_items"]),
        },
    )

    return snapshot, created


# ---------------------------------------------------------------------------
# Owner Distribution email assembly + send (Layer 2)
# ---------------------------------------------------------------------------


def assemble_owner_distribution_email(recipient_email, period_start, period_type="monthly"):
    """
    Assemble an owner-grain distribution email from PortfolioDistributionSnapshot rows.

    Returns dict | None:
      - None if owner has zero qualifying portfolios (no distribution_amount > 0 with date set)
      - Otherwise: {"owner_name", "body_html", "portfolios", "subject"}

    Inclusion gate: a portfolio is included ONLY if distribution_amount > 0 AND distribution_date is set.
    """
    from datetime import date as date_type
    from decimal import Decimal

    from django.conf import settings

    from core.models import Owner, Portfolio

    from .models import PortfolioDistributionSnapshot

    norm_email = _normalize_email(recipient_email)
    if not norm_email:
        return None

    # Group active owners sharing this email, union their portfolios
    owners = list(
        Owner.objects.filter(
            is_active=True,
            email__iexact=norm_email,
        ).prefetch_related("portfolios")
    )
    if not owners:
        return None

    # Representative owner (lowest PK, deterministic)
    rep_owner = min(owners, key=lambda o: o.pk)
    owner_name = _owner_greeting_name(rep_owner)

    # Union portfolios, dedupe by PK
    portfolio_pks = set()
    for owner in owners:
        for pk in owner.portfolios.values_list("pk", flat=True):
            portfolio_pks.add(pk)

    if not portfolio_pks:
        return None

    # Fetch portfolios sorted by name
    portfolios = Portfolio.objects.filter(
        pk__in=portfolio_pks, is_active=True,
    ).order_by("name")

    from django.utils import timezone as tz

    fragments = []
    portfolio_info = []
    grand_expected = Decimal("0")
    grand_collected = Decimal("0")
    grand_distribution = Decimal("0")
    show_balance_footnote = False

    for portfolio in portfolios:
        snapshot = PortfolioDistributionSnapshot.objects.filter(
            portfolio=portfolio,
            period_type=period_type,
            period_start=period_start,
        ).first()

        if not snapshot:
            continue

        if not snapshot.line_items:
            continue

        # Compute subtotals from line_items
        total_expected = sum(Decimal(item["expected"]) for item in snapshot.line_items)
        total_collected = sum(Decimal(item["collected"]) for item in snapshot.line_items)

        # Derive as-of date from snapshot.updated_at (auto_now=True, ET)
        balance_as_of = (
            tz.localtime(snapshot.updated_at)
            .strftime("%b %d, %Y")
            .replace(" 0", " ")
        )

        # Format line items for template — include tenant_balance only when > 0
        formatted_items = []
        for item in snapshot.line_items:
            fi = {
                "property_address": item["property_address"],
                "expected": f"{Decimal(item['expected']):,.2f}",
                "collected": f"{Decimal(item['collected']):,.2f}",
            }
            bal = Decimal(item.get("tenant_balance", "0"))
            if bal > 0:
                fi["tenant_balance"] = f"{bal:,.2f}"
                show_balance_footnote = True
            formatted_items.append(fi)

        has_distribution = (
            snapshot.distribution_amount > 0 and snapshot.distribution_date is not None
        )

        fragment_context = {
            "portfolio_name": portfolio.name,
            "line_items": formatted_items,
            "total_expected": f"{total_expected:,.2f}",
            "total_collected": f"{total_collected:,.2f}",
            "distribution_amount": f"{snapshot.distribution_amount:,.2f}",
            "has_distribution": has_distribution,
            "distribution_date": (
                snapshot.distribution_date.strftime("%b %d, %Y")
                if has_distribution
                else ""
            ),
            "balance_as_of": balance_as_of,
        }
        if snapshot.undeposited_amount and snapshot.undeposited_amount > 0:
            fragment_context["undeposited_amount"] = f"{snapshot.undeposited_amount:,.2f}"
            if snapshot.undeposited_as_of:
                fragment_context["undeposited_as_of"] = (
                    snapshot.undeposited_as_of.strftime("%b %d, %Y").replace(" 0", " ")
                )

        fragment_html = render_to_string(
            "comms/emails/distribution_fragment.html",
            fragment_context,
        )
        fragments.append(fragment_html)

        portfolio_info.append({
            "id": portfolio.pk,
            "name": portfolio.name,
        })

        grand_expected += total_expected
        grand_collected += total_collected
        grand_distribution += snapshot.distribution_amount

    # Zero qualifying fragments → no email
    if not fragments:
        return None

    # Compute period label and by-date for statement reminder
    import calendar

    period_label = _format_period_label(period_type, period_start, period_start)
    month_name = period_start.strftime("%B")

    # by_date = 5th of month after period_start
    if period_start.month == 12:
        next_month = date_type(period_start.year + 1, 1, 5)
    else:
        next_month = date_type(period_start.year, period_start.month + 1, 5)
    by_date = next_month.strftime("%B %d").replace(" 0", " ")

    portal_url = getattr(settings, "OWNER_PORTAL_URL", "")
    show_grand_total = len(fragments) > 1

    body_html = render_to_string(
        "comms/emails/distribution_envelope.html",
        {
            "owner_first_name": owner_name,
            "period_label": period_label,
            "fragments_html": "\n".join(fragments),
            "show_grand_total": show_grand_total,
            "grand_total_expected": f"{grand_expected:,.2f}",
            "grand_total_collected": f"{grand_collected:,.2f}",
            "grand_total_distribution": f"{grand_distribution:,.2f}",
            "month_name": month_name,
            "by_date": by_date,
            "portal_url": portal_url,
            "show_balance_footnote": show_balance_footnote,
        },
    )

    subject = f"Your {month_name} distribution from Vesta"

    return {
        "owner_name": owner_name,
        "body_html": body_html,
        "portfolios": portfolio_info,
        "subject": subject,
    }


def send_distribution_email(
    recipient_email, period_start, period_type, period_end,
    acting_user, recipient_override=None, sandbox=False,
):
    """
    Single guarded send helper — both CLI and dashboard route through this.

    Returns:
      - "already_sent" if EmailDraft with status="sent" already exists
      - "no_activity" if assemble returns None
      - dict with send result on success

    Raises ValueError if OWNER_PORTAL_URL is blank in live mode.
    """
    from django.conf import settings

    from core.models import Owner

    norm_email = _normalize_email(recipient_email)

    # 1. Already-sent skip
    already_sent = EmailDraft.objects.filter(
        product="owner_distributions",
        recipient_email=norm_email,
        period_type=period_type,
        period_start=period_start,
        status="sent",
    ).exists()
    if already_sent:
        return "already_sent"

    # 2. Assemble
    assembled = assemble_owner_distribution_email(
        norm_email, period_start, period_type=period_type,
    )
    if assembled is None:
        return "no_activity"

    # 3. OWNER_PORTAL_URL guard — live mode requires it
    portal_url = getattr(settings, "OWNER_PORTAL_URL", "")
    is_live = not sandbox and recipient_override is None
    if not portal_url and is_live:
        raise ValueError(
            "OWNER_PORTAL_URL is not set. Refusing live send without portal URL."
        )

    # 4. Upsert EmailDraft
    rep_owner = Owner.objects.filter(
        is_active=True,
        email__iexact=norm_email,
    ).order_by("pk").first()

    if not rep_owner:
        return "no_activity"

    draft, _ = EmailDraft.objects.update_or_create(
        product="owner_distributions",
        owner=rep_owner,
        period_type=period_type,
        period_start=period_start,
        defaults={
            "recipient_email": norm_email,
            "subject": assembled["subject"],
            "body_html": assembled["body_html"],
            "generated_note": "",
            "period_end": period_end,
            "status": "approved",
            "sent_at": None,
            "sent_by": None,
        },
    )

    # 5. Send
    result = send_draft(
        draft=draft,
        acting_user=acting_user,
        recipient_override=recipient_override,
        sandbox=sandbox,
    )

    return result


# ---------------------------------------------------------------------------
# Generic email send — no draft, no role gate
# ---------------------------------------------------------------------------


def send_email(
    *,
    to_emails: list[str],
    subject: str,
    html_content: str,
    sandbox: bool = False,
) -> dict:
    """
    Send a single email to one or more recipients via SendGrid.

    Unlike send_draft(), this does NOT require an EmailDraft row, an Owner,
    or a role-gated acting_user.  It is a thin SendGrid wrapper for
    automation products (tenant notices) that don't go through the
    comms draft/review pipeline.

    Uses is_multiple=True so each recipient gets their own Personalization
    and cannot see the other addresses.

    Returns {"message_id": str, "status_code": int}.
    """
    if not to_emails:
        raise ValueError("send_email requires at least one recipient")

    message = Mail(
        from_email=settings.COMMS_FROM_EMAIL,
        to_emails=to_emails,
        subject=subject,
        html_content=html_content,
        is_multiple=True,
    )

    if sandbox:
        message.mail_settings = MailSettings(sandbox_mode=SandBoxMode(True))

    sg = sendgrid.SendGridAPIClient(settings.SENDGRID_API_KEY)
    try:
        response = sg.send(message)
    except Exception:
        logger.error(
            "send_email_failed",
            extra={
                "to_emails": to_emails,
                "subject": subject[:100],
            },
        )
        raise

    status_code = response.status_code
    if status_code < 200 or status_code >= 300:
        raise RuntimeError(
            f"SendGrid returned {status_code} for send_email"
        )

    message_id = ""
    if hasattr(response, "headers") and response.headers:
        message_id = response.headers.get("X-Message-Id", "")

    logger.info(
        "send_email_ok",
        extra={
            "to_count": len(to_emails),
            "subject": subject[:100],
            "status_code": status_code,
            "message_id": message_id,
            "sandbox": sandbox,
        },
    )

    return {"message_id": message_id, "status_code": status_code}
