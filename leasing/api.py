"""
Leasing-notes API — weekly portfolio-grain notes + owner-grain send.

Fork of comms/maintenance_api.py adapted for PortfolioLeasingNote (weekly period).
Leasing weeks run Tuesday–Monday (see leasing/periods.py).

Read/view endpoints accept ?start_date=&end_date= or ?week=YYYY-MM-DD:
    GET    /api/reports/leasing-notes?start_date=&end_date= or ?week=
    GET    /api/reports/leasing-notes/progress?start_date=&end_date= or ?week=

Mutation/send endpoints require ?week=YYYY-MM-DD (Tuesday token only):
    PUT    /api/reports/leasing-notes/{id}
    POST   /api/reports/leasing-notes/{id}/approve
    POST   /api/reports/leasing-notes/{id}/unapprove
    POST   /api/reports/leasing-notes/generate
    POST   /api/reports/leasing-notes/approve-all?week=YYYY-MM-DD
    POST   /api/reports/leasing-notes/unapprove-all?week=YYYY-MM-DD
    POST   /api/reports/leasing-notes/delete-all?week=YYYY-MM-DD
    DELETE /api/reports/leasing-notes/{id}

Owner-grain send (standard week only, ?week=YYYY-MM-DD):
    GET  /api/reports/leasing-sends/recipients?week=YYYY-MM-DD
    GET  /api/reports/leasing-sends/recipients/{email}/preview?week=YYYY-MM-DD
    POST /api/reports/leasing-sends/recipients/{email}/send?week=YYYY-MM-DD
    POST /api/reports/leasing-sends/recipients/{email}/test-send?week=YYYY-MM-DD
    POST /api/reports/leasing-sends/send-all?week=YYYY-MM-DD

STATUS: all 15 endpoints are implemented. Awaiting URL wiring in
leasing/api_urls.py, leasing/sends_urls.py, and config/urls.py.

NOTE: leasing/dashboard_views.py _leasing_note_edit REPLACES edited_notes and
recommended_actions wholesale while this API's PUT endpoint MERGES individual
keys. Both run against the same PortfolioLeasingNote rows until the old page
is deleted in a later build.
"""

import copy
import json
import logging
import threading
from datetime import date, timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from comms.models import EmailDraft
from comms.services import (
    _format_period_label,
    _normalize_email,
    assemble_owner_leasing_email,
    send_draft,
)
from leasing.email_services import get_leasing_recipients_for_period
from leasing.models import LeasingGenerationRun, PortfolioLeasingNote, UnitNote
from leasing.note_services import check_banned_phrases, render_leasing_notes_html_from_snapshot
from leasing.selectors import get_prior_unit_notes

logger = logging.getLogger(__name__)

PRODUCT = "leasing"

_LEASING_GEN_TTL = 1800          # seconds — auto-expire a stuck lock


def _require_access(request):
    """Check login and role access. Returns JsonResponse on failure, None on success."""
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Authentication required"}, status=401)
    if not request.user.can_access(PRODUCT):
        return JsonResponse({"error": "Forbidden"}, status=403)
    return None


def _parse_week(request):
    """Extract period_start from ?week=YYYY-MM-DD. Returns a date (Tuesday) or None."""
    week_str = request.GET.get("week", "")
    if not week_str:
        return None
    try:
        d = date.fromisoformat(week_str)
    except ValueError:
        return None
    if d.weekday() != 1:  # Tuesday = 1
        return None
    return d


def _resolve_period(request):
    """Resolve view period from explicit range or Tuesday week token.

    Returns (period_start, period_end, explicit) or None.
    explicit=True: start_date+end_date params, passed through unchanged.
    explicit=False: Tuesday week token, resolved to Tue-Mon pair.
    Used by list + progress endpoints only.
    """
    start_str = request.GET.get("start_date", "")
    end_str = request.GET.get("end_date", "")
    if start_str and end_str:
        try:
            s = date.fromisoformat(start_str)
            e = date.fromisoformat(end_str)
        except ValueError:
            return None
        logger.info(
            "leasing_explicit_range",
            extra={"start_date": start_str, "end_date": end_str},
        )
        return (s, e, True)

    d = _parse_week(request)
    if d is None:
        return None
    return (d, d + timedelta(days=6), False)


def _notes_for_period(period_start, period_end, explicit):
    """Return PortfolioLeasingNote queryset for the resolved period.

    Standard week (explicit=False): exact match on period_start only
    (today's behaviour — period_end is not checked).
    Explicit range (explicit=True): exact match on BOTH period_start
    and period_end, so only notes from that generation run appear.
    """
    qs = PortfolioLeasingNote.objects.filter(
        period_type="weekly",
        period_start=period_start,
        portfolio__is_active=True,
    )
    if explicit:
        qs = qs.filter(period_end=period_end)
    return qs


