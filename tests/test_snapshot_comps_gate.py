"""
Tests that market-comps fetches are gated to Available units only.

Non-Available units (Leased, blank status) must never trigger a
get_market_comps call or consume comps budget.
"""

from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest

from core.models import Property, Unit
from leasing.snapshots import build_unit_snapshot


PERIOD_START = date(2026, 11, 17)
PERIOD_END = date(2026, 11, 23)

# Matches the real RentEngine comp shape that reduce_comps expects:
#   status "available"/"rented" (lowercase), property_type, days_on_market,
#   rent (not price), sqft (not squareFootage), address (not formattedAddress),
#   price_history list.
FAKE_COMPS_RESPONSE = [
    {
        "address": "123 Fake St, Asheville, NC 28801",
        "latitude": 35.5,
        "longitude": -82.5,
        "bedrooms": 3,
        "sqft": 1000,
        "rent": 1800,
        "days_on_market": 5,
        "distance": 0.5,
        "status": "available",
        "property_type": "Single Family",
        "price_history": [],
    },
]


@pytest.fixture
def prop(db):
    return Property.objects.create(
        name="Test Property",
        address_line_1="100 Test St",
        city="Asheville",
        state="NC",
        postal_code="28801",
        rentvine_id=7000,
    )


def _make_unit(prop, *, pk_offset, status, re_id):
    return Unit.objects.create(
        property=prop,
        address_line_1=f"{pk_offset} Test Ave",
        rentengine_id=re_id,
        rentengine_status=status,
        latitude=Decimal("35.5951"),
        longitude=Decimal("-82.5515"),
        bedrooms=3,
        square_feet=1000,
        target_rental_rate=Decimal("2000.00"),
    )


@pytest.mark.django_db
def test_comps_only_fetched_for_available_units(prop):
    available_unit = _make_unit(prop, pk_offset=1, status="Available", re_id=9901)
    leased_unit = _make_unit(prop, pk_offset=2, status="Leased", re_id=9902)
    blank_unit = _make_unit(prop, pk_offset=3, status="", re_id=9903)

    comps_budget = {"remaining": 25}

    with patch(
        "leasing.snapshots.RentEngineClient"
    ) as MockClientClass:
        mock_client = MockClientClass.return_value
        mock_client.get_market_comps.return_value = FAKE_COMPS_RESPONSE
        mock_client.get_unit_leasing_performance.return_value = {}

        # Build snapshots for all three units
        snap_avail, _ = build_unit_snapshot(
            available_unit, PERIOD_START, PERIOD_END,
            client=mock_client, comps_budget=comps_budget,
        )
        snap_leased, _ = build_unit_snapshot(
            leased_unit, PERIOD_START, PERIOD_END,
            client=mock_client, comps_budget=comps_budget,
        )
        snap_blank, _ = build_unit_snapshot(
            blank_unit, PERIOD_START, PERIOD_END,
            client=mock_client, comps_budget=comps_budget,
        )

    # Only the Available unit should have triggered get_market_comps
    assert mock_client.get_market_comps.call_count == 1
    assert snap_avail.market_snapshot  # non-empty
    assert snap_avail.market_snapshot["available_count"] == 1
    assert snap_leased.market_snapshot == {}
    assert snap_blank.market_snapshot == {}

    # Budget should have been decremented by exactly 1
    assert comps_budget["remaining"] == 24
