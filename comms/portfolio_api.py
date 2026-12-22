"""
Portfolio-grain monthly notes API + owner-grain send API.

All new paths — existing /api/reports/owner-notes/ endpoints are untouched.

Portfolio authoring (PortfolioMonthlyNote):
    GET    /api/reports/portfolio-notes?month=YYYY-MM
    PUT    /api/reports/portfolio-notes/{id}
    POST   /api/reports/portfolio-notes/{id}/approve
    POST   /api/reports/portfolio-notes/generate
    POST   /api/reports/portfolio-notes/approve-all
    DELETE /api/reports/portfolio-notes/{id}
    DELETE /api/reports/portfolio-notes/delete-all

Owner-grain send (assembled from PortfolioMonthlyNote):
    GET  /api/reports/owner-sends/recipients?month=YYYY-MM
    GET  /api/reports/owner-sends/recipients/{email}/preview
    POST /api/reports/owner-sends/recipients/{email}/send
    POST /api/reports/owner-sends/recipients/{email}/test-send
    POST /api/reports/owner-sends/send-all
"""

import json
import logging
import threading
import time

from django.conf import settings
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from .models import EmailDraft, PortfolioMonthlyNote
from .services import (
    _normalize_email,
    _format_period_label,
    _render_owner_notes_html,
    assemble_owner_email,
    generate_portfolio_notes,
    get_portfolio_generation_scope,
    get_recipients_for_period,
    send_draft,
    _portfolio_gen_lock,
    _portfolio_gen_started_at,
    _PORTFOLIO_GEN_TTL,
)

logger = logging.getLogger(__name__)

PRODUCT = "monthly_owner_notes"


def _require_access(request):
    """Check login and role access. Returns JsonResponse on failure, None on success."""
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Authentication required"}, status=401)
    if not request.user.can_access(PRODUCT):
        return JsonResponse({"error": "Forbidden"}, status=403)
    return None


def _parse_month(request):
    """Extract year/month from ?month=YYYY-MM query param. Returns (year, month) or None."""
    month_str = request.GET.get("month", "")
    if not month_str or len(month_str) < 7:
        return None
    try:
        parts = month_str.split("-")
        return int(parts[0]), int(parts[1])
    except (ValueError, IndexError):
        return None


def _period_from_month(year, month):
    """Return (period_start, period_end) for a YYYY-MM pair."""
    import calendar
    from datetime import date

    _, last_day = calendar.monthrange(year, month)
    return date(year, month, 1), date(year, month, last_day)


def _serialize_portfolio_note(note):
    """Serialize a PortfolioMonthlyNote for the dashboard JS."""
    # Get owners who receive this portfolio
    owners = list(
        note.portfolio.owners.filter(is_active=True)
        .exclude(email="")
        .exclude(email__isnull=True)
        .order_by("name")
        .values("pk", "name", "email")
    )

    # Statement data — period-matched, not "latest"
    from accounting.selectors import get_statement_for_period, format_statement_financials

    statement_period = None
    total_income = None
    total_expenses = None
    total_distribution = None
    ending_balance = None
    statement_error = None

    try:
        stmt = get_statement_for_period(note.portfolio, note.period_start, note.period_end)
        if stmt:
            fin = format_statement_financials(stmt)
            statement_period = fin["statement_period"]
            total_income = float(fin["total_income"])
            total_expenses = float(fin["total_expenses"])
            total_distribution = float(fin["total_distribution"])
            ending_balance = float(fin["ending_balance"])
    except ValueError as exc:
        statement_error = str(exc)

    # Use approved_generated_note if set, else generated_note
    display_note = note.approved_generated_note or note.generated_note
    word_count = len(display_note.split()) if display_note.strip() else 0

    # Property count for this portfolio
    property_count = note.portfolio.properties.filter(is_active=True).count()

    # Rendered preview: same renderer the email uses
    preview_html = _render_owner_notes_html(display_note)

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
        "preview_html": preview_html,
        "financials_html": note.financials_html,
        "notes_html": note.notes_html,
        "statement_period": statement_period,
        "total_income": total_income,
        "total_expenses": total_expenses,
        "total_distribution": total_distribution,
        "ending_balance": ending_balance,
        "statement_error": statement_error,
        "owners": [
            {"id": o["pk"], "name": o["name"], "email": o["email"]}
            for o in owners
        ],
        "validation_flags": note.validation_flags or {},
        "generated_at": note.generated_at.isoformat() if note.generated_at else None,
        "updated_at": note.updated_at.isoformat() if note.updated_at else None,
    }