def _week_has_sent_emails(period_start):
    """True if any leasing email has been sent for this weekly period."""
    return EmailDraft.objects.filter(
        product=PRODUCT,
        period_type="weekly",
        period_start=period_start,
        status="sent",
    ).exists()


def _set_note_draft(note, extra_fields=None):
    """Reset a note to draft state, clearing approval audit.

    Used by both the PUT-edit path and the unapprove endpoints so the
    draft-state transition is never duplicated.

    *extra_fields* is an optional dict of {field_name: value} pairs to set
    on the note before saving (e.g. edited_notes, recommended_actions,
    notes_html, is_edited for the edit path).  The caller does NOT need to
    include status, approved_at, approved_by, or updated_at — this function
    handles those.
    """
    note.status = "draft"
    note.approved_at = None
    note.approved_by = None

    save_fields = ["status", "approved_at", "approved_by", "updated_at"]

    if extra_fields:
        for field, value in extra_fields.items():
            setattr(note, field, value)
            save_fields.append(field)

    note.save(update_fields=save_fields)


def _set_note_approved(note, user, now=None):
    """Mark a note as approved with audit fields.

    Used by both single-approve and approve-all so the approved-state
    transition is never duplicated.
    """
    if now is None:
        now = timezone.now()
    note.status = "approved"
    note.approved_at = now
    note.approved_by = user
    note.save(update_fields=["status", "approved_at", "approved_by", "updated_at"])


def _serialize_leasing_note(note):
    """Serialize a PortfolioLeasingNote for the dashboard JS.

    Compared to the maintenance serializer (_serialize_maintenance_note):
    - work_order_snapshot is omitted: leasing uses unit_snapshot instead.
    - validation_flags is omitted: leasing has no AI-rejection concept.
    - unit_snapshot, edited_notes, recommended_actions, is_edited are added
      (leasing-specific fields with no maintenance equivalent).
    """
    owners = list(
        note.portfolio.owners.filter(is_active=True)
        .exclude(email="")
        .exclude(email__isnull=True)
        .order_by("name")
        .values("pk", "name", "email")
    )

    display_note = note.approved_generated_note or note.generated_note
    word_count = len(display_note.split()) if display_note.strip() else 0

    property_count = note.portfolio.properties.filter(is_active=True).count()

    # Compute per-unit tone flags using the same text precedence as
    # dashboard_views.py:307-308:
    #   note_text   = edited_notes.get(uid) or unit_summaries.get(uid, "")
    #   action_text = recommended_actions.get(uid, "")
    snapshot = note.unit_snapshot or {}
    unit_summaries = (snapshot.get("ai_result") or {}).get("unit_summaries", {})
    edited_notes = note.edited_notes or {}
    recommended_actions = note.recommended_actions or {}
    tone_flags = {}
    for ctx in snapshot.get("unit_contexts", []):
        uid = str(ctx["unit_id"])
        note_text = edited_notes.get(uid) or unit_summaries.get(uid, "")
        action_text = recommended_actions.get(uid, "")
        flags = check_banned_phrases(note_text) + check_banned_phrases(action_text)
        if flags:
            tone_flags[uid] = flags

    return {
        "id": note.pk,
        "portfolio_id": note.portfolio.pk,
        "portfolio_name": note.portfolio.name,
        "property_count": property_count,
        "status": note.status,
        "generated_note": note.generated_note,
        "approved_generated_note": note.approved_generated_note,
        "display_note": display_note,
        "word_count": word_count,
        "notes_html": note.notes_html,
        "unit_snapshot": note.unit_snapshot,
        "edited_notes": note.edited_notes,
        "recommended_actions": note.recommended_actions,
        "is_edited": note.is_edited,
        "tone_flags": tone_flags,
        "owners": [
            {"id": o["pk"], "name": o["name"], "email": o["email"]}
            for o in owners
        ],
        "generated_at": note.generated_at.isoformat() if note.generated_at else None,
        "updated_at": note.updated_at.isoformat() if note.updated_at else None,
        "approved_at": note.approved_at.isoformat() if note.approved_at else None,
        "approved_by_name": (note.approved_by.get_full_name() or note.approved_by.username) if note.approved_by_id else None,
    }


# ---------------------------------------------------------------------------
# Leasing-notes endpoints (Layer 1)
# ---------------------------------------------------------------------------


