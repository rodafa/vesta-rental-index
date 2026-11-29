"""Server-rendered dashboard views for weekly leasing notes."""

import logging
import zoneinfo
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.db.models import Count, Max, Min
from django.http import HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from comms.models import EmailDraft
from comms.services import send_draft
from leasing.email_services import assemble_leasing_drafts
from leasing.models import PortfolioLeasingNote, UnitNote
from leasing.note_services import check_banned_phrases, prepare_market_for_template, render_leasing_notes_html_from_snapshot
from leasing.selectors import get_prior_weekly_notes

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _period_params(request):
    """Extract and return (period_start, period_end) from GET params, or (None, None)."""
    from datetime import date

    start_param = request.GET.get("start")
    end_param = request.GET.get("end")
    if start_param and end_param:
        try:
            return date.fromisoformat(start_param), date.fromisoformat(end_param)
        except ValueError:
            pass
    return None, None


def _default_period():
    """Return the most recent note period, or (None, None)."""
    latest = (
        PortfolioLeasingNote.objects
        .order_by("-period_start")
        .values("period_start", "period_end")
        .first()
    )
    if latest:
        return latest["period_start"], latest["period_end"]
    return None, None


def _period_qs(period_start, period_end):
    """Return query string for period params."""
    if period_start and period_end:
        return urlencode({"start": period_start.isoformat(), "end": period_end.isoformat()})
    return ""


def _check_draft_staleness(drafts, period_start, period_type="weekly"):
    """
    For each draft, check whether any contributing PortfolioLeasingNote
    was updated after the draft was assembled.

    Returns a dict mapping draft.pk -> bool (True = stale).
    """
    stale_map = {}
    for draft in drafts:
        portfolio_pks = list(draft.owner.portfolios.values_list("pk", flat=True))
        max_note_updated = PortfolioLeasingNote.objects.filter(
            portfolio_id__in=portfolio_pks,
            period_type=period_type,
            period_start=period_start,
        ).aggregate(latest=Max("updated_at"))["latest"]

        stale_map[draft.pk] = bool(
            max_note_updated
            and draft.generated_at
            and max_note_updated > draft.generated_at
        )
    return stale_map


# ---------------------------------------------------------------------------
# Notes list
# ---------------------------------------------------------------------------