# ---------------------------------------------------------------------------
# Portfolio-notes endpoints
# ---------------------------------------------------------------------------


@require_GET
def statement_readiness_api(request):
    """GET /api/reports/portfolio-notes/statement-readiness?month=YYYY-MM

    Pre-generate check: how many active portfolios have a posted statement?
    """
    err = _require_access(request)
    if err:
        return err

    parsed = _parse_month(request)
    if not parsed:
        return JsonResponse({"error": "month param required"}, status=400)

    year, month = parsed
    period_start, period_end = _period_from_month(year, month)

    from accounting.selectors import statement_readiness

    portfolios = list(get_portfolio_generation_scope())
    data = statement_readiness(portfolios, period_start, period_end)

    # Format last_synced_at to ET string
    import zoneinfo

    last_synced = data["last_synced_at"]
    if last_synced:
        et = zoneinfo.ZoneInfo("America/New_York")
        last_synced = last_synced.astimezone(et).strftime("%b %d, %Y %I:%M %p ET")

    return JsonResponse({
        "total_portfolios": data["total_portfolios"],
        "with_statement": data["with_statement"],
        "missing": data["missing"],
        "duplicates": data["duplicates"],
        "last_synced_at": last_synced,
    })


@require_GET
def list_portfolio_notes(request):
    """GET /api/reports/portfolio-notes?month=YYYY-MM"""
    err = _require_access(request)
    if err:
        return err

    parsed = _parse_month(request)
    if not parsed:
        return JsonResponse([], safe=False)

    year, month = parsed
    period_start, _ = _period_from_month(year, month)

    notes = (
        PortfolioMonthlyNote.objects.filter(
            period_type="monthly",
            period_start=period_start,
            portfolio__is_active=True,
        )
        .select_related("portfolio")
        .order_by("portfolio__name")
    )

    return JsonResponse([_serialize_portfolio_note(n) for n in notes], safe=False)


@require_http_methods(["PUT", "DELETE"])
def portfolio_note_detail(request, note_id):
    """PUT or DELETE /api/reports/portfolio-notes/{id}"""
    err = _require_access(request)
    if err:
        return err

    try:
        note = PortfolioMonthlyNote.objects.select_related("portfolio").get(pk=note_id)
    except PortfolioMonthlyNote.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    if request.method == "DELETE":
        if note.status == "approved":
            return JsonResponse(
                {"error": "Unapprove before deleting"}, status=400
            )
        note.delete()
        return JsonResponse({}, status=200)

    # PUT — update the note text
    # approved_generated_note = "admin genuinely edited the text".
    # notes_html is NEVER overwritten here; the structured render from
    # generation stays intact.  Flattening happens on-the-fly at send
    # time only when approved_generated_note is non-empty.
    try:
        body = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    new_note = body.get("generated_note", "")

    def _norm(s):
        return (s or "").replace("\r\n", "\n").replace("\r", "\n").strip()

    if _norm(new_note) == _norm(note.generated_note):
        # No real change / reverted to original — clear any override.
        # Do NOT touch notes_html; the structured render stays intact.
        if note.approved_generated_note:
            note.approved_generated_note = ""
            note.save(update_fields=["approved_generated_note", "updated_at"])
    else:
        # Genuine edit — store as override only. Do NOT overwrite notes_html.
        note.approved_generated_note = new_note
        note.save(update_fields=["approved_generated_note", "updated_at"])

    return JsonResponse(_serialize_portfolio_note(note))