@require_GET
def list_leasing_notes(request):
    """GET /api/reports/leasing-notes?week=YYYY-MM-DD
    or  ?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD"""
    err = _require_access(request)
    if err:
        return err

    resolved = _resolve_period(request)
    if not resolved:
        return JsonResponse([], safe=False)

    period_start, period_end, explicit = resolved

    notes = (
        _notes_for_period(period_start, period_end, explicit)
        .select_related("portfolio")
        .order_by("portfolio__name")
    )

    return JsonResponse([_serialize_leasing_note(n) for n in notes], safe=False)


@require_http_methods(["PUT", "DELETE"])
def leasing_note_detail(request, note_id):
    """PUT or DELETE /api/reports/leasing-notes/{id}"""
    err = _require_access(request)
    if err:
        return err

    try:
        note = PortfolioLeasingNote.objects.select_related("portfolio").get(pk=note_id)
    except PortfolioLeasingNote.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    if request.method == "DELETE":
        if note.status == "approved":
            return JsonResponse(
                {"error": "Unapprove before deleting"}, status=400
            )
        if note.edited_notes or note.recommended_actions:
            return JsonResponse(
                {"error": "This note has hand-written edits \u2014 clear them before deleting"},
                status=400,
            )
        note.delete()
        return JsonResponse({}, status=200)

    # PUT — discrete-field edit (per-unit AI note + recommended actions)
    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    if not isinstance(body, dict):
        return JsonResponse({"error": "Expected JSON object"}, status=400)

    edits = body.get("edits", {})
    actions = body.get("recommended_actions", {})

    if not isinstance(edits, dict):
        return JsonResponse({"error": "'edits' must be a dict"}, status=400)
    if not isinstance(actions, dict):
        return JsonResponse({"error": "'recommended_actions' must be a dict"}, status=400)

    # Build set of valid unit IDs from the frozen snapshot
    valid_unit_ids = set()
    for ctx in (note.unit_snapshot or {}).get("unit_contexts", []):
        valid_unit_ids.add(str(ctx["unit_id"]))

    # Validate all keys before mutating anything
    unmatched = []
    for uid in edits:
        if str(uid) not in valid_unit_ids:
            unmatched.append({"unit_id": uid, "field": "edits", "reason": "not found in unit_snapshot"})
    for uid in actions:
        if str(uid) not in valid_unit_ids:
            unmatched.append({"unit_id": uid, "field": "recommended_actions", "reason": "not found in unit_snapshot"})

    if unmatched:
        return JsonResponse(
            {"error": "Unmatched edits \u2014 nothing saved", "unmatched": unmatched},
            status=422,
        )

    # Merge into deep copies — empty string deletes the key
    merged_edits = copy.deepcopy(note.edited_notes or {})
    for uid, text in edits.items():
        uid = str(uid)
        if text:
            merged_edits[uid] = text
        else:
            merged_edits.pop(uid, None)

    merged_actions = copy.deepcopy(note.recommended_actions or {})
    for uid, text in actions.items():
        uid = str(uid)
        if text:
            merged_actions[uid] = text
        else:
            merged_actions.pop(uid, None)

    notes_html = render_leasing_notes_html_from_snapshot(
        note.unit_snapshot,
        edited_notes=merged_edits,
        recommended_actions=merged_actions,
    )

    _set_note_draft(note, extra_fields={
        "edited_notes": merged_edits,
        "recommended_actions": merged_actions,
        "notes_html": notes_html,
        "is_edited": True,
    })

    return JsonResponse(_serialize_leasing_note(note))


@require_POST
def approve_leasing_note(request, note_id):
    """POST /api/reports/leasing-notes/{id}/approve"""
    err = _require_access(request)
    if err:
        return err

    try:
        note = PortfolioLeasingNote.objects.select_related("portfolio").get(pk=note_id)
    except PortfolioLeasingNote.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    if not (note.notes_html and note.notes_html.strip()):
        return JsonResponse({
            "error": "Cannot approve: this note has no email content. Re-generate this portfolio.",
        }, status=422)

    _set_note_approved(note, request.user)

    return JsonResponse(_serialize_leasing_note(note))


@require_POST
def unapprove_leasing_note(request, note_id):
    """POST /api/reports/leasing-notes/{id}/unapprove"""
    err = _require_access(request)
    if err:
        return err

    try:
        note = PortfolioLeasingNote.objects.select_related("portfolio").get(pk=note_id)
    except PortfolioLeasingNote.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    if note.status != "approved":
        return JsonResponse({"error": "Note is not approved"}, status=400)

    if _week_has_sent_emails(note.period_start):
        return JsonResponse(
            {"error": "Emails have already been sent for this week \u2014 cannot unapprove."},
            status=409,
        )

    _set_note_draft(note)
    return JsonResponse(_serialize_leasing_note(note))