@require_GET
@login_required
def leasing_notes_list(request):
    """List leasing notes for a period, defaulting to the most recent."""
    if not request.user.can_access("leasing"):
        return HttpResponseForbidden("Access denied.")

    period_start, period_end = _period_params(request)
    if period_start is None or period_end is None:
        period_start, period_end = _default_period()

    notes = []
    total = drafts = approved = edited = 0

    if period_start and period_end:
        qs = (
            PortfolioLeasingNote.objects
            .filter(period_start=period_start, period_end=period_end)
            .select_related("portfolio")
            .order_by("portfolio__name")
        )
        for note in qs:
            snapshot = note.unit_snapshot or {}
            unit_count = len(snapshot.get("unit_contexts", []))

            owner_emails = set()
            for owner in note.portfolio.owners.all():
                email = (owner.email or "").strip().lower()
                if email:
                    owner_emails.add(email)

            notes.append({
                "note": note,
                "unit_count": unit_count,
                "recipient_count": len(owner_emails),
            })

            total += 1
            if note.status == "draft":
                drafts += 1
            elif note.status == "approved":
                approved += 1
            if note.is_edited:
                edited += 1

    # Check for drafts ready count
    draft_count = 0
    if period_start and period_end:
        draft_count = EmailDraft.objects.filter(
            product="leasing",
            period_start=period_start,
            period_end=period_end,
        ).count()

    # --- Send status for the period on screen (Query 1) ---
    send_status_text = ""
    send_status_color = "#6EA5CD"
    if period_start and period_end:
        agg = EmailDraft.objects.filter(
            product="leasing",
            period_start=period_start,
            period_end=period_end,
            status="sent",
        ).aggregate(earliest=Min("sent_at"), n=Count("id"))

        sent_count = agg["n"] or 0
        if sent_count > 0:
            send_status_color = "#39B54A"
            if agg["earliest"] is not None:
                eastern = zoneinfo.ZoneInfo("America/New_York")
                dt = agg["earliest"].astimezone(eastern)
                send_status_text = (
                    f"Sent to {sent_count} recipient{'' if sent_count == 1 else 's'}"
                    f" on {dt.strftime('%b')} {dt.day}, {dt.strftime('%Y')}"
                    f" at {dt.strftime('%I:%M %p').lstrip('0')} ET"
                )
            else:
                send_status_text = (
                    f"Sent to {sent_count} recipient{'' if sent_count == 1 else 's'}"
                )
        elif draft_count > 0:
            send_status_color = "#D67011"
            send_status_text = (
                f"Assembled, not yet sent \u2014 {draft_count}"
                f" draft{'' if draft_count == 1 else 's'} ready"
            )
        else:
            send_status_text = "Not yet assembled"

    # --- Most recent leasing send, any period (Query 2) ---
    last_send_text = ""
    if period_start and period_end:
        last_sent = (
            EmailDraft.objects.filter(product="leasing", status="sent")
            .order_by("-sent_at")
            .values("sent_at", "period_start", "period_end")
            .first()
        )
        if last_sent:
            same_period = (
                last_sent["period_start"] == period_start
                and last_sent["period_end"] == period_end
            )
            if not same_period:
                # Query 3 (conditional): count recipients for that period
                ls_count = EmailDraft.objects.filter(
                    product="leasing",
                    status="sent",
                    period_start=last_sent["period_start"],
                    period_end=last_sent["period_end"],
                ).count()
                ls = last_sent["period_start"]
                le = last_sent["period_end"]
                ls_label = f"{ls.strftime('%b')} {ls.day}"
                le_label = f"{le.strftime('%b')} {le.day}"
                if last_sent["sent_at"] is not None:
                    eastern = zoneinfo.ZoneInfo("America/New_York")
                    dt = last_sent["sent_at"].astimezone(eastern)
                    last_send_text = (
                        f"Last leasing send: {ls_label}\u2013{le_label},"
                        f" {ls_count} recipient{'' if ls_count == 1 else 's'},"
                        f" {dt.strftime('%b')} {dt.day}"
                    )
                else:
                    last_send_text = (
                        f"Last leasing send: {ls_label}\u2013{le_label},"
                        f" {ls_count} recipient{'' if ls_count == 1 else 's'}"
                    )

    return render(request, "comms/leasing_notes_list.html", {
        "notes": notes,
        "period_start": period_start,
        "period_end": period_end,
        "total": total,
        "drafts": drafts,
        "approved": approved,
        "edited": edited,
        "all_approved": total > 0 and drafts == 0,
        "draft_count": draft_count,
        "send_status_text": send_status_text,
        "send_status_color": send_status_color,
        "last_send_text": last_send_text,
        "error_message": request.GET.get("error", ""),
        "success_message": request.GET.get("success", ""),
    })


# ---------------------------------------------------------------------------
# Note detail / edit
# ---------------------------------------------------------------------------

@require_http_methods(["GET", "POST"])
@login_required
def leasing_note_detail_or_edit(request, note_id):
    """GET: detail/preview. POST: save edits."""
    if not request.user.can_access("leasing"):
        return HttpResponseForbidden("Access denied.")

    if request.method == "POST":
        return _leasing_note_edit(request, note_id)
    return _leasing_note_detail(request, note_id)