@require_POST
def approve_portfolio_note(request, note_id):
    """POST /api/reports/portfolio-notes/{id}/approve"""
    err = _require_access(request)
    if err:
        return err

    try:
        note = PortfolioMonthlyNote.objects.select_related("portfolio").get(pk=note_id)
    except PortfolioMonthlyNote.DoesNotExist:
        return JsonResponse({"error": "Not found"}, status=404)

    if (note.validation_flags or {}).get("rejected"):
        return JsonResponse(
            {"error": "Cannot approve a rejected note — regenerate first."},
            status=400,
        )

    if not note.approved_generated_note:
        note.approved_generated_note = note.generated_note
    note.status = "approved"
    note.save(update_fields=["status", "approved_generated_note", "updated_at"])

    return JsonResponse(_serialize_portfolio_note(note))


@require_POST
def generate_portfolio_notes_api(request):
    """POST /api/reports/portfolio-notes/generate — background generation."""
    import comms.services as svc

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

    from datetime import date

    try:
        period_start = date.fromisoformat(start_str)
        period_end = date.fromisoformat(end_str)
    except ValueError:
        return JsonResponse(
            {"ok": False, "error": "Invalid date format (YYYY-MM-DD)"}, status=400
        )

    is_dry_run = body.get("dry_run", False)

    # Concurrency guard with TTL auto-expiry
    with svc._portfolio_gen_lock:
        if svc._portfolio_gen_started_at is not None:
            elapsed = time.monotonic() - svc._portfolio_gen_started_at
            if elapsed < svc._PORTFOLIO_GEN_TTL:
                return JsonResponse(
                    {"ok": False, "error": "Generation already in progress"}, status=409
                )
            logger.warning(
                "comms_portfolio_gen_lock_expired",
                extra={"elapsed_seconds": round(elapsed)},
            )
        svc._portfolio_gen_started_at = time.monotonic()

    # Build portfolio queryset (shared scope with the progress endpoint)
    portfolios = get_portfolio_generation_scope()

    portfolio_name = body.get("portfolio_name", "").strip()
    if portfolio_name:
        portfolios = portfolios.filter(name__icontains=portfolio_name)

    def _run():
        try:
            generate_portfolio_notes(
                portfolios,
                period_start,
                period_end,
                dry_run=is_dry_run,
            )
        except Exception:
            logger.exception("comms_portfolio_gen_background_error")
        finally:
            svc._portfolio_gen_started_at = None

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()

    return JsonResponse({"ok": True})


@require_GET
def generation_progress(request):
    """GET /api/reports/portfolio-notes/progress?month=YYYY-MM

    Lightweight poll endpoint — derives progress from committed DB rows.
    Works across gunicorn workers (no in-process state).
    """
    import comms.services as svc

    err = _require_access(request)
    if err:
        return err

    parsed = _parse_month(request)
    if not parsed:
        return JsonResponse({"error": "month param required"}, status=400)

    year, month = parsed
    period_start, _ = _period_from_month(year, month)

    total = get_portfolio_generation_scope().count()
    generated = PortfolioMonthlyNote.objects.filter(
        period_type="monthly",
        period_start=period_start,
        portfolio__is_active=True,
    ).count()

    # "running" check: is the in-process lock held and not expired?
    # Best-effort — only accurate on the worker that owns the lock,
    # but false-positive (running=True when done) just means one extra
    # poll cycle before the JS notices generated==total and stops.
    with svc._portfolio_gen_lock:
        running = (
            svc._portfolio_gen_started_at is not None
            and (time.monotonic() - svc._portfolio_gen_started_at) < svc._PORTFOLIO_GEN_TTL
        )

    return JsonResponse({
        "generated": generated,
        "total": total,
        "running": running,
    })


@require_POST
def approve_all_portfolio_notes(request):
    """POST /api/reports/portfolio-notes/approve-all?month=YYYY-MM"""
    err = _require_access(request)
    if err:
        return err

    parsed = _parse_month(request)
    if not parsed:
        return JsonResponse({"error": "month param required"}, status=400)

    year, month = parsed
    period_start, _ = _period_from_month(year, month)

    notes = PortfolioMonthlyNote.objects.filter(
        period_type="monthly",
        period_start=period_start,
        status="draft",
    )

    # Snapshot approved_generated_note for each; skip rejected notes
    count = 0
    rejected_skipped = 0
    for note in notes:
        if (note.validation_flags or {}).get("rejected"):
            rejected_skipped += 1
            continue
        if not note.approved_generated_note:
            note.approved_generated_note = note.generated_note
        note.status = "approved"
        note.save(update_fields=["status", "approved_generated_note", "updated_at"])
        count += 1

    return JsonResponse({"approved": count, "rejected_skipped": rejected_skipped})