@require_POST
def generate_leasing_notes_api(request):
    """POST /api/reports/leasing-notes/generate — background generation.

    generate_portfolio_leasing_note (note_services.py) skips a note when
    status == "approved" OR approved_generated_note is non-empty OR
    is_edited is True. This differs from maintenance's wipe-and-regenerate:
    an edited DRAFT is also skipped, not just an approved note. Do not
    change that lock behaviour here.
    """
    err = _require_access(request)
    if err:
        return err

    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"ok": False, "error": "Invalid JSON"}, status=400)

    start_str = body.get("start_date", "")
    end_str = body.get("end_date", "")
    if not start_str or not end_str:
        return JsonResponse(
            {"ok": False, "error": "start_date and end_date required"}, status=400
        )

    try:
        period_start = date.fromisoformat(start_str)
        period_end = date.fromisoformat(end_str)
    except ValueError:
        return JsonResponse(
            {"ok": False, "error": "Invalid date format (YYYY-MM-DD)"}, status=400
        )

    is_dry_run = body.get("dry_run", False)
    want_snapshots = body.get("build_snapshots", True)

    cutoff = timezone.now() - timedelta(seconds=_LEASING_GEN_TTL)

    # Step 1 — expire abandoned runs (worker restart mid-run).
    with transaction.atomic():
        stale = (
            LeasingGenerationRun.objects
            .select_for_update()
            .filter(finished_at__isnull=True, started_at__lt=cutoff)
        )
        for run in stale:
            run.finished_at = timezone.now()
            run.error = f"Expired after {_LEASING_GEN_TTL}s (worker restart)"
            run.save(update_fields=["finished_at", "error"])
            logger.warning(
                "leasing_gen_lock_expired",
                extra={"run_id": run.pk, "started_at": run.started_at.isoformat()},
            )

    # Step 2 — fast, friendly check for a live run.
    if LeasingGenerationRun.objects.filter(
        finished_at__isnull=True, started_at__gte=cutoff,
    ).exists():
        return JsonResponse(
            {"ok": False, "error": "Generation already in progress"}, status=409,
        )

    from comms.services import get_portfolio_generation_scope
    from leasing.note_services import generate_portfolio_leasing_note

    portfolios = get_portfolio_generation_scope()

    portfolio_name = body.get("portfolio_name", "").strip()
    if portfolio_name:
        portfolios = portfolios.filter(name__icontains=portfolio_name)

    portfolios = list(portfolios)

    # Step 3 — create the run row. The partial unique constraint
    # (uniq_active_leasing_generation_run) is the real guard: at most one row
    # with finished_at NULL can exist. IntegrityError catches the race that
    # step 2's exists() check cannot.
    try:
        with transaction.atomic():
            gen_run = LeasingGenerationRun.objects.create(
                period_start=period_start,
                period_end=period_end,
                phase="snapshots" if want_snapshots else "notes",
                total=0 if want_snapshots else len(portfolios),
            )
    except IntegrityError:
        return JsonResponse(
            {"ok": False, "error": "Generation already in progress"}, status=409,
        )

    def _run():
        try:
            if want_snapshots:
                try:
                    from leasing.snapshot_services import build_leasing_snapshots
                    build_leasing_snapshots(
                        period_start, period_end,
                        dry_run=is_dry_run,
                    )
                except Exception as exc:
                    logger.exception("leasing_snapshot_phase_error")
                    gen_run.error = str(exc)
                    gen_run.save(update_fields=["error"])
                    return          # finally sets finished_at

            gen_run.phase = "notes"
            gen_run.done = 0
            gen_run.total = len(portfolios)
            gen_run.error = ""
            gen_run.save(update_fields=["phase", "done", "total", "error"])

            for portfolio in portfolios:
                try:
                    generate_portfolio_leasing_note(
                        portfolio, period_start, period_end,
                        dry_run=is_dry_run,
                    )
                except Exception:
                    logger.exception(
                        "leasing_gen_portfolio_error",
                        extra={"portfolio_name": portfolio.name},
                    )
                gen_run.done += 1
                gen_run.save(update_fields=["done"])

            gen_run.phase = "done"
            gen_run.save(update_fields=["phase"])
        except Exception:
            logger.exception("leasing_gen_background_error")
        finally:
            gen_run.finished_at = timezone.now()
            gen_run.save(update_fields=["finished_at"])

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()

    return JsonResponse({"ok": True})


