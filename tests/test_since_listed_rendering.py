"""
Tests for the 'Since listed' line in the leasing note email fragment.

Covers:
- compute_since_listed_totals seeds applications_received: 0
- Template renders correct count + pluralisation for 0, 1, 2 applications
- Empty since_listed dict suppresses the entire block
"""

from datetime import date

import pytest

from core.models import Property, Unit
from leasing.note_services import render_leasing_notes_html_from_snapshot
from leasing.selectors import compute_since_listed_totals


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_snapshot(since_listed, since_listed_date_display=None):
    """Build a minimal snapshot dict with a custom since_listed block."""
    return {
        "unit_contexts": [{
            "unit_id": 42,
            "address": "78 Moody Ave",
            "advertised_rent": "2100",
            "rentengine_status": "Available",
            "days_on_market": 34,
            "days_on_market_delta": None,
            "new_leads": 3,
            "new_leads_delta": None,
            "showings_scheduled": 2,
            "showings_scheduled_delta": None,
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
            "dom_urgent": False,
            "feedback": [],
            "upcoming_tours": [],
            "applications": [],
            "price_changes": [],
            "segment_benchmark": {},
            "since_listed": since_listed,
            "since_listed_date_display": since_listed_date_display,
            "market": {},
        }],
        "ai_result": {"intro": "", "unit_summaries": {"42": "Test note."}},
    }


SINCE_LISTED_BASE = {
    "leads": 3,
    "showings_scheduled": 2,
    "showings_completed": 1,
}


# ---------------------------------------------------------------------------
# Data-layer: compute_since_listed_totals seeds applications_received
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestComputeSinceListedSeedsApplications:
    """compute_since_listed_totals must include applications_received: 0."""

    def test_applications_received_key_seeded(self):
        prop = Property.objects.create()
        unit = Unit.objects.create(property=prop)
        dma = date(2026, 10, 20)
        result = compute_since_listed_totals(
            [unit], date(2026, 11, 16),
            marked_available_dates={unit.id: dma},
        )
        assert unit.id in result
        assert "applications_received" in result[unit.id]
        assert result[unit.id]["applications_received"] == 0


# ---------------------------------------------------------------------------
# Template-layer: Since-listed line rendering
# ---------------------------------------------------------------------------

@pytest.mark.django_db
class TestSinceListedRendering:

    def test_zero_applications_renders_0_applications(self):
        """No paid groups → '0 applications' (number shown, plural)."""
        sl = {**SINCE_LISTED_BASE, "applications_received": 0}
        html = render_leasing_notes_html_from_snapshot(
            _make_snapshot(sl, "Oct 20"),
        )
        assert "Since listed" in html
        assert "0 applications" in html

    def test_one_application_renders_singular(self):
        """1 paid group → '1 application' (singular)."""
        sl = {**SINCE_LISTED_BASE, "applications_received": 1}
        html = render_leasing_notes_html_from_snapshot(
            _make_snapshot(sl, "Oct 20"),
        )
        assert "1 application" in html
        # Must not say "1 applications"
        assert "1 applications" not in html

    def test_two_applications_renders_plural(self):
        """2 paid groups → '2 applications' (plural)."""
        sl = {**SINCE_LISTED_BASE, "applications_received": 2}
        html = render_leasing_notes_html_from_snapshot(
            _make_snapshot(sl, "Oct 20"),
        )
        assert "2 applications" in html

    def test_empty_since_listed_suppresses_block(self):
        """Empty dict → no 'Since listed' line at all."""
        html = render_leasing_notes_html_from_snapshot(
            _make_snapshot({}, None),
        )
        assert "Since listed" not in html
