"""
Tests for price-change facts in the AI leasing prompt and
the wider price-change window in note generation.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest

from core.models import Portfolio, Property, Unit
from leasing.models import PortfolioLeasingNote, UnitLeasingSnapshot, UnitPriceChange
from leasing.note_services import build_leasing_prompt, _format_price_changes


pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def portfolio():
    return Portfolio.objects.create(rentvine_id=1, name="Test Portfolio")


@pytest.fixture
def prop(portfolio):
    return Property.objects.create(
        rentvine_id=10, portfolio=portfolio,
        address_line_1="100 Main St", city="Asheville",
        state="NC", postal_code="28801", is_active=True,
    )


@pytest.fixture
def unit_with_change(prop):
    return Unit.objects.create(
        rentvine_id=101, property=prop, name="100 Main St",
        address_line_1="100 Main St", is_active=True,
        rentengine_id=1001, rentengine_status="Available",
        rentengine_advertised_rent=Decimal("2100.00"),
    )


@pytest.fixture
def unit_no_change(prop):
    return Unit.objects.create(
        rentvine_id=102, property=prop, name="200 Oak Ave",
        address_line_1="200 Oak Ave", is_active=True,
        rentengine_id=1002, rentengine_status="Available",
        rentengine_advertised_rent=Decimal("1800.00"),
    )


def _make_unit_context(unit_id, address, price_changes=None):
    """Minimal unit context dict for prompt testing."""
    return {
        "unit_id": unit_id,
        "address": address,
        "advertised_rent": "2100",
        "rentengine_status": "Available",
        "days_on_market": 10,
        "days_on_market_delta": 7,
        "dom_urgent": False,
        "new_leads": 3,
        "new_leads_delta": 1,
        "showings_scheduled": 2,
        "showings_scheduled_delta": 0,
        "showings_completed": 1,
        "showings_completed_delta": None,
        "showings_canceled": 0,
        "showings_canceled_delta": None,
        "showings_missed": 0,
        "showings_missed_delta": None,
        "applications_received": 0,
        "applications_received_delta": None,
        "touchpoints_calls": None,
        "touchpoints_calls_delta": None,
        "touchpoints_texts": None,
        "touchpoints_texts_delta": None,
        "upcoming_showings": None,
        "upcoming_showings_delta": None,
        "leads_per_day": 0.43,
        "price_review_suggested": False,
        "feedback": [],
        "upcoming_tours": [],
        "applications": [],
        "price_changes": price_changes or [],
        "market": {},
    }


# ---------------------------------------------------------------------------
# build_leasing_prompt — price change facts
# ---------------------------------------------------------------------------


class TestPriceChangeInPrompt:
    def test_prompt_contains_instruction(self):
        """The PRICE CHANGE RULE instruction appears in the prompt."""
        ctx = _make_unit_context(1, "100 Main St")
        prompt = build_leasing_prompt("Test", [ctx], date(2026, 11, 17), date(2026, 11, 23))
        assert "PRICE CHANGE RULE" in prompt
        assert "one plain sentence" in prompt
        assert "Do NOT give a reason or motive" in prompt
        assert "do NOT predict its effect" in prompt

    def test_prompt_contains_exact_figures(self):
        """A unit with a price change has the exact dollar figures in the prompt."""
        ctx = _make_unit_context(1, "100 Main St", price_changes=[
            {"old_rent": Decimal("2200"), "new_rent": Decimal("2100"), "date_display": "Nov 18"},
        ])
        prompt = build_leasing_prompt("Test", [ctx], date(2026, 11, 17), date(2026, 11, 23))
        assert "Price change: $2,200 to $2,100 on Nov 18" in prompt

    def test_prompt_no_price_line_for_unit_without_change(self):
        """A unit with no price change has no per-unit 'Price change:' fact line."""
        ctx_with = _make_unit_context(1, "100 Main St", price_changes=[
            {"old_rent": Decimal("2200"), "new_rent": Decimal("2100"), "date_display": "Nov 18"},
        ])
        ctx_without = _make_unit_context(2, "200 Oak Ave", price_changes=[])
        prompt = build_leasing_prompt(
            "Test", [ctx_with, ctx_without],
            date(2026, 11, 17), date(2026, 11, 23),
        )
        # Isolate unit B's section: between its header and the next blank line
        # that starts the global instructions block.
        start = prompt.index("--- 200 Oak Ave ---")
        # The unit section ends at the double-newline before global instructions
        end = prompt.index("\nIMPORTANT:", start)
        unit_b_section = prompt[start:end]
        assert "  Price change:" not in unit_b_section

    def test_multiple_changes_all_listed(self):
        """Multiple price changes in one window all appear in the prompt."""
        ctx = _make_unit_context(1, "100 Main St", price_changes=[
            {"old_rent": Decimal("2200"), "new_rent": Decimal("2100"), "date_display": "Nov 15"},
            {"old_rent": Decimal("2100"), "new_rent": Decimal("2200"), "date_display": "Nov 20"},
        ])
        prompt = build_leasing_prompt("Test", [ctx], date(2026, 11, 17), date(2026, 11, 23))
        assert "Price change: $2,200 to $2,100 on Nov 15" in prompt
        assert "Price change: $2,100 to $2,200 on Nov 20" in prompt

    def test_null_rent_shows_unknown(self):
        """When old_rent or new_rent is None, prompt shows 'unknown'."""
        ctx = _make_unit_context(1, "100 Main St", price_changes=[
            {"old_rent": None, "new_rent": Decimal("2100"), "date_display": "Nov 18"},
        ])
        prompt = build_leasing_prompt("Test", [ctx], date(2026, 11, 17), date(2026, 11, 23))
        assert "Price change: unknown to $2,100 on Nov 18" in prompt


# ---------------------------------------------------------------------------
# Wider price-change window in generate_portfolio_leasing_note
# ---------------------------------------------------------------------------


def _make_snapshot(unit, period_start, period_end):
    """Create a minimal UnitLeasingSnapshot for a unit."""
    return UnitLeasingSnapshot.objects.create(
        unit=unit,
        period_start=period_start,
        period_end=period_end,
        new_leads=0,
        showings_scheduled=0,
        showings_completed=0,
        showings_canceled=0,
        showings_missed=0,
        applications_received=0,
    )


class TestWiderPriceChangeWindow:
    def test_prior_approved_note_sets_start(self, portfolio, unit_with_change):
        """Price changes after prior approved note's period_end are included."""
        # Prior approved note: Nov 3-9
        PortfolioLeasingNote.objects.create(
            portfolio=portfolio,
            period_type="weekly",
            period_start=date(2026, 11, 3),
            period_end=date(2026, 11, 9),
            status="approved",
        )
        # Price change on Nov 10 (gap day between periods)
        UnitPriceChange.objects.create(
            unit=unit_with_change,
            old_rent=Decimal("2200"),
            new_rent=Decimal("2100"),
            detected_date=date(2026, 11, 10),
        )
        # Current period: Nov 17-23, snapshot exists
        _make_snapshot(unit_with_change, date(2026, 11, 17), date(2026, 11, 23))

        from leasing.note_services import generate_portfolio_leasing_note
        from unittest.mock import patch

        mock_ai = {"intro": "Test.", "unit_summaries": {str(unit_with_change.pk): "Note."}}
        with patch("leasing.note_services._call_anthropic", return_value=mock_ai), \
             patch("leasing.note_services._get_or_create_voice_guide"):
            result = generate_portfolio_leasing_note(
                portfolio, date(2026, 11, 17), date(2026, 11, 23),
            )

        assert result["status"] == "generated"
        note = PortfolioLeasingNote.objects.get(
            portfolio=portfolio, period_start=date(2026, 11, 17),
        )
        # The frozen snapshot should include the Nov 10 price change.
        # Values are Decimals in memory but strings after JSON round-trip.
        ctx = note.unit_snapshot["unit_contexts"][0]
        assert len(ctx["price_changes"]) == 1
        assert Decimal(str(ctx["price_changes"][0]["old_rent"])) == Decimal("2200")

    def test_no_prior_approved_note_uses_period(self, portfolio, unit_with_change):
        """Without a prior approved note, only period-scoped changes appear."""
        # Price change BEFORE the period (should be excluded)
        UnitPriceChange.objects.create(
            unit=unit_with_change,
            old_rent=Decimal("2300"),
            new_rent=Decimal("2200"),
            detected_date=date(2026, 11, 10),
        )
        # Price change DURING the period (should be included)
        UnitPriceChange.objects.create(
            unit=unit_with_change,
            old_rent=Decimal("2200"),
            new_rent=Decimal("2100"),
            detected_date=date(2026, 11, 18),
        )
        _make_snapshot(unit_with_change, date(2026, 11, 17), date(2026, 11, 23))

        from leasing.note_services import generate_portfolio_leasing_note
        from unittest.mock import patch

        mock_ai = {"intro": "Test.", "unit_summaries": {str(unit_with_change.pk): "Note."}}
        with patch("leasing.note_services._call_anthropic", return_value=mock_ai), \
             patch("leasing.note_services._get_or_create_voice_guide"):
            result = generate_portfolio_leasing_note(
                portfolio, date(2026, 11, 17), date(2026, 11, 23),
            )

        note = PortfolioLeasingNote.objects.get(
            portfolio=portfolio, period_start=date(2026, 11, 17),
        )
        ctx = note.unit_snapshot["unit_contexts"][0]
        # Only the in-period change
        assert len(ctx["price_changes"]) == 1
        assert Decimal(str(ctx["price_changes"][0]["new_rent"])) == Decimal("2100")

    def test_unit_without_change_has_empty_list(
        self, portfolio, unit_with_change, unit_no_change,
    ):
        """A unit with no price change gets an empty price_changes list."""
        UnitPriceChange.objects.create(
            unit=unit_with_change,
            old_rent=Decimal("2200"),
            new_rent=Decimal("2100"),
            detected_date=date(2026, 11, 18),
        )
        _make_snapshot(unit_with_change, date(2026, 11, 17), date(2026, 11, 23))
        _make_snapshot(unit_no_change, date(2026, 11, 17), date(2026, 11, 23))

        from leasing.note_services import generate_portfolio_leasing_note
        from unittest.mock import patch

        mock_ai = {
            "intro": "Test.",
            "unit_summaries": {
                str(unit_with_change.pk): "Note A.",
                str(unit_no_change.pk): "Note B.",
            },
        }
        with patch("leasing.note_services._call_anthropic", return_value=mock_ai), \
             patch("leasing.note_services._get_or_create_voice_guide"):
            generate_portfolio_leasing_note(
                portfolio, date(2026, 11, 17), date(2026, 11, 23),
            )

        note = PortfolioLeasingNote.objects.get(
            portfolio=portfolio, period_start=date(2026, 11, 17),
        )
        contexts = {
            c["unit_id"]: c for c in note.unit_snapshot["unit_contexts"]
        }
        assert len(contexts[unit_with_change.pk]["price_changes"]) == 1
        assert contexts[unit_no_change.pk]["price_changes"] == []

    def test_idempotent_regeneration(self, portfolio, unit_with_change):
        """Regenerating the same week produces the same price changes."""
        UnitPriceChange.objects.create(
            unit=unit_with_change,
            old_rent=Decimal("2200"),
            new_rent=Decimal("2100"),
            detected_date=date(2026, 11, 18),
        )
        _make_snapshot(unit_with_change, date(2026, 11, 17), date(2026, 11, 23))

        from leasing.note_services import generate_portfolio_leasing_note
        from unittest.mock import patch

        mock_ai = {"intro": "Test.", "unit_summaries": {str(unit_with_change.pk): "Note."}}
        with patch("leasing.note_services._call_anthropic", return_value=mock_ai), \
             patch("leasing.note_services._get_or_create_voice_guide"):
            generate_portfolio_leasing_note(
                portfolio, date(2026, 11, 17), date(2026, 11, 23),
            )

        note1 = PortfolioLeasingNote.objects.get(
            portfolio=portfolio, period_start=date(2026, 11, 17),
        )
        pcs_1 = note1.unit_snapshot["unit_contexts"][0]["price_changes"]

        # Regenerate (note is still draft, not locked)
        with patch("leasing.note_services._call_anthropic", return_value=mock_ai), \
             patch("leasing.note_services._get_or_create_voice_guide"):
            generate_portfolio_leasing_note(
                portfolio, date(2026, 11, 17), date(2026, 11, 23),
            )

        note2 = PortfolioLeasingNote.objects.get(
            portfolio=portfolio, period_start=date(2026, 11, 17),
        )
        pcs_2 = note2.unit_snapshot["unit_contexts"][0]["price_changes"]

        assert pcs_1 == pcs_2
