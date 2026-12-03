"""
Core read queries. All data retrieval logic for core models lives here.
"""

from core.models import Lease, Unit


def get_revenue_units():
    """Active units excluding non-revenue (storage, garages, etc.)."""
    return Unit.objects.filter(is_active=True).exclude(
        raw_data__contains={"unit": {"isNonRevenue": "1"}}
    )


def get_portfolio_lease_facts(portfolio, period_start, period_end):
    """
    Lease-derived facts for one portfolio's monthly note.

    Two groups:
      dated_events  — happened inside [period_start, period_end]
      standing_situations — true at period_end, surfaces every month

    Every fact carries address + unit_number from the Lease FK chain
    (no address matching). A fact without a date is omitted.

    Returns:
        {
            "dated_events": [
                {"type": str, "date": date,
                 "address": str, "unit_number": str}, ...
            ],
            "standing_situations": [
                {"type": str, "notice_date": date,
                 "expected_move_out_date": date,
                 "rent_amount": Decimal | None,
                 "address": str, "unit_number": str}, ...
            ],
            "_has_data": bool,
        }
    """
    base_qs = Lease.objects.filter(
        property__portfolio=portfolio,
    ).select_related("unit", "unit__property")
    dated_events = []
    # Notice given: notice_date falls in period
    for lse in base_qs.filter(
        notice_date__gte=period_start, notice_date__lte=period_end,
    ):
        dated_events.append({
            "type": "notice_given",
            "date": lse.notice_date,
            "address": lse.unit.property.address_line_1,
            "unit_number": lse.unit.unit_number or "",
            "unit_id": lse.unit_id,
        })
    # Moved out: move_out_date falls in period
    for lse in base_qs.filter(
        move_out_date__gte=period_start, move_out_date__lte=period_end,
    ):
        dated_events.append({
            "type": "moved_out",
            "date": lse.move_out_date,
            "address": lse.unit.property.address_line_1,
            "unit_number": lse.unit.unit_number or "",
            "unit_id": lse.unit_id,
        })
    # Lease started (non-renewal): start_date falls in period
    for lse in base_qs.filter(
        start_date__gte=period_start, start_date__lte=period_end,
        is_renewal=False,
    ):
        dated_events.append({
            "type": "lease_started",
            "date": lse.start_date,
            "address": lse.unit.property.address_line_1,
            "unit_number": lse.unit.unit_number or "",
            "unit_id": lse.unit_id,
        })
    # Lease renewed: is_renewal=True AND start_date falls in period
    for lse in base_qs.filter(
        start_date__gte=period_start, start_date__lte=period_end,
        is_renewal=True,
    ):
        dated_events.append({
            "type": "lease_renewed",
            "date": lse.start_date,
            "address": lse.unit.property.address_line_1,
            "unit_number": lse.unit.unit_number or "",
            "unit_id": lse.unit_id,
        })
    # Standing: notice on file with future move-out
    standing_situations = []
    closed_status = next(
        value for value, label in Lease.PRIMARY_LEASE_STATUS_CHOICES
        if label == "Closed"
    )
    for lse in base_qs.filter(
        notice_date__isnull=False,
        expected_move_out_date__gte=period_end,
        move_out_date__isnull=True,
    ).exclude(
        primary_lease_status=closed_status,
    ):
        standing_situations.append({
            "type": "notice_pending_move_out",
            "notice_date": lse.notice_date,
            "expected_move_out_date": lse.expected_move_out_date,
            "rent_amount": lse.rent_amount,
            "address": lse.unit.property.address_line_1,
            "unit_number": lse.unit.unit_number or "",
            "unit_id": lse.unit_id,
        })
    return {
        "dated_events": dated_events,
        "standing_situations": standing_situations,
        "_has_data": bool(dated_events or standing_situations),
    }