@require_GET
def leasing_generation_progress(request):
    """GET /api/reports/leasing-notes/progress?week=YYYY-MM-DD
    or  ?start_date=YYYY-MM-DD&end_date=YYYY-MM-DD"""
    err = _require_access(request)
    if err:
        return err

    resolved = _resolve_period(request)
    if not resolved:
        return JsonResponse({"error": "period params required"}, status=400)

    period_start, period_end, explicit = resolved

    portfolio_name = request.GET.get("portfolio_name", "").strip()

    cutoff = timezone.now() - timedelta(seconds=_LEASING_GEN_TTL)

    latest_run = (
        LeasingGenerationRun.objects
        .filter(period_start=period_start, period_end=period_end)
        .order_by("-started_at")
        .first()
    )

    # Active run — report from the row.
    if latest_run and latest_run.finished_at is None and latest_run.started_at >= cutoff:
        return JsonResponse({
            "phase": latest_run.phase,
            "generated": latest_run.done,
            "total": latest_run.total,
            "running": True,
        })

    # Idle — always compute DB-derived counts (unchanged behaviour).
    from leasing.models import UnitLeasingSnapshot

    scope_qs = UnitLeasingSnapshot.objects.filter(
        period_start=period_start,
        period_end=period_end,
        unit__rentengine_status__in=["Available", "Waitlist"],
        unit__property__portfolio__is_active=True,
    )
    notes = _notes_for_period(period_start, period_end, explicit)

    if portfolio_name:
        scope_qs = scope_qs.filter(
            unit__property__portfolio__name__icontains=portfolio_name,
        )
        notes = notes.filter(portfolio__name__icontains=portfolio_name)

    total = scope_qs.values("unit__property__portfolio").distinct().count()
    generated = notes.count()

    payload = {"generated": generated, "total": total, "running": False}
    if latest_run and latest_run.finished_at is not None and latest_run.error:
        payload["error"] = latest_run.error
    return JsonResponse(payload)


@require_POST
def approve_all_leasing_notes(request):
    """POST /api/reports/leasing-notes/approve-all?week=YYYY-MM-DD"""
    err = _require_access(request)
    if err:
        return err

    period_start = _parse_week(request)
    if not period_start:
        return JsonResponse({"error": "week param required"}, status=400)

    notes = PortfolioLeasingNote.objects.filter(
        period_type="weekly",
        period_start=period_start,
        status="draft",
    )

    approved = 0
    skipped_empty = 0
    now = timezone.now()
    for note in notes:
        if not (note.notes_html and note.notes_html.strip()):
            skipped_empty += 1
            continue
        _set_note_approved(note, request.user, now=now)
        approved += 1

    return JsonResponse({"approved": approved, "skipped_empty": skipped_empty})


@require_POST
def unapprove_all_leasing_notes(request):
    """POST /api/reports/leasing-notes/unapprove-all?week=YYYY-MM-DD"""
    err = _require_access(request)
    if err:
        return err

    period_start = _parse_week(request)
    if not period_start:
        return JsonResponse({"error": "week param required"}, status=400)

    if _week_has_sent_emails(period_start):
        return JsonResponse(
            {"error": "Emails have already been sent for this week \u2014 cannot unapprove."},
            status=409,
        )

    notes = PortfolioLeasingNote.objects.filter(
        period_type="weekly",
        period_start=period_start,
        status="approved",
    )

    unapproved = 0
    for note in notes:
        _set_note_draft(note)
        unapproved += 1

    return JsonResponse({"unapproved": unapproved})


@require_POST
def delete_all_leasing_notes(request):
    """POST /api/reports/leasing-notes/delete-all?week=YYYY-MM-DD

    Unlike maintenance (which deletes all drafts unconditionally), leasing
    skips drafts whose recommended_actions or edited_notes is non-empty.
    Those are hand-written and cannot be regenerated.
    """
    err = _require_access(request)
    if err:
        return err

    period_start = _parse_week(request)
    if not period_start:
        return JsonResponse({"error": "week param required"}, status=400)

    qs = PortfolioLeasingNote.objects.filter(
        period_type="weekly",
        period_start=period_start,
        status="draft",
    )

    # Protect notes with hand-written content
    has_human_edits = 0
    deletable_pks = []
    for note in qs:
        if note.edited_notes or note.recommended_actions:
            has_human_edits += 1
        else:
            deletable_pks.append(note.pk)

    PortfolioLeasingNote.objects.filter(pk__in=deletable_pks).delete()

    return JsonResponse({"deleted": len(deletable_pks), "skipped_has_human_edits": has_human_edits})


# ---------------------------------------------------------------------------
# Owner-sends endpoints (Layer 2)
# ---------------------------------------------------------------------------


@require_GET
def list_leasing_recipients(request):
    """GET /api/reports/leasing-sends/recipients?week=YYYY-MM-DD"""
    err = _require_access(request)
    if err:
        return err

    period_start = _parse_week(request)
    if not period_start:
        return JsonResponse([], safe=False)

    period_end = period_start + timedelta(days=6)
    recipients = get_leasing_recipients_for_period(period_start, period_end, period_type="weekly")
    return JsonResponse(recipients, safe=False)