@require_POST
def delete_all_portfolio_notes(request):
    """DELETE /api/reports/portfolio-notes/delete-all?month=YYYY-MM"""
    err = _require_access(request)
    if err:
        return err

    parsed = _parse_month(request)
    if not parsed:
        return JsonResponse({"error": "month param required"}, status=400)

    year, month = parsed
    period_start, _ = _period_from_month(year, month)

    qs = PortfolioMonthlyNote.objects.filter(
        period_type="monthly",
        period_start=period_start,
        status="draft",
    )

    count = qs.count()
    qs.delete()

    return JsonResponse({"deleted": count})


# ---------------------------------------------------------------------------
# Owner-sends endpoints
# ---------------------------------------------------------------------------


@require_GET
def list_recipients(request):
    """GET /api/reports/owner-sends/recipients?month=YYYY-MM"""
    err = _require_access(request)
    if err:
        return err

    parsed = _parse_month(request)
    if not parsed:
        return JsonResponse([], safe=False)

    year, month = parsed
    period_start, _ = _period_from_month(year, month)

    recipients = get_recipients_for_period(period_start, period_type="monthly")
    return JsonResponse(recipients, safe=False)


@require_GET
def preview_recipient(request, email):
    """GET /api/reports/owner-sends/recipients/{email}/preview"""
    err = _require_access(request)
    if err:
        return err

    parsed = _parse_month(request)
    if not parsed:
        return JsonResponse({"error": "month param required"}, status=400)

    year, month = parsed
    period_start, _ = _period_from_month(year, month)

    assembled = assemble_owner_email(email, period_start, period_type="monthly")
    return JsonResponse(assembled)