def _leasing_note_detail(request, note_id):
    """Render detail page with email preview and per-unit edit form."""
    from leasing.models import UnitLeasingSnapshot, UnitPriceChange

    note = get_object_or_404(PortfolioLeasingNote, pk=note_id)
    snapshot = note.unit_snapshot or {}
    unit_contexts = snapshot.get("unit_contexts", [])
    unit_summaries = (snapshot.get("ai_result") or {}).get("unit_summaries", {})
    edited_notes = note.edited_notes or {}
    recommended_actions = note.recommended_actions or {}

    # Load raw snapshot rows for dashboard-only application data (with workflow_step)
    unit_ids = [ctx["unit_id"] for ctx in unit_contexts]
    raw_app_map = {}
    if unit_ids and note.period_start and note.period_end:
        for snap in UnitLeasingSnapshot.objects.filter(
            unit_id__in=unit_ids,
            period_start=note.period_start,
            period_end=note.period_end,
        ):
            raw_app_map[snap.unit_id] = snap.applications or []

    # Load full price change history per unit (all time, not just period)
    price_history_map = {}
    if unit_ids:
        for pc in UnitPriceChange.objects.filter(
            unit_id__in=unit_ids,
        ).order_by("detected_at"):
            price_history_map.setdefault(pc.unit_id, []).append(pc)

    # Check intro for banned phrases.  The intro is not editable on
    # the review screen, so we always check the AI-generated text.
    ai_intro = (snapshot.get("ai_result") or {}).get("intro", "")
    intro_tone_flags = check_banned_phrases(ai_intro)

    # Load non-archived team notes for units in this note
    unit_notes_map = {}
    pinned_notes_by_unit = {}
    if unit_ids:
        for un in UnitNote.objects.filter(
            unit_id__in=unit_ids,
            archived_at__isnull=True,
        ).select_related("author"):
            if un.is_pinned:
                pinned_notes_by_unit.setdefault(un.unit_id, []).append(un)
            else:
                unit_notes_map.setdefault(un.unit_id, []).append(un)

    units = []
    for ctx in unit_contexts:
        uid = str(ctx["unit_id"])
        int_uid = ctx["unit_id"]
        current_text = edited_notes.get(uid) or unit_summaries.get(uid, "")
        current_action = recommended_actions.get(uid, "")
        units.append({
            "uid": uid,
            "int_uid": int_uid,
            "address": ctx.get("address", f"Unit {uid}"),
            "current_text": current_text,
            "current_action": current_action,
            "applications": raw_app_map.get(int_uid, []),
            "price_history": price_history_map.get(int_uid, []),
            "market": prepare_market_for_template(ctx.get("market") or {}),
            "tone_flags": check_banned_phrases(current_text)
                         + check_banned_phrases(current_action),
            "team_notes": unit_notes_map.get(int_uid, []),
            "pinned_notes": pinned_notes_by_unit.get(int_uid, []),
        })

    has_any_market = any(bool(u.get("market")) for u in units)
    has_any_pinned = any(u["pinned_notes"] for u in units)

    period_label = ""
    if note.period_start and note.period_end:
        period_label = f"{note.period_start.strftime('%b %d')} \u2013 {note.period_end.strftime('%b %d, %Y')}"

    prior_notes = get_prior_weekly_notes(note.portfolio_id, note.period_start)

    return render(request, "comms/leasing_note_detail.html", {
        "note": note,
        "period_label": period_label,
        "units": units,
        "has_snapshot": bool(unit_contexts),
        "has_any_market": has_any_market,
        "has_any_pinned": has_any_pinned,
        "notes_html": note.notes_html,
        "period_start": note.period_start,
        "period_end": note.period_end,
        "intro_tone_flags": intro_tone_flags,
        "prior_notes": prior_notes,
    })


def _leasing_note_edit(request, note_id):
    """Process POST: save per-unit edited text, re-render HTML."""
    note = get_object_or_404(PortfolioLeasingNote, pk=note_id)
    snapshot = note.unit_snapshot or {}
    unit_contexts = snapshot.get("unit_contexts", [])

    valid_uids = {str(ctx["unit_id"]) for ctx in unit_contexts}

    edited_notes = {}
    recommended_actions = {}
    for key, value in request.POST.items():
        if key.startswith("unit_"):
            uid = key[5:]
            if uid not in valid_uids:
                logger.warning(
                    "leasing_note_edit_invalid_uid",
                    extra={"note_id": note_id, "uid": uid},
                )
                continue
            text = value.strip()
            if text:
                edited_notes[uid] = text
        elif key.startswith("action_"):
            uid = key[7:]
            if uid not in valid_uids:
                logger.warning(
                    "leasing_note_edit_invalid_action_uid",
                    extra={"note_id": note_id, "uid": uid},
                )
                continue
            text = value.strip()
            if text:
                recommended_actions[uid] = text

    note.edited_notes = edited_notes
    note.recommended_actions = recommended_actions
    note.notes_html = render_leasing_notes_html_from_snapshot(
        note.unit_snapshot, note.edited_notes, note.recommended_actions,
    )
    note.is_edited = True
    note.save(update_fields=[
        "edited_notes", "recommended_actions", "notes_html",
        "is_edited", "updated_at",
    ])

    return redirect("leasing-notes-detail", note_id=note.pk)


# ---------------------------------------------------------------------------
# Approve / unapprove
# ---------------------------------------------------------------------------