@require_GET
def preview_leasing_recipient(request, email):
    """GET /api/reports/leasing-sends/recipients/{email}/preview?week=YYYY-MM-DD"""
    err = _require_access(request)
    if err:
        return err

    period_start = _parse_week(request)
    if not period_start:
        return JsonResponse({"error": "week param required"}, status=400)

    period_end = period_start + timedelta(days=6)
    assembled = assemble_owner_leasing_email(email, period_start, period_end, period_type="weekly")
    if assembled is None:
        return JsonResponse({
            "owner_name": "",
            "body_html": "",
            "portfolios": [],
            "all_approved": False,
            "unit_count": 0,
        })
    return JsonResponse({
        "owner_name": assembled.get("owner_name", ""),
        "body_html": assembled.get("body_html", ""),
        "portfolios": assembled.get("portfolios", []),
        "all_approved": assembled.get("all_approved", False),
        "unit_count": assembled.get("unit_count", 0),
    })


@require_POST
def send_leasing_recipient(request, email):
    """POST /api/reports/leasing-sends/recipients/{email}/send?week=YYYY-MM-DD"""
    err = _require_access(request)
    if err:
        return err

    period_start = _parse_week(request)
    if not period_start:
        return JsonResponse({"error": "week param required"}, status=400)

    period_end = period_start + timedelta(days=6)
    norm_email = _normalize_email(email)

    # Parse optional request body (for resend flag)
    try:
        body = json.loads(request.body) if request.body else {}
    except json.JSONDecodeError:
        body = {}

    # Resend guard — block duplicate send unless explicitly confirmed
    existing_sent = EmailDraft.objects.filter(
        product=PRODUCT,
        recipient_email=norm_email,
        period_type="weekly",
        period_start=period_start,
        status="sent",
    ).first()

    if existing_sent and not body.get("resend"):
        return JsonResponse({
            "ok": False,
            "error": "Already sent to this recipient for this week",
            "sent_at": existing_sent.sent_at.isoformat() if existing_sent.sent_at else None,
            "already_sent": True,
        }, status=409)

    if existing_sent and body.get("resend"):
        logger.warning(
            "leasing_resend_superseding",
            extra={
                "recipient_email": norm_email,
                "prior_sent_at": (
                    existing_sent.sent_at.isoformat() if existing_sent.sent_at else None
                ),
                "prior_sent_by": (
                    (existing_sent.sent_by.get_full_name() or existing_sent.sent_by.username)
                    if existing_sent.sent_by_id else None
                ),
                "period_start": str(period_start),
            },
        )

    assembled = assemble_owner_leasing_email(norm_email, period_start, period_end, period_type="weekly")

    if assembled is None:
        return JsonResponse({
            "ok": False,
            "error": "No content to send",
        }, status=400)

    if not assembled["all_approved"]:
        gating = [
            p["name"] for p in assembled["portfolios"]
            if p["status"] != "approved"
        ]
        return JsonResponse({
            "ok": False,
            "error": "Not all portfolios are approved",
            "gating_portfolios": gating,
        }, status=400)

    if not assembled["body_html"]:
        return JsonResponse({
            "ok": False,
            "error": "No content to send",
        }, status=400)

    from core.models import Owner

    rep_owner = Owner.objects.filter(
        is_active=True,
        email__iexact=norm_email,
    ).order_by("pk").first()

    if not rep_owner:
        return JsonResponse({
            "ok": False,
            "error": f"No active owner found for {norm_email}",
        }, status=400)

    period_label = _format_period_label("weekly", period_start, period_end)
    subject = f"Weekly Leasing Update — {period_label}"

    draft, _ = EmailDraft.objects.update_or_create(
        product=PRODUCT,
        recipient_email=norm_email,
        period_type="weekly",
        period_start=period_start,
        defaults={
            "owner": rep_owner,
            "subject": subject,
            "body_html": assembled["body_html"],
            "generated_note": "",
            "period_end": period_end,
            "status": "approved",
            "sent_at": None,
            "sent_by": None,
        },
    )

    try:
        result = send_draft(draft, request.user)
        return JsonResponse({
            "ok": True,
            "message": "Email sent.",
            "recipient": norm_email,
            "draft_id": draft.pk,
            "sendgrid_status": result.get("sendgrid_status"),
        })
    except (PermissionError, ValueError) as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    except Exception as exc:
        logger.exception(
            "leasing_send_failed",
            extra={"email": norm_email},
        )
        return JsonResponse(
            {"ok": False, "message": f"Send failed: {exc}"}, status=500
        )