@require_POST
def send_recipient(request, email):
    """POST /api/reports/owner-sends/recipients/{email}/send — real send."""
    err = _require_access(request)
    if err:
        return err

    parsed = _parse_month(request)
    if not parsed:
        return JsonResponse({"error": "month param required"}, status=400)

    year, month = parsed
    period_start, period_end = _period_from_month(year, month)

    norm_email = _normalize_email(email)

    # Assemble the email
    assembled = assemble_owner_email(norm_email, period_start, period_type="monthly")

    if assembled.get("missing_statements"):
        return JsonResponse({
            "ok": False,
            "error": "Missing statements — run Sync",
            "missing_statements": assembled["missing_statements"],
        }, status=400)

    if assembled.get("duplicate_statements"):
        return JsonResponse({
            "ok": False,
            "error": "Duplicate statements — fix in Rentvine",
            "duplicate_statements": assembled["duplicate_statements"],
        }, status=400)

    if not assembled["all_approved"]:
        gating = [
            p["name"] for p in assembled["portfolios"]
            if p["status"] != "approved" or p.get("notes_missing")
        ]
        return JsonResponse({
            "ok": False,
            "error": "Not all portfolios are approved",
            "gating_portfolios": gating,
        }, status=400)

    if not assembled["financials_html"] and not assembled["notes_html"]:
        return JsonResponse({
            "ok": False,
            "error": "No content to send",
        }, status=400)

    # Upsert EmailDraft as the send/audit record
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

    period_label = _format_period_label("monthly", period_start, period_end)
    subject = f"Monthly Owner Update — {period_label}"

    body_html = json.dumps({
        "financials_html": assembled["financials_html"],
        "notes_html": assembled["notes_html"],
    })

    draft, _ = EmailDraft.objects.update_or_create(
        product=PRODUCT,
        recipient_email=norm_email,
        period_type="monthly",
        period_start=period_start,
        defaults={
            "owner": rep_owner,
            "subject": subject,
            "body_html": body_html,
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
            "comms_owner_send_failed",
            extra={"email": norm_email},
        )
        return JsonResponse(
            {"ok": False, "message": f"Send failed: {exc}"}, status=500
        )


@require_POST
def test_send_recipient(request, email):
    """POST /api/reports/owner-sends/recipients/{email}/test-send — transient test."""
    err = _require_access(request)
    if err:
        return err

    parsed = _parse_month(request)
    if not parsed:
        return JsonResponse({"error": "month param required"}, status=400)

    year, month = parsed
    period_start, period_end = _period_from_month(year, month)

    norm_email = _normalize_email(email)

    # Optional override recipient
    try:
        body = json.loads(request.body) if request.body else {}
    except json.JSONDecodeError:
        body = {}

    test_to = body.get("to", "").strip() or request.user.email

    # Assemble transiently
    assembled = assemble_owner_email(norm_email, period_start, period_type="monthly")

    if not assembled["financials_html"] and not assembled["notes_html"]:
        return JsonResponse({
            "ok": False,
            "error": "No content to preview",
        }, status=400)

    # Build a transient Mail object — NO EmailDraft, NO CC, [TEST] subject
    import sendgrid as sg_module
    from sendgrid.helpers.mail import Mail

    period_label = _format_period_label("monthly", period_start, period_end)
    subject = f"[TEST] Monthly Owner Update — {period_label}"

    template_id = getattr(settings, "COMMS_SENDGRID_MONTHLY_TEMPLATE_ID", "")

    message = Mail(
        from_email=settings.COMMS_FROM_EMAIL,
        to_emails=test_to,
        subject=subject,
    )
    message.template_id = template_id
    message.dynamic_template_data = {
        "owner_name": assembled["owner_name"],
        "financials_html": assembled["financials_html"],
        "notes_html": assembled["notes_html"],
    }

    sg_client = sg_module.SendGridAPIClient(settings.SENDGRID_API_KEY)
    try:
        response = sg_client.send(message)
    except Exception as exc:
        logger.exception(
            "comms_test_send_failed",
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
        "comms_test_send_ok",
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
def send_all_ready(request):
    """POST /api/reports/owner-sends/send-all?month=YYYY-MM — send all ready recipients."""
    err = _require_access(request)
    if err:
        return err

    parsed = _parse_month(request)
    if not parsed:
        return JsonResponse({"error": "month param required"}, status=400)

    year, month = parsed
    period_start, period_end = _period_from_month(year, month)

    recipients = get_recipients_for_period(period_start, period_type="monthly")

    sent = 0
    failed = 0
    skipped = 0
    blocked = []

    for recip in recipients:
        if recip["is_sent"]:
            skipped += 1
            continue
        if not recip["all_approved"]:
            skipped += 1
            continue

        norm_email = recip["recipient_email"]

        try:
            assembled = assemble_owner_email(norm_email, period_start, period_type="monthly")

            # Block (not fail) if statements are missing or duplicated
            block_reasons = []
            if assembled.get("missing_statements"):
                block_reasons.append(
                    f"missing statements: {', '.join(assembled['missing_statements'])}"
                )
            if assembled.get("duplicate_statements"):
                block_reasons.append(
                    f"duplicate statements: {', '.join(assembled['duplicate_statements'])}"
                )
            if block_reasons:
                blocked.append({"email": norm_email, "reasons": block_reasons})
                continue

            if not assembled["financials_html"] and not assembled["notes_html"]:
                skipped += 1
                continue

            from core.models import Owner

            rep_owner = Owner.objects.filter(
                is_active=True,
                email__iexact=norm_email,
            ).order_by("pk").first()

            if not rep_owner:
                skipped += 1
                continue

            period_label = _format_period_label("monthly", period_start, period_end)
            subject = f"Monthly Owner Update — {period_label}"

            body_html = json.dumps({
                "financials_html": assembled["financials_html"],
                "notes_html": assembled["notes_html"],
            })

            draft, _ = EmailDraft.objects.update_or_create(
                product=PRODUCT,
                recipient_email=norm_email,
                period_type="monthly",
                period_start=period_start,
                defaults={
                    "owner": rep_owner,
                    "subject": subject,
                    "body_html": body_html,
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
                "comms_send_all_ready_failed",
                extra={"email": norm_email},
            )
            failed += 1

    return JsonResponse({
        "sent": sent, "failed": failed, "skipped": skipped, "blocked": blocked,
    })