@require_POST
@login_required
def leasing_note_approve(request, note_id):
    """Flip PortfolioLeasingNote.status between draft and approved."""
    if not request.user.can_access("leasing"):
        return HttpResponseForbidden("Access denied.")

    note = get_object_or_404(PortfolioLeasingNote, pk=note_id)
    action = request.POST.get("action", "")

    if action == "approve":
        note.status = "approved"
    elif action == "unapprove":
        note.status = "draft"
    else:
        return redirect("leasing-notes-detail", note_id=note.pk)

    note.save(update_fields=["status", "updated_at"])

    logger.info(
        "leasing_note_status_changed",
        extra={
            "note_id": note.pk,
            "portfolio": str(note.portfolio),
            "new_status": note.status,
            "user": request.user.username,
        },
    )

    qs = _period_qs(note.period_start, note.period_end)
    url = f"/dashboard/leasing-notes/{note.pk}/"
    if qs:
        url += f"?{qs}"
    return redirect(url)


# ---------------------------------------------------------------------------
# Assemble drafts
# ---------------------------------------------------------------------------

@require_POST
@login_required
def leasing_notes_assemble(request):
    """Assemble EmailDraft rows for all approved leasing notes in the period."""
    if not request.user.can_access("leasing"):
        return HttpResponseForbidden("Access denied.")

    period_start, period_end = _period_params(request)
    if period_start is None or period_end is None:
        period_start, period_end = _default_period()

    if not period_start or not period_end:
        qs = _period_qs(period_start, period_end)
        return redirect(f"/dashboard/leasing-notes/?{urlencode({'error': 'No period selected.'})}&{qs}")

    result = assemble_leasing_drafts(period_start, period_end)

    qs_params = {"start": period_start.isoformat(), "end": period_end.isoformat()}

    if result["blocking_portfolios"]:
        names = ", ".join(result["blocking_portfolios"])
        qs_params["error"] = f"Cannot assemble: not approved: {names}"
        return redirect(f"/dashboard/leasing-notes/?{urlencode(qs_params)}")

    qs_params["success"] = (
        f"Assembled: {result['created']} created, {result['updated']} updated, "
        f"{result['skipped']} skipped."
    )
    if result["errors"]:
        qs_params["success"] += f" {len(result['errors'])} error(s)."

    return redirect(f"/dashboard/leasing-notes/drafts/?{urlencode(qs_params)}")


# ---------------------------------------------------------------------------
# Drafts list
# ---------------------------------------------------------------------------

@require_GET
@login_required
def leasing_drafts_list(request):
    """List EmailDraft rows for the period with staleness detection."""
    if not request.user.can_access("leasing"):
        return HttpResponseForbidden("Access denied.")

    period_start, period_end = _period_params(request)
    if period_start is None or period_end is None:
        period_start, period_end = _default_period()

    drafts_qs = []
    stale_map = {}
    has_stale = False

    if period_start and period_end:
        drafts_qs = list(
            EmailDraft.objects.filter(
                product="leasing",
                period_start=period_start,
                period_end=period_end,
            )
            .select_related("owner")
            .order_by("recipient_email")
        )

        stale_map = _check_draft_staleness(drafts_qs, period_start)
        has_stale = any(stale_map.values())

    # Build display rows with unit/portfolio counts
    draft_rows = []
    unsent_rows = []
    for draft in drafts_qs:
        portfolio_pks = list(draft.owner.portfolios.values_list("pk", flat=True))
        notes = PortfolioLeasingNote.objects.filter(
            portfolio_id__in=portfolio_pks,
            period_type="weekly",
            period_start=period_start,
        )
        portfolio_count = notes.count()
        unit_count = 0
        for n in notes:
            snap = n.unit_snapshot or {}
            unit_count += len(snap.get("unit_contexts", []))

        is_stale = stale_map.get(draft.pk, False)
        row = {
            "draft": draft,
            "portfolio_count": portfolio_count,
            "unit_count": unit_count,
            "is_stale": is_stale,
        }
        draft_rows.append(row)
        if draft.status != "sent" and not is_stale:
            unsent_rows.append(row)

    return render(request, "comms/leasing_drafts_list.html", {
        "draft_rows": draft_rows,
        "unsent_rows": unsent_rows,
        "period_start": period_start,
        "period_end": period_end,
        "has_stale": has_stale,
        "success_message": request.GET.get("success", ""),
        "error_message": request.GET.get("error", ""),
    })


# ---------------------------------------------------------------------------
# Test send
# ---------------------------------------------------------------------------

