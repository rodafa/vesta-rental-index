"""
Shared leasing email assembly logic (Layer 2).

Used by both the management command and the dashboard views.
Does NOT send — only assembles EmailDraft rows.
"""

import logging

from django.utils import timezone

from comms.models import EmailDraft
from comms.services import (
    _format_period_label,
    _normalize_email,
    _owner_greeting_name,
    assemble_owner_leasing_email,
)
from core.models import Owner
from leasing.models import PortfolioLeasingNote

logger = logging.getLogger(__name__)


def get_leasing_recipient_emails(period_start, period_end, period_type="weekly"):
    """
    Return the deduplicated set of normalized owner emails that have
    at least one PortfolioLeasingNote for this period.
    """
    note_portfolio_pks = set(
        PortfolioLeasingNote.objects.filter(
            period_type=period_type,
            period_start=period_start,
        ).values_list("portfolio_id", flat=True)
    )
    if not note_portfolio_pks:
        return set()

    emails = (
        Owner.objects.filter(
            is_active=True,
            portfolios__pk__in=note_portfolio_pks,
        )
        .exclude(email="")
        .exclude(email__isnull=True)
        .values_list("email", flat=True)
    )
    return {_normalize_email(e) for e in emails if _normalize_email(e)}


def get_leasing_recipients_for_period(period_start, period_end, period_type="weekly"):
    """
    List all distinct recipient emails for a leasing period, with readiness info.

    Fork of get_maintenance_recipients_for_period() — queries PortfolioLeasingNote
    and checks EmailDraft with product="leasing".

    period_end is accepted for signature symmetry with
    get_leasing_recipient_emails and is NOT used as a filter — notes are
    unique per (portfolio, period_type, period_start). Maintenance filters
    on period_start alone for the same reason.

    Returns list of dicts (same shape as get_maintenance_recipients_for_period):
        [{
            "recipient_email": str,
            "owner_name": str,
            "owner_id": int,
            "owner_names": [str, ...],
            "portfolio_count": int,
            "portfolios": [{"id": int, "name": str, "status": str}, ...],
            "all_approved": bool,
            "is_sent": bool,
        }, ...]
    """
    from core.models import Portfolio

    owners = Owner.objects.filter(
        is_active=True,
    ).exclude(
        email=""
    ).exclude(
        email__isnull=True
    ).prefetch_related("portfolios")

    email_groups = {}
    for owner in owners:
        email = _normalize_email(owner.email)
        if not email:
            continue
        email_groups.setdefault(email, []).append(owner)

    recipients = []
    for norm_email, group_owners in sorted(email_groups.items()):
        portfolio_pks = set()
        for owner in group_owners:
            for pk in owner.portfolios.values_list("pk", flat=True):
                portfolio_pks.add(pk)

        if not portfolio_pks:
            continue

        rep_owner = min(group_owners, key=lambda o: o.pk)
        owner_name = _owner_greeting_name(rep_owner)

        portfolios = Portfolio.objects.filter(
            pk__in=portfolio_pks, is_active=True,
        ).order_by("name")
        portfolio_info = []
        all_approved = True
        has_any_note = False

        for portfolio in portfolios:
            note = PortfolioLeasingNote.objects.filter(
                portfolio=portfolio,
                period_type=period_type,
                period_start=period_start,
            ).first()

            if note:
                has_any_note = True
                portfolio_info.append({
                    "id": portfolio.pk,
                    "name": portfolio.name,
                    "status": note.status,
                })
                if note.status != "approved":
                    all_approved = False
            # Quiet portfolios (no note) are simply omitted —
            # they don't gate approval and don't appear in the list.

        # Skip owners with zero notes this period (nothing to send)
        if not has_any_note:
            continue

        is_sent = EmailDraft.objects.filter(
            product="leasing",
            recipient_email=norm_email,
            period_type=period_type,
            period_start=period_start,
            status="sent",
        ).exists()

        recipients.append({
            "recipient_email": norm_email,
            "owner_name": owner_name,
            "owner_id": rep_owner.pk,
            "owner_names": [o.name for o in sorted(group_owners, key=lambda o: o.pk)],
            "portfolio_count": len(portfolio_info),
            "portfolios": portfolio_info,
            "all_approved": all_approved,
            "is_sent": is_sent,
        })

    return recipients


def assemble_leasing_drafts(period_start, period_end, period_type="weekly", owner_email=None):
    """
    Assemble EmailDraft rows for leasing emails.

    Refuses to assemble if any PortfolioLeasingNote for the period is
    not approved — returns immediately with blocking_portfolios populated.

    Returns dict:
        {
            "created": int,
            "updated": int,
            "skipped": int,
            "errors": [str],
            "blocking_portfolios": [str],
        }
    """
    result = {"created": 0, "updated": 0, "skipped": 0, "errors": [], "blocking_portfolios": []}

    # Gate: ALL notes for this period must be approved
    notes_for_period = PortfolioLeasingNote.objects.filter(
        period_type=period_type,
        period_start=period_start,
    ).select_related("portfolio")

    blocking = [n.portfolio.name for n in notes_for_period if n.status != "approved"]
    if blocking:
        result["blocking_portfolios"] = blocking
        return result

    # Build target email set
    if owner_email:
        norm = _normalize_email(owner_email)
        if not norm or not Owner.objects.filter(is_active=True, email__iexact=norm).exists():
            result["errors"].append(f"No active owner with email {owner_email}")
            return result
        target_emails = {norm}
    else:
        target_emails = get_leasing_recipient_emails(period_start, period_end, period_type)

    if not target_emails:
        result["errors"].append("No recipients found")
        return result

    period_label = _format_period_label(period_type, period_start, period_end)
    subject = f"Weekly Leasing Update \u2014 {period_label}"
    now = timezone.now()

    for norm_email in sorted(target_emails):
        try:
            assembled = assemble_owner_leasing_email(
                norm_email, period_start, period_end, period_type=period_type,
            )

            if assembled is None:
                result["skipped"] += 1
                continue

            rep_owner = assembled["rep_owner"]

            draft, was_created = EmailDraft.objects.update_or_create(
                product="leasing",
                owner=rep_owner,
                period_type=period_type,
                period_start=period_start,
                defaults={
                    "recipient_email": norm_email,
                    "subject": subject,
                    "body_html": assembled["body_html"],
                    "generated_note": "",
                    "period_end": period_end,
                    "status": "draft",
                    "sent_at": None,
                    "sent_by": None,
                },
            )

            # Force-update generated_at to track assembly time.
            # auto_now_add doesn't update on save, so use queryset.update.
            EmailDraft.objects.filter(pk=draft.pk).update(generated_at=now)

            if was_created:
                result["created"] += 1
            else:
                result["updated"] += 1

            logger.info(
                "leasing_draft_assembled",
                extra={
                    "draft_id": draft.pk,
                    "recipient": norm_email,
                    "owner": str(rep_owner),
                    "action": "created" if was_created else "updated",
                },
            )

        except Exception as exc:
            result["errors"].append(f"{norm_email}: {exc}")
            logger.exception(
                "leasing_draft_assembly_failed",
                extra={"recipient": norm_email},
            )

    return result
