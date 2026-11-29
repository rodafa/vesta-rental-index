"""
Tests for the UnitNote model, views, and AI prompt injection.
"""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from accounts.models import User
from core.models import Portfolio, Property, Unit
from leasing.models import PortfolioLeasingNote, UnitLeasingSnapshot, UnitNote
from leasing.note_services import build_leasing_prompt


pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def admin_user():
    return User.objects.create_user(
        username="admin", email="admin@vesta.com",
        password="testpass", role="admin",
    )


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
def unit_a(prop):
    return Unit.objects.create(
        rentvine_id=101, property=prop, name="100 Main St",
        address_line_1="100 Main St", is_active=True,
        rentengine_id=1001, rentengine_status="Available",
        rentengine_advertised_rent=Decimal("2100.00"),
    )


@pytest.fixture
def unit_b(prop):
    return Unit.objects.create(
        rentvine_id=102, property=prop, name="200 Oak Ave",
        address_line_1="200 Oak Ave", is_active=True,
        rentengine_id=1002, rentengine_status="Available",
        rentengine_advertised_rent=Decimal("1800.00"),
    )


@pytest.fixture
def leasing_note(portfolio, unit_a):
    """A draft PortfolioLeasingNote with unit_a in its snapshot."""
    note = PortfolioLeasingNote.objects.create(
        portfolio=portfolio,
        period_type="weekly",
        period_start=date(2026, 11, 17),
        period_end=date(2026, 11, 23),
        status="draft",
        unit_snapshot={
            "unit_contexts": [{"unit_id": unit_a.pk, "address": "100 Main St"}],
            "ai_result": {"intro": "", "unit_summaries": {}},
        },
    )
    return note


def _make_unit_context(unit_id, address, team_notes=None):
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
        "price_changes": [],
        "team_notes": team_notes or [],
        "market": {},
    }


def _make_snapshot(unit, period_start, period_end):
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


# ---------------------------------------------------------------------------
# build_leasing_prompt — team notes
# ---------------------------------------------------------------------------


class TestTeamNotesInPrompt:
    def test_prompt_contains_team_note_rule(self):
        ctx = _make_unit_context(1, "100 Main St")
        prompt = build_leasing_prompt("Test", [ctx], date(2026, 11, 17), date(2026, 11, 23))
        assert "TEAM NOTE RULE" in prompt
        assert "plain language using only what the note says" in prompt

    def test_toggled_note_in_prompt_for_its_unit_only(self):
        ctx_a = _make_unit_context(1, "100 Main St", team_notes=["Drop $100 every 14 days."])
        ctx_b = _make_unit_context(2, "200 Oak Ave", team_notes=[])
        prompt = build_leasing_prompt(
            "Test", [ctx_a, ctx_b], date(2026, 11, 17), date(2026, 11, 23),
        )
        # Unit A section has the note
        start_a = prompt.index("--- 100 Main St ---")
        end_a = prompt.index("--- 200 Oak Ave ---")
        assert "Team note: Drop $100 every 14 days." in prompt[start_a:end_a]

        # Unit B section does NOT have it
        start_b = prompt.index("--- 200 Oak Ave ---")
        end_b = prompt.index("\nIMPORTANT:", start_b)
        assert "Team note:" not in prompt[start_b:end_b]

    def test_non_toggled_note_absent_from_prompt(self):
        """A note with include_in_owner_email=False should never reach the prompt."""
        ctx = _make_unit_context(1, "100 Main St", team_notes=[])
        prompt = build_leasing_prompt("Test", [ctx], date(2026, 11, 17), date(2026, 11, 23))
        # No "Team note:" fact line in the unit section
        start = prompt.index("--- 100 Main St ---")
        end = prompt.index("\nIMPORTANT:", start)
        assert "Team note:" not in prompt[start:end]

    def test_multiple_notes_all_listed(self):
        ctx = _make_unit_context(1, "100 Main St", team_notes=[
            "Drop $100 every 14 days.",
            "Owner prefers no Sunday showings.",
        ])
        prompt = build_leasing_prompt("Test", [ctx], date(2026, 11, 17), date(2026, 11, 23))
        assert "  Team note: Drop $100 every 14 days." in prompt
        assert "  Team note: Owner prefers no Sunday showings." in prompt


# ---------------------------------------------------------------------------
# generate_portfolio_leasing_note — team notes injection
# ---------------------------------------------------------------------------