@require_POST
def test_send_leasing_recipient(request, email):
    """POST /api/reports/leasing-sends/recipients/{email}/test-send?week=YYYY-MM-DD"""
    err = _require_access(request)
    if err:
        return err

    period_start = _parse_week(request)
    if not period_start:
        return JsonResponse({"error": "week param required"}, status=400)

    period_end = period_start + timedelta(days=6)
    norm_email = _normalize_email(email)

    try:
        body = json.loads(request.body) if request.body else {}
    except json.JSONDecodeError:
        body = {}

    test_to = body.get("to", "").strip() or request.user.email

    assembled = assemble_owner_leasing_email(norm_email, period_start, period_end, period_type="weekly")

    if assembled is None or not assembled["body_html"]:
        return JsonResponse({
            "ok": False,
            "error": "No content to preview",
        }, status=400)

    import sendgrid as sg_module
    from sendgrid.helpers.mail import Mail

    period_label = _format_period_label("weekly", period_start, period_end)
    subject = f"[TEST] Weekly Leasing Update — {period_label}"

    message = Mail(
        from_email=settings.COMMS_FROM_EMAIL,
        to_emails=test_to,
        subject=subject,
        html_content=assembled["body_html"],
    )

    sg_client = sg_module.SendGridAPIClient(settings.SENDGRID_API_KEY)
    try:
        response = sg_client.send(message)
    except Exception as exc:
        logger.exception(
            "leasing_test_send_failed",
            extra={"email": norm_email, "test_to": test_to},
        )
        return JsonResponse(
            {"ok": False, "message": f"Test send failed: {exc}"}, status=500
        )

    status_code = response.status_code
    if status_code < 200 or status_code >= 300:
        return JsonResponse(
            {"ok": False, "message": f"SendGrid returned {status_code}"}, status=500
        )

    logger.info(
        "leasing_test_send_ok",
        extra={
            "email": norm_email,
            "test_to": test_to,
            "sendgrid_status": status_code,
        },
    )

    return JsonResponse({
        "ok": True,
        "message": f"Test email sent to {test_to}",
        "sendgrid_status": status_code,
    })


@require_POST
def send_all_leasing_ready(request):
    """POST /api/reports/leasing-sends/send-all?week=YYYY-MM-DD"""
    err = _require_access(request)
    if err:
        return err

    period_start = _parse_week(request)
    if not period_start:
        return JsonResponse({"error": "week param required"}, status=400)

    period_end = period_start + timedelta(days=6)

    recipients = get_leasing_recipients_for_period(period_start, period_end, period_type="weekly")

    sent = 0
    failed = 0
    skipped = 0

    for recip in recipients:
        if recip["is_sent"]:
            skipped += 1
            continue
        if not recip["all_approved"]:
            skipped += 1
            continue

        norm_email = recip["recipient_email"]

        try:
            assembled = assemble_owner_leasing_email(
                norm_email, period_start, period_end, period_type="weekly"
            )

            if assembled is None or not assembled["body_html"]:
                skipped += 1
                continue

            from core.models import Owner

            rep_owner = Owner.objects.filter(pk=recip["owner_id"]).first()

            if not rep_owner:
                skipped += 1
                continue

            period_label = _format_period_label("weekly", period_start, period_end)
            subject = f"Weekly Leasing Update — {period_label}"

            draft, _ = EmailDraft.objects.update_or_create(
                product=PRODUCT,
                recipient_email=norm_email,
                period_type="weekly",
                period_start=period_start,
                defaults={
                    "owner": rep_owner,
                    "subject": subject,
                    "body_html": assembled["body_html"],
                    "generated_note": "",
                    "period_end": period_end,
                    "status": "approved",
                    "sent_at": None,
                    "sent_by": None,
                },
            )

            send_draft(draft, request.user)
            sent += 1

        except Exception:
            logger.exception(
                "leasing_send_all_failed",
                extra={"email": norm_email},
            )
            failed += 1

    return JsonResponse({"sent": sent, "failed": failed, "skipped": skipped})


# ---------------------------------------------------------------------------
# Unit-level notes + prior-weeks endpoints
# ---------------------------------------------------------------------------


def _serialize_unit_note(un):
    """Serialize a UnitNote for JSON responses."""
    return {
        "id": un.pk,
        "body": un.body,
        "author_name": (
            (un.author.get_full_name() or un.author.username)
            if un.author_id else None
        ),
        "is_pinned": un.is_pinned,
        "include_in_owner_email": un.include_in_owner_email,
        "created_at": un.created_at.isoformat() if un.created_at else None,
    }


