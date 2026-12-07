"""
Tests for the maintenance note rejection gate (validation_flags["rejected"]).

Covers three behaviours:
1. When _call_anthropic rejects, a PortfolioMaintenanceNote is saved with
   validation_flags={"rejected": reason} and the counter increments.
2. When _call_anthropic succeeds on a note that was previously rejected,
   validation_flags is cleared to {}.
3. The approve endpoint returns 400 for rejected notes.
"""

from datetime import date
from unittest.mock import patch, MagicMock

import pytest
from django.test import RequestFactory, override_settings

from accounts.models import User
from comms.maintenance_api import approve_maintenance_note
from comms.models import PortfolioMaintenanceNote
from comms.services import generate_portfolio_maintenance_notes
from core.models import Portfolio, Property
from maintenance.models import WorkOrder


pytestmark = pytest.mark.django_db

PERIOD_START = date(2026, 5, 25)
PERIOD_END = date(2026, 5, 31)


@pytest.fixture
def portfolio():
    return Portfolio.objects.create(rentvine_id=9999, name="Test Portfolio", is_active=True)


@pytest.fixture
def work_orders(portfolio):
    prop = Property.objects.create(rentvine_id=8888, portfolio=portfolio)
    wo = WorkOrder.objects.create(
        rentvine_id=7777,
        work_order_number="101",
        description="Fix faucet",
        property=prop,
        portfolio=portfolio,
        is_active=True,
        primary_work_order_status_id=1,
    )
    return [wo]


def _mock_data():
    """Minimal work-order data dict returned by get_portfolio_work_order_data."""
    return {
        "_has_data": True,
        "open": [
            {
                "property_address": "123 Main St",
                "show_unit": False,
                "work_orders": [
                    {
                        "work_order_number": "101",
                        "title": "Fix faucet",
                        "description": "Fix faucet",
                        "_raw_description": "Fix faucet",
                    },
                ],
            }
        ],
        "scheduled": [],
        "completed": [],
        "cancelled": [],
    }


def _mock_ai_success():
    """Return value for a successful _call_anthropic call."""
    return (
        {
            "wo_summaries": {"101": "Faucet repair in progress."},
            "wo_titles": {"101": "Faucet Repair"},
        },
        None,
    )


def _mock_ai_rejected():
    """Return value for a rejected _call_anthropic call."""
    return (None, "missing_keys")


class TestMaintenanceRejectionGate:
    """Maintenance pipeline respects and surfaces rejection flags."""

    @override_settings(MASON_WORK_ORDERS=False)
    def test_rejected_note_saved_with_flag(self, portfolio, work_orders):
        """When AI rejects, note is saved with validation_flags.rejected and
        counter increments."""
        with patch(
            "comms.services._call_anthropic", return_value=_mock_ai_rejected()
        ), patch(
            "maintenance.selectors.get_portfolio_work_order_data",
            return_value=_mock_data(),
        ):
            result = generate_portfolio_maintenance_notes(
                Portfolio.objects.filter(pk=portfolio.pk),
                PERIOD_START,
                PERIOD_END,
            )

        assert result["rejected"] == 1
        assert result["generated"] == 0

        note = PortfolioMaintenanceNote.objects.get(
            portfolio=portfolio, period_start=PERIOD_START,
        )
        assert note.validation_flags == {"rejected": "missing_keys"}
        assert note.generated_note == ""

    @override_settings(MASON_WORK_ORDERS=False)
    def test_successful_generation_clears_stale_flag(self, portfolio, work_orders):
        """A previously-rejected note gets validation_flags cleared on success."""
        # Pre-create a rejected note
        PortfolioMaintenanceNote.objects.create(
            portfolio=portfolio,
            period_type="weekly",
            period_start=PERIOD_START,
            period_end=PERIOD_END,
            notes_html="",
            generated_note="",
            approved_generated_note="",
            work_order_snapshot={},
            status="draft",
            is_edited=False,
            validation_flags={"rejected": "missing_keys"},
        )

        with patch(
            "comms.services._call_anthropic", return_value=_mock_ai_success()
        ), patch(
            "maintenance.selectors.get_portfolio_work_order_data",
            return_value=_mock_data(),
        ):
            result = generate_portfolio_maintenance_notes(
                Portfolio.objects.filter(pk=portfolio.pk),
                PERIOD_START,
                PERIOD_END,
            )

        assert result["generated"] == 1
        assert result["rejected"] == 0

        note = PortfolioMaintenanceNote.objects.get(
            portfolio=portfolio, period_start=PERIOD_START,
        )
        assert note.validation_flags == {}

    def test_approve_blocked_for_rejected_note(self, portfolio):
        """The approve endpoint returns 400 for a note with a rejected flag."""
        note = PortfolioMaintenanceNote.objects.create(
            portfolio=portfolio,
            period_type="weekly",
            period_start=PERIOD_START,
            period_end=PERIOD_END,
            notes_html="",
            generated_note="",
            approved_generated_note="",
            work_order_snapshot={},
            status="draft",
            is_edited=False,
            validation_flags={"rejected": "missing_keys"},
        )

        factory = RequestFactory()
        request = factory.post(f"/api/reports/maintenance-notes/{note.pk}/approve")
        request.user = User.objects.create_user(
            username="testmaint", password="pw", role="admin",
        )

        response = approve_maintenance_note(request, note.pk)
        assert response.status_code == 400
        assert b"rejected" in response.content.lower()