class TestTeamNotesInGeneration:
    def test_toggled_note_in_frozen_snapshot(self, portfolio, unit_a):
        UnitNote.objects.create(
            unit=unit_a, body="Price drop mandate.", is_pinned=False,
            include_in_owner_email=True,
        )
        _make_snapshot(unit_a, date(2026, 11, 17), date(2026, 11, 23))

        from leasing.note_services import generate_portfolio_leasing_note
        from unittest.mock import patch

        mock_ai = {"intro": "Test.", "unit_summaries": {str(unit_a.pk): "Note."}}
        with patch("leasing.note_services._call_anthropic", return_value=mock_ai), \
             patch("leasing.note_services._get_or_create_voice_guide"):
            result = generate_portfolio_leasing_note(
                portfolio, date(2026, 11, 17), date(2026, 11, 23),
            )

        assert result["status"] == "generated"
        note = PortfolioLeasingNote.objects.get(portfolio=portfolio, period_start=date(2026, 11, 17))
        ctx = note.unit_snapshot["unit_contexts"][0]
        assert ctx["team_notes"] == ["Price drop mandate."]

    def test_non_toggled_note_excluded_from_snapshot(self, portfolio, unit_a):
        UnitNote.objects.create(
            unit=unit_a, body="Internal only.", is_pinned=False,
            include_in_owner_email=False,
        )
        _make_snapshot(unit_a, date(2026, 11, 17), date(2026, 11, 23))

        from leasing.note_services import generate_portfolio_leasing_note
        from unittest.mock import patch

        mock_ai = {"intro": "Test.", "unit_summaries": {str(unit_a.pk): "Note."}}
        with patch("leasing.note_services._call_anthropic", return_value=mock_ai), \
             patch("leasing.note_services._get_or_create_voice_guide"):
            generate_portfolio_leasing_note(
                portfolio, date(2026, 11, 17), date(2026, 11, 23),
            )

        note = PortfolioLeasingNote.objects.get(portfolio=portfolio, period_start=date(2026, 11, 17))
        ctx = note.unit_snapshot["unit_contexts"][0]
        assert ctx["team_notes"] == []

    def test_archived_note_excluded_from_snapshot(self, portfolio, unit_a):
        UnitNote.objects.create(
            unit=unit_a, body="Archived note.", is_pinned=False,
            include_in_owner_email=True,
            archived_at=timezone.now(),
        )
        _make_snapshot(unit_a, date(2026, 11, 17), date(2026, 11, 23))

        from leasing.note_services import generate_portfolio_leasing_note
        from unittest.mock import patch

        mock_ai = {"intro": "Test.", "unit_summaries": {str(unit_a.pk): "Note."}}
        with patch("leasing.note_services._call_anthropic", return_value=mock_ai), \
             patch("leasing.note_services._get_or_create_voice_guide"):
            generate_portfolio_leasing_note(
                portfolio, date(2026, 11, 17), date(2026, 11, 23),
            )

        note = PortfolioLeasingNote.objects.get(portfolio=portfolio, period_start=date(2026, 11, 17))
        ctx = note.unit_snapshot["unit_contexts"][0]
        assert ctx["team_notes"] == []

    def test_note_scoped_to_correct_unit(self, portfolio, unit_a, unit_b):
        UnitNote.objects.create(
            unit=unit_a, body="Only for unit A.",
            include_in_owner_email=True,
        )
        _make_snapshot(unit_a, date(2026, 11, 17), date(2026, 11, 23))
        _make_snapshot(unit_b, date(2026, 11, 17), date(2026, 11, 23))

        from leasing.note_services import generate_portfolio_leasing_note
        from unittest.mock import patch

        mock_ai = {
            "intro": "Test.",
            "unit_summaries": {
                str(unit_a.pk): "Note A.",
                str(unit_b.pk): "Note B.",
            },
        }
        with patch("leasing.note_services._call_anthropic", return_value=mock_ai), \
             patch("leasing.note_services._get_or_create_voice_guide"):
            generate_portfolio_leasing_note(
                portfolio, date(2026, 11, 17), date(2026, 11, 23),
            )

        note = PortfolioLeasingNote.objects.get(portfolio=portfolio, period_start=date(2026, 11, 17))
        contexts = {c["unit_id"]: c for c in note.unit_snapshot["unit_contexts"]}
        assert contexts[unit_a.pk]["team_notes"] == ["Only for unit A."]
        assert contexts[unit_b.pk]["team_notes"] == []


# ---------------------------------------------------------------------------
# View tests
# ---------------------------------------------------------------------------


