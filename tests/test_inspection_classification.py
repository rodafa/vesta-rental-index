"""
Tests for inspection work order classification and cost-gate exemption.

Covers:
  (a) inspection-type WO is no longer classified as recurring
  (b) source "mason:recurring" is still recurring even with inspection type
  (c) completed inspection with no cost and no safety flag appears in completed list
"""

from datetime import date
from unittest.mock import MagicMock

import pytest

from core.models import Portfolio, Property, Unit
from maintenance.models import WorkOrder


# ---------------------------------------------------------------------------
# Unit tests: _is_recurring and _is_inspection predicates
# ---------------------------------------------------------------------------

class TestIsRecurringPredicate:
    def test_inspection_type_not_recurring(self):
        from integrations.mason.services import _is_recurring
        wo = {"workOrderType": "inspection:move_out", "source": ""}
        assert _is_recurring(wo) is False

    def test_recurring_type_still_recurring(self):
        from integrations.mason.services import _is_recurring
        wo = {"workOrderType": "recurring", "source": ""}
        assert _is_recurring(wo) is True

    def test_mason_recurring_source_still_recurring(self):
        from integrations.mason.services import _is_recurring
        wo = {"workOrderType": "inspection:annual", "source": "mason:recurring"}
        assert _is_recurring(wo) is True

    def test_plain_wo_not_recurring(self):
        from integrations.mason.services import _is_recurring
        wo = {"workOrderType": "misc", "source": ""}
        assert _is_recurring(wo) is False


class TestIsInspectionPredicate:
    def test_inspection_move_out(self):
        from integrations.mason.services import _is_inspection
        assert _is_inspection({"workOrderType": "inspection:move_out"}) is True

    def test_inspection_annual(self):
        from integrations.mason.services import _is_inspection
        assert _is_inspection({"workOrderType": "inspection:annual"}) is True

    def test_inspection_bare(self):
        from integrations.mason.services import _is_inspection
        assert _is_inspection({"workOrderType": "inspection"}) is True

    def test_misc_not_inspection(self):
        from integrations.mason.services import _is_inspection
        assert _is_inspection({"workOrderType": "misc"}) is False

    def test_recurring_not_inspection(self):
        from integrations.mason.services import _is_inspection
        assert _is_inspection({"workOrderType": "recurring"}) is False

    def test_empty_type(self):
        from integrations.mason.services import _is_inspection
        assert _is_inspection({"workOrderType": ""}) is False
        assert _is_inspection({}) is False


# ---------------------------------------------------------------------------
# Integration test: completed inspection passes cost gate
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestInspectionCostGateExemption:
    @pytest.fixture
    def portfolio(self):
        return Portfolio.objects.create(rentvine_id=900, name="Inspection Test")

    @pytest.fixture
    def prop(self, portfolio):
        return Property.objects.create(
            rentvine_id=901,
            portfolio=portfolio,
            address_line_1="100 Test St",
            city="Asheville",
            state="NC",
            postal_code="28801",
            is_active=True,
        )

    @pytest.fixture
    def unit(self, prop):
        return Unit.objects.create(
            rentvine_id=902,
            property=prop,
            name="100 Test St",
            address_line_1="100 Test St",
            is_active=True,
        )

    @pytest.fixture
    def work_order(self, prop, unit, portfolio):
        return WorkOrder.objects.create(
            rentvine_id=9001,
            work_order_number="9001",
            description="Move-out inspection",
            property=prop,
            unit=unit,
            portfolio=portfolio,
            is_active=True,
            date_closed=date(2026, 11, 15),
        )

    def test_completed_inspection_no_cost_appears(self, portfolio, work_order):
        """A completed inspection with no bill cost and no safety flag
        should appear in the completed list (cost gate exemption)."""
        from maintenance.selectors import get_portfolio_mason_maintenance_facts

        mason_sweep = {
            "work_orders": [
                {
                    "id": "mason-9001",
                    "workOrderType": "inspection:move_out",
                    "source": "",
                    "status": "completed",
                    "description": "Move-out inspection",
                    "propertyAddress": "100 Test St",
                    "createdAt": "2026-11-01T10:00:00Z",
                    "_rentvine_id": work_order.rentvine_id,
                    "_local_wo": work_order,
                    "_is_recurring": False,
                    "_is_lawn_ish": False,
                    "_has_cadence": False,
                    "_is_inspection": True,
                    "_mapped_bucket": "completed",
                    "_completed_date": "2026-11-15",
                    "_cancelled_date": None,
                    "_scheduled_date": None,
                    "_work_performed_note": "Unit inspected, all clear.",
                },
            ],
            "rentvine_lookup": {work_order.rentvine_id: work_order},
            "join_failures": [],
        }

        result = get_portfolio_mason_maintenance_facts(
            portfolio, date(2026, 11, 1), date(2026, 11, 30), mason_sweep,
        )

        assert result["_has_data"] is True
        assert len(result["completed"]) == 1
        item = result["completed"][0]
        assert item["description"] == "Move-out inspection"
        assert item["cost"] is None  # no bill -- still included

    def test_completed_non_inspection_no_cost_excluded(self, portfolio, work_order):
        """A completed non-inspection WO with no cost and no safety flag
        should still be excluded (existing behavior preserved)."""
        from maintenance.selectors import get_portfolio_mason_maintenance_facts

        mason_sweep = {
            "work_orders": [
                {
                    "id": "mason-9001",
                    "workOrderType": "misc",
                    "source": "",
                    "status": "completed",
                    "description": "Minor patch job",
                    "propertyAddress": "100 Test St",
                    "createdAt": "2026-11-01T10:00:00Z",
                    "_rentvine_id": work_order.rentvine_id,
                    "_local_wo": work_order,
                    "_is_recurring": False,
                    "_is_lawn_ish": False,
                    "_has_cadence": False,
                    "_is_inspection": False,
                    "_mapped_bucket": "completed",
                    "_completed_date": "2026-11-15",
                    "_cancelled_date": None,
                    "_scheduled_date": None,
                    "_work_performed_note": "",
                },
            ],
            "rentvine_lookup": {work_order.rentvine_id: work_order},
            "join_failures": [],
        }

        result = get_portfolio_mason_maintenance_facts(
            portfolio, date(2026, 11, 1), date(2026, 11, 30), mason_sweep,
        )

        assert result["_has_data"] is False
        assert len(result["completed"]) == 0