@require_GET
def prior_weeks(request, note_id):
    """GET /api/reports/leasing-notes/{id}/prior-weeks"""
    err = _require_access(request)
    if err:
        return err

    try:
        note = PortfolioLeasingNote.objects.get(pk=note_id)
    except PortfolioLeasingNote.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    data = get_prior_unit_notes(note.portfolio_id, note.period_start)
    return JsonResponse(data, safe=False)


@require_http_methods(["GET", "POST"])
def unit_notes(request, note_id):
    """GET or POST /api/reports/leasing-notes/{id}/unit-notes

    GET returns non-archived UnitNote rows for every unit in this note's
    snapshot, bucketed into pinned and unpinned (mutually exclusive).

    Response shape: {"<unit_id>": {"pinned": [...], "notes": [...]}}.
    Only units that have at least one note appear as keys — a unit with
    no notes is absent from the response entirely, not present with
    empty arrays.

    POST creates a new UnitNote for a unit in this note's snapshot.
    """
    err = _require_access(request)
    if err:
        return err

    try:
        note = PortfolioLeasingNote.objects.get(pk=note_id)
    except PortfolioLeasingNote.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    snapshot = note.unit_snapshot or {}
    unit_contexts = snapshot.get("unit_contexts", [])
    snapshot_unit_ids = {ctx["unit_id"] for ctx in unit_contexts}

    if request.method == "GET":
        # Fetch non-archived notes for every unit in the snapshot.
        # Bucketing mirrors dashboard_views.py:294-301 exactly:
        #   if un.is_pinned:
        #       pinned_notes_by_unit.setdefault(un.unit_id, []).append(un)
        #   else:
        #       unit_notes_map.setdefault(un.unit_id, []).append(un)
        # Pinned and unpinned are MUTUALLY EXCLUSIVE.
        result = {}
        if snapshot_unit_ids:
            for un in UnitNote.objects.filter(
                unit_id__in=snapshot_unit_ids,
                archived_at__isnull=True,
            ).select_related("author"):
                uid = str(un.unit_id)
                bucket = result.setdefault(uid, {"pinned": [], "notes": []})
                if un.is_pinned:
                    bucket["pinned"].append(_serialize_unit_note(un))
                else:
                    bucket["notes"].append(_serialize_unit_note(un))

        return JsonResponse(result)

    # POST — add a new note
    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    unit_id = body.get("unit_id")
    note_body = (body.get("body") or "").strip()

    if not note_body:
        return JsonResponse({"error": "body is required"}, status=400)

    # Membership check — port of dashboard_views.py:765-776:
    #   snapshot_unit_ids = {
    #       ctx["unit_id"]
    #       for ctx in (pln.unit_snapshot or {}).get("unit_contexts", [])
    #   }
    #   ...
    #   if unit_id_int not in snapshot_unit_ids:
    #       return HttpResponseForbidden("Unit does not belong to this note.")
    try:
        unit_id_int = int(unit_id)
    except (ValueError, TypeError):
        return JsonResponse({"error": "Invalid unit_id"}, status=400)

    if unit_id_int not in snapshot_unit_ids:
        return JsonResponse(
            {"error": "Unit does not belong to this note"}, status=403
        )

    un = UnitNote.objects.create(
        unit_id=unit_id_int,
        author=request.user,
        body=note_body,
        is_pinned=bool(body.get("is_pinned")),
    )
    return JsonResponse(_serialize_unit_note(un), status=201)


@require_POST
def unit_note_pin_api(request, note_id):
    """POST /api/reports/leasing-unit-notes/{note_id}/pin — toggle is_pinned."""
    err = _require_access(request)
    if err:
        return err

    try:
        un = UnitNote.objects.select_related("author").get(pk=note_id)
    except UnitNote.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    un.is_pinned = not un.is_pinned
    un.save(update_fields=["is_pinned"])
    return JsonResponse(_serialize_unit_note(un))


@require_POST
def unit_note_toggle_include_api(request, note_id):
    """POST /api/reports/leasing-unit-notes/{note_id}/toggle-include."""
    err = _require_access(request)
    if err:
        return err

    try:
        un = UnitNote.objects.select_related("author").get(pk=note_id)
    except UnitNote.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    un.include_in_owner_email = not un.include_in_owner_email
    un.save(update_fields=["include_in_owner_email"])
    return JsonResponse(_serialize_unit_note(un))


@require_POST
def unit_note_archive_api(request, note_id):
    """POST /api/reports/leasing-unit-notes/{note_id}/archive — soft delete."""
    err = _require_access(request)
    if err:
        return err

    try:
        un = UnitNote.objects.select_related("author").get(pk=note_id)
    except UnitNote.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    un.archived_at = timezone.now()
    un.save(update_fields=["archived_at"])
    return JsonResponse(_serialize_unit_note(un))