class TestUnitNoteAddView:
    def test_add_note(self, client, admin_user, unit_a, leasing_note):
        client.force_login(admin_user)
        resp = client.post("/dashboard/leasing-notes/unit-notes/add/", {
            "leasing_note_id": leasing_note.pk,
            "unit_id": unit_a.pk,
            "body": "Test note body.",
            "return_to": f"/dashboard/leasing-notes/{leasing_note.pk}/",
        })
        assert resp.status_code == 302
        un = UnitNote.objects.get(unit=unit_a)
        assert un.body == "Test note body."
        assert un.author == admin_user
        assert un.is_pinned is False
        assert un.include_in_owner_email is False

    def test_add_pinned_note(self, client, admin_user, unit_a, leasing_note):
        client.force_login(admin_user)
        client.post("/dashboard/leasing-notes/unit-notes/add/", {
            "leasing_note_id": leasing_note.pk,
            "unit_id": unit_a.pk,
            "body": "Pinned note.",
            "is_pinned": "1",
            "return_to": f"/dashboard/leasing-notes/{leasing_note.pk}/",
        })
        un = UnitNote.objects.get(unit=unit_a)
        assert un.is_pinned is True

    def test_cannot_add_note_to_unit_outside_note(self, client, admin_user, unit_b, leasing_note):
        """unit_b is not in the leasing_note's snapshot."""
        client.force_login(admin_user)
        resp = client.post("/dashboard/leasing-notes/unit-notes/add/", {
            "leasing_note_id": leasing_note.pk,
            "unit_id": unit_b.pk,
            "body": "Should fail.",
            "return_to": f"/dashboard/leasing-notes/{leasing_note.pk}/",
        })
        assert resp.status_code == 403
        assert UnitNote.objects.count() == 0

    def test_empty_body_does_not_create(self, client, admin_user, unit_a, leasing_note):
        client.force_login(admin_user)
        client.post("/dashboard/leasing-notes/unit-notes/add/", {
            "leasing_note_id": leasing_note.pk,
            "unit_id": unit_a.pk,
            "body": "   ",
            "return_to": f"/dashboard/leasing-notes/{leasing_note.pk}/",
        })
        assert UnitNote.objects.count() == 0


class TestUnitNotePinView:
    def test_toggle_pin(self, client, admin_user, unit_a):
        un = UnitNote.objects.create(unit=unit_a, author=admin_user, body="Note.", is_pinned=False)
        client.force_login(admin_user)
        resp = client.post(f"/dashboard/leasing-notes/unit-notes/{un.pk}/pin/", {
            "return_to": "/dashboard/leasing-notes/",
        })
        assert resp.status_code == 302
        un.refresh_from_db()
        assert un.is_pinned is True

        # Toggle back
        client.post(f"/dashboard/leasing-notes/unit-notes/{un.pk}/pin/", {
            "return_to": "/dashboard/leasing-notes/",
        })
        un.refresh_from_db()
        assert un.is_pinned is False


class TestUnitNoteToggleIncludeView:
    def test_toggle_include(self, client, admin_user, unit_a):
        un = UnitNote.objects.create(unit=unit_a, author=admin_user, body="Note.", include_in_owner_email=False)
        client.force_login(admin_user)
        client.post(f"/dashboard/leasing-notes/unit-notes/{un.pk}/toggle-include/", {
            "return_to": "/dashboard/leasing-notes/",
        })
        un.refresh_from_db()
        assert un.include_in_owner_email is True


class TestUnitNoteArchiveView:
    def test_archive(self, client, admin_user, unit_a):
        un = UnitNote.objects.create(unit=unit_a, author=admin_user, body="Note.")
        client.force_login(admin_user)
        client.post(f"/dashboard/leasing-notes/unit-notes/{un.pk}/archive/", {
            "return_to": "/dashboard/leasing-notes/",
        })
        un.refresh_from_db()
        assert un.archived_at is not None


class TestBadReturnTo:
    def test_external_url_falls_back(self, client, admin_user, unit_a):
        un = UnitNote.objects.create(unit=unit_a, author=admin_user, body="Note.")
        client.force_login(admin_user)
        resp = client.post(f"/dashboard/leasing-notes/unit-notes/{un.pk}/pin/", {
            "return_to": "https://evil.com/steal",
        })
        assert resp.status_code == 302
        # Should redirect to the fallback, not the evil URL
        assert "evil.com" not in resp["Location"]

    def test_missing_return_to_falls_back(self, client, admin_user, unit_a):
        un = UnitNote.objects.create(unit=unit_a, author=admin_user, body="Note.")
        client.force_login(admin_user)
        resp = client.post(f"/dashboard/leasing-notes/unit-notes/{un.pk}/pin/")
        assert resp.status_code == 302
        assert "/dashboard/leasing-notes/" in resp["Location"]