@require_POST
@login_required
def leasing_draft_test_send(request, draft_id):
    """Send a draft's body_html to request.user.email with [TEST] prefix."""
    if not request.user.can_access("leasing"):
        return HttpResponseForbidden("Access denied.")

    draft = get_object_or_404(EmailDraft, pk=draft_id, product="leasing")

    period_start = draft.period_start
    period_end = draft.period_end
    qs_params = {"start": period_start.isoformat(), "end": period_end.isoformat()}

    user_email = (request.user.email or "").strip()
    if not user_email:
        qs_params["error"] = "Cannot test-send: your account has no email address."
        return redirect(f"/dashboard/leasing-notes/drafts/?{urlencode(qs_params)}")

    try:
        # Temporarily prefix subject for test
        original_subject = draft.subject
        draft.subject = f"[TEST] {original_subject}"
        send_draft(draft, request.user, recipient_override=user_email)
        draft.subject = original_subject  # restore in memory (not saved — send_draft doesn't save subject)

        qs_params["success"] = f"Test email sent to {user_email}."
    except Exception as exc:
        qs_params["error"] = f"Test send failed: {exc}"
        logger.exception(
            "leasing_test_send_failed",
            extra={"draft_id": draft_id, "user": request.user.username},
        )

    return redirect(f"/dashboard/leasing-notes/drafts/?{urlencode(qs_params)}")


# ---------------------------------------------------------------------------
# Live send — typed confirmation + recipient selection
# ---------------------------------------------------------------------------

@require_POST
@login_required
def leasing_drafts_send(request):
    """
    Send selected leasing drafts. Requires POST field confirm="SEND".

    Safety:
    - Server-side typed confirmation gate
    - Re-reads each draft from DB before sending (no stale in-memory state)
    - Skips already-sent drafts
    - Skips stale drafts (note updated after assembly)
    - Refuses drafts whose notes are not all approved
    - Each send wrapped in try/except — one failure doesn't abort the rest
    """
    if not request.user.can_access("leasing"):
        return HttpResponseForbidden("Access denied.")

    period_start, period_end = _period_params(request)
    if period_start is None or period_end is None:
        period_start, period_end = _default_period()

    qs_params = {}
    if period_start and period_end:
        qs_params = {"start": period_start.isoformat(), "end": period_end.isoformat()}

    # Typed confirmation gate
    confirm = (request.POST.get("confirm") or "").strip()
    if confirm != "SEND":
        qs_params["error"] = "Send refused: type SEND to confirm."
        return redirect(f"/dashboard/leasing-notes/drafts/?{urlencode(qs_params)}")

    # Collect selected draft IDs from checkboxes
    selected_ids = set()
    for key in request.POST:
        if key.startswith("draft_"):
            try:
                selected_ids.add(int(key[6:]))
            except ValueError:
                pass

    if not selected_ids:
        qs_params["error"] = "No recipients selected."
        return redirect(f"/dashboard/leasing-notes/drafts/?{urlencode(qs_params)}")

    sent = 0
    skipped_sent = 0
    skipped_stale = 0
    skipped_unapproved = 0
    failed = 0
    errors = []

    for draft_id in sorted(selected_ids):
        # Re-read from DB each iteration
        try:
            draft = EmailDraft.objects.select_related("owner").get(
                pk=draft_id, product="leasing",
            )
        except EmailDraft.DoesNotExist:
            errors.append(f"Draft {draft_id}: not found")
            failed += 1
            continue

        # Skip already sent
        if draft.status == "sent":
            skipped_sent += 1
            logger.info(
                "leasing_send_skipped_already_sent",
                extra={"draft_id": draft.pk, "recipient": draft.recipient_email},
            )
            continue

        # Check staleness
        stale_map = _check_draft_staleness([draft], draft.period_start)
        if stale_map.get(draft.pk, False):
            skipped_stale += 1
            errors.append(f"{draft.recipient_email}: stale — reassemble first")
            logger.warning(
                "leasing_send_skipped_stale",
                extra={"draft_id": draft.pk, "recipient": draft.recipient_email},
            )
            continue

        # Check all contributing notes are approved
        portfolio_pks = list(draft.owner.portfolios.values_list("pk", flat=True))
        unapproved = list(
            PortfolioLeasingNote.objects.filter(
                portfolio_id__in=portfolio_pks,
                period_type=draft.period_type,
                period_start=draft.period_start,
            ).exclude(status="approved").values_list("portfolio__name", flat=True)
        )
        if unapproved:
            skipped_unapproved += 1
            names = ", ".join(unapproved)
            errors.append(f"{draft.recipient_email}: unapproved notes ({names})")
            logger.warning(
                "leasing_send_skipped_unapproved",
                extra={
                    "draft_id": draft.pk,
                    "recipient": draft.recipient_email,
                    "unapproved_portfolios": unapproved,
                },
            )
            continue

        # Send
        try:
            send_draft(draft, request.user)
            sent += 1
            logger.info(
                "leasing_send_ok",
                extra={
                    "draft_id": draft.pk,
                    "recipient": draft.recipient_email,
                    "sent_by": request.user.username,
                },
            )
        except Exception as exc:
            failed += 1
            errors.append(f"{draft.recipient_email}: {exc}")
            logger.exception(
                "leasing_send_failed",
                extra={
                    "draft_id": draft.pk,
                    "recipient": draft.recipient_email,
                    "sent_by": request.user.username,
                },
            )

    parts = [f"{sent} sent"]
    if skipped_sent:
        parts.append(f"{skipped_sent} already sent")
    if skipped_stale:
        parts.append(f"{skipped_stale} stale")
    if skipped_unapproved:
        parts.append(f"{skipped_unapproved} unapproved")
    if failed:
        parts.append(f"{failed} failed")

    qs_params["success"] = "Send complete: " + ", ".join(parts) + "."
    if errors:
        qs_params["error"] = " | ".join(errors)

    return redirect(f"/dashboard/leasing-notes/drafts/?{urlencode(qs_params)}")