class TestDetailViewIncludesNotes:
    def test_pinned_notes_in_context(self, client, admin_user, unit_a, leasing_note):
        UnitNote.objects.create(unit=unit_a, author=admin_user, body="Pinned.", is_pinned=True)
        client.force_login(admin_user)
        resp = client.get(f"/dashboard/leasing-notes/{leasing_note.pk}/")
        assert resp.status_code == 200
        assert "Pinned." in resp.content.decode()
        assert resp.context["has_any_pinned"] is True

    def test_archived_notes_excluded(self, client, admin_user, unit_a, leasing_note):
        UnitNote.objects.create(
            unit=unit_a, author=admin_user, body="Archived.",
            is_pinned=True, archived_at=timezone.now(),
        )
        client.force_login(admin_user)
        resp = client.get(f"/dashboard/leasing-notes/{leasing_note.pk}/")
        assert resp.context["has_any_pinned"] is False


# ---------------------------------------------------------------------------
# Fix 1 — no nested <form> tags in the detail page
# ---------------------------------------------------------------------------


class TestNoNestedForms:
    """Ensure no <form> tag is nested inside another <form> in the rendered HTML."""

    def test_no_form_inside_form(self, client, admin_user, unit_a, leasing_note):
        """Render detail page with team notes and verify no nested forms."""
        UnitNote.objects.create(unit=unit_a, author=admin_user, body="Test note.")
        client.force_login(admin_user)
        resp = client.get(f"/dashboard/leasing-notes/{leasing_note.pk}/")
        assert resp.status_code == 200

        from html.parser import HTMLParser

        class FormNestingChecker(HTMLParser):
            def __init__(self):
                super().__init__()
                self.form_depth = 0
                self.max_depth = 0

            def handle_starttag(self, tag, attrs):
                if tag == "form":
                    self.form_depth += 1
                    self.max_depth = max(self.max_depth, self.form_depth)

            def handle_endtag(self, tag):
                if tag == "form":
                    self.form_depth = max(self.form_depth - 1, 0)

        checker = FormNestingChecker()
        checker.feed(resp.content.decode())
        assert checker.max_depth <= 1, (
            f"Found nested <form> tags (max depth {checker.max_depth}). "
            "Team note action forms must not be inside the edit form."
        )


# ---------------------------------------------------------------------------
# Fix 2 — multi-line team note collapsed in prompt
# ---------------------------------------------------------------------------


class TestTeamNoteWhitespaceCollapsing:
    def test_multiline_note_collapsed_to_single_line(self):
        ctx = _make_unit_context(1, "100 Main St", team_notes=[
            "Line one.\nLine two.\n\nLine three.",
        ])
        prompt = build_leasing_prompt(
            "Test", [ctx], date(2026, 11, 17), date(2026, 11, 23),
        )
        for line in prompt.split("\n"):
            if "Team note:" in line:
                assert "Line one. Line two. Line three." in line
                break
        else:
            pytest.fail("Team note line not found in prompt")

    def test_tabs_and_spaces_collapsed(self):
        ctx = _make_unit_context(1, "100 Main St", team_notes=[
            "word1  \t  word2\n\n\nword3",
        ])
        prompt = build_leasing_prompt(
            "Test", [ctx], date(2026, 11, 17), date(2026, 11, 23),
        )
        for line in prompt.split("\n"):
            if "Team note:" in line:
                assert "word1 word2 word3" in line
                break
        else:
            pytest.fail("Team note line not found in prompt")


# ---------------------------------------------------------------------------
# Fix 3 — non-numeric unit_id returns 400
# ---------------------------------------------------------------------------


class TestUnitNoteAddBadUnitId:
    def test_non_numeric_unit_id_returns_400(self, client, admin_user, leasing_note):
        client.force_login(admin_user)
        resp = client.post("/dashboard/leasing-notes/unit-notes/add/", {
            "leasing_note_id": leasing_note.pk,
            "unit_id": "abc",
            "body": "Should fail.",
            "return_to": f"/dashboard/leasing-notes/{leasing_note.pk}/",
        })
        assert resp.status_code == 400
        assert UnitNote.objects.count() == 0

    def test_empty_unit_id_redirects(self, client, admin_user, leasing_note):
        """Empty unit_id hits the early-exit (not body or not unit_id) before int()."""
        client.force_login(admin_user)
        resp = client.post("/dashboard/leasing-notes/unit-notes/add/", {
            "leasing_note_id": leasing_note.pk,
            "unit_id": "",
            "body": "Should redirect.",
            "return_to": f"/dashboard/leasing-notes/{leasing_note.pk}/",
        })
        assert resp.status_code == 302