# ---------------------------------------------------------------------------
# Unit notes — add, pin, toggle include, archive
# ---------------------------------------------------------------------------


def _safe_return_to(request, fallback_url):
    """Return validated local redirect URL from POST data, or fallback."""
    return_to = request.POST.get("return_to", "")
    if return_to and url_has_allowed_host_and_scheme(
        return_to, allowed_hosts={request.get_host()}, require_https=request.is_secure(),
    ):
        return return_to
    return fallback_url


@require_POST
@login_required
def unit_note_add(request):
    """Add a team note to a unit."""
    if not request.user.can_access("leasing"):
        return HttpResponseForbidden("Access denied.")

    leasing_note_id = request.POST.get("leasing_note_id")
    unit_id = request.POST.get("unit_id")
    body = (request.POST.get("body") or "").strip()
    fallback = f"/dashboard/leasing-notes/{leasing_note_id}/" if leasing_note_id else "/dashboard/leasing-notes/"

    if not body or not unit_id or not leasing_note_id:
        return redirect(_safe_return_to(request, fallback))

    # Verify the unit belongs to the leasing note being viewed
    pln = get_object_or_404(PortfolioLeasingNote, pk=leasing_note_id)
    snapshot_unit_ids = {
        ctx["unit_id"]
        for ctx in (pln.unit_snapshot or {}).get("unit_contexts", [])
    }
    try:
        unit_id_int = int(unit_id)
    except (ValueError, TypeError):
        return HttpResponseBadRequest("Invalid unit_id.")
    if unit_id_int not in snapshot_unit_ids:
        return HttpResponseForbidden("Unit does not belong to this note.")

    UnitNote.objects.create(
        unit_id=unit_id,
        author=request.user,
        body=body,
        is_pinned=bool(request.POST.get("is_pinned")),
    )
    return redirect(_safe_return_to(request, fallback))


@require_POST
@login_required
def unit_note_pin(request, note_id):
    """Toggle pinned state on a unit note."""
    if not request.user.can_access("leasing"):
        return HttpResponseForbidden("Access denied.")

    un = get_object_or_404(UnitNote, pk=note_id)
    un.is_pinned = not un.is_pinned
    un.save(update_fields=["is_pinned"])
    return redirect(_safe_return_to(request, "/dashboard/leasing-notes/"))


@require_POST
@login_required
def unit_note_toggle_include(request, note_id):
    """Toggle include_in_owner_email on a unit note."""
    if not request.user.can_access("leasing"):
        return HttpResponseForbidden("Access denied.")

    un = get_object_or_404(UnitNote, pk=note_id)
    un.include_in_owner_email = not un.include_in_owner_email
    un.save(update_fields=["include_in_owner_email"])
    return redirect(_safe_return_to(request, "/dashboard/leasing-notes/"))


@require_POST
@login_required
def unit_note_archive(request, note_id):
    """Archive a unit note (soft-delete)."""
    if not request.user.can_access("leasing"):
        return HttpResponseForbidden("Access denied.")

    un = get_object_or_404(UnitNote, pk=note_id)
    un.archived_at = timezone.now()
    un.save(update_fields=["archived_at"])
    return redirect(_safe_return_to(request, "/dashboard/leasing-notes/"))
