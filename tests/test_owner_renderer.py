"""
Tests for the owner-facing text→HTML renderer (_render_owner_notes_html),
_strip_own_date_phrase, display_unit_number, and readiness checks.
"""

from datetime import date

import pytest

from comms.services import _render_owner_notes_html, _strip_own_date_phrase
from integrations.utils import display_unit_number


class TestRenderOwnerNotesHtml:
    """Tests for the structure-aware text→HTML renderer."""

    def test_intro_paragraph_renders(self):
        text = "Everything ran smoothly this month."
        html = _render_owner_notes_html(text)
        assert "<p " in html
        assert "Everything ran smoothly this month." in html
        assert "Georgia" in html  # font family

    def test_dated_timeline_row(self):
        text = "Intro.\n\n- Dec 3: Lease signed for a new 12-month term."
        html = _render_owner_notes_html(text)
        assert "<table" in html
        assert "Dec 3" in html
        assert "Lease signed" in html
        # Date and story should be in separate <td> cells
        assert "<td " in html

    def test_undated_line_survives(self):
        """A bullet line with no date prefix renders as a row, never dropped."""
        text = "- Lease signed for a new 12-month term."
        html = _render_owner_notes_html(text)
        assert "Lease signed for a new 12-month term." in html
        assert "<table" in html

    def test_hand_edited_line_no_date_survives(self):
        """A hand-added line without '- ' prefix renders, never dropped."""
        text = (
            "Intro paragraph.\n\n"
            "- Dec 3: First event.\n"
            "Hand-added update by admin."
        )
        html = _render_owner_notes_html(text)
        assert "Hand-added update by admin." in html
        assert "First event." in html

    def test_still_open_heading(self):
        """'What We're Watching:' block renders with 'Still open' heading."""
        text = (
            "Intro.\n\n"
            "What We're Watching:\n"
            "- Furnace replacement pending vendor schedule."
        )
        html = _render_owner_notes_html(text)
        assert "Still open" in html
        assert "What We" not in html  # original heading replaced
        assert "Furnace replacement" in html
        assert "<li " in html

    def test_no_duplicate_portfolio_h2(self):
        """Rendered HTML contains zero <h2> tags — financials owns that heading."""
        text = (
            "Intro paragraph.\n\n"
            "- Dec 3: Event one.\n"
            "- Dec 10: Event two.\n\n"
            "What We're Watching:\n"
            "- Open item."
        )
        html = _render_owner_notes_html(text)
        assert "<h2" not in html

    def test_empty_text_returns_empty(self):
        assert _render_owner_notes_html("") == ""
        assert _render_owner_notes_html(None) == ""
        assert _render_owner_notes_html("   ") == ""

    def test_multiple_dated_lines_in_order(self):
        text = "- Dec 3: First.\n- Dec 10: Second.\n- Dec 15: Third."
        html = _render_owner_notes_html(text)
        # All three events present
        assert "First." in html
        assert "Second." in html
        assert "Third." in html
        # Rendered as table rows
        assert html.count("<tr>") == 3

    def test_mixed_dated_and_undated_bullets(self):
        text = "- Dec 3: Dated event.\n- Undated event."
        html = _render_owner_notes_html(text)
        assert "Dated event." in html
        assert "Undated event." in html
        assert html.count("<tr>") == 2

    def test_process_name_not_in_output(self):
        """A generated_note text never contains raw LeadSimple process names."""
        text = (
            "We completed the move-out process.\n\n"
            "- Dec 3: Keys returned and unit inspected."
        )
        html = _render_owner_notes_html(text)
        # No raw process names like "Moved Out Still Paying for ..."
        assert "Moved Out Still Paying" not in html
        assert "process" not in html.lower() or "process" in text.lower()

    def test_statement_note_renders_as_undated_paragraph(self):
        """Statement note (plain paragraph) renders as <p>, not in a table."""
        from comms.services import STATEMENT_NOTE_LINE

        text = (
            "Busy month.\n\n"
            "- Dec 3: Sink was repaired.\n\n"
            f"{STATEMENT_NOTE_LINE}\n\n"
            "What We're Watching:\n- Roof inspection pending."
        )
        html = _render_owner_notes_html(text)
        # Statement note is in a <p>, not in a <td>
        assert f"<p " in html
        assert STATEMENT_NOTE_LINE in html
        # Must NOT be in a table row (no date column)
        import re
        td_matches = re.findall(r"<td[^>]*>([^<]*)</td>", html)
        for m in td_matches:
            assert STATEMENT_NOTE_LINE not in m


class TestStripOwnDatePhrase:
    """Tests for redundant own-date stripping."""

    def test_strip_own_date_redundant(self):
        """'repaired on December 3rd.' under Dec 3 → strip the date phrase."""
        result = _strip_own_date_phrase(
            "Furnace repaired on December 3rd.", "2026-12-03"
        )
        assert "December 3rd" not in result
        assert "Furnace repaired" in result

    def test_strip_own_date_preserves_scheduled(self):
        """A scheduled date for a DIFFERENT day is never stripped."""
        result = _strip_own_date_phrase(
            "Furnace repaired, next visit scheduled January 15.",
            "2026-12-03",
        )
        assert "January 15" in result

    def test_strip_abbreviated_date(self):
        result = _strip_own_date_phrase(
            "Lease signed on Dec 3.", "2026-12-03"
        )
        assert "Dec 3" not in result
        assert "Lease signed" in result

    def test_no_date_returns_unchanged(self):
        result = _strip_own_date_phrase("Just a plain line.", "")
        assert result == "Just a plain line."

    def test_none_date_returns_unchanged(self):
        result = _strip_own_date_phrase("Plain line.", None)
        assert result == "Plain line."

    def test_different_date_not_stripped(self):
        """A date that doesn't match date_str is preserved."""
        result = _strip_own_date_phrase(
            "Completed on January 15.", "2026-12-03"
        )
        assert "January 15" in result


class TestDisplayUnitNumber:
    """Tests for display_unit_number."""

    def test_returns_raw_value_unchanged(self):
        """Unit prefix is NOT stripped — 'Unit 3' stays 'Unit 3'."""
        assert display_unit_number("Unit 3") == "Unit 3"

    def test_suppresses_address_echo(self):
        """Unit number that equals the address returns empty."""
        assert display_unit_number("32 2nd Street", "32 2nd Street") == ""

    def test_suppresses_address_echo_case_insensitive(self):
        assert display_unit_number("195 Terrace Drive", "195 terrace drive") == ""

    def test_empty_raw_returns_empty(self):
        assert display_unit_number("") == ""
        assert display_unit_number(None) == ""

    def test_real_unit_with_address(self):
        """A real unit number is returned even when address is provided."""
        assert display_unit_number("Unit 3", "26 Reid St") == "Unit 3"

    def test_no_address_returns_raw(self):
        assert display_unit_number("Apt B") == "Apt B"


@pytest.mark.django_db
class TestRecipientReadiness:
    """Recipient is not ready when approved_generated_note is empty."""

    def test_approved_status_but_empty_text_is_not_ready(self):
        """A note with status='approved' but blank approved_generated_note
        makes the recipient NOT ready in both get_recipients_for_period
        and assemble_owner_email."""
        from accounts.models import User  # noqa: local import for test isolation
        from comms.models import PortfolioMonthlyNote
        from comms.services import get_recipients_for_period, assemble_owner_email
        from core.models import Owner, Portfolio, Property, Unit

        portfolio = Portfolio.objects.create(rentvine_id=900, name="Readiness Test")
        prop = Property.objects.create(
            portfolio=portfolio, rentvine_id=900,
            address_line_1="1 Test St", city="Testville", state="NC",
            postal_code="28801",
        )
        Unit.objects.create(
            property=prop, rentvine_id=900, unit_number="",
            is_active=True,
        )
        owner = Owner.objects.create(
            rentvine_contact_id=900, name="Ready Owner",
            first_name="Ready", email="readiness@example.com", is_active=True,
        )
        owner.portfolios.add(portfolio)

        period_start = date(2026, 11, 1)
        PortfolioMonthlyNote.objects.create(
            portfolio=portfolio, period_type="monthly",
            period_start=period_start, period_end=date(2026, 11, 30),
            financials_html="<p>fin</p>", notes_html="<p>notes</p>",
            generated_note="November was quiet.",
            approved_generated_note="",   # <-- empty despite approved status
            status="approved",
        )

        # get_recipients_for_period must report all_approved=False
        recips = get_recipients_for_period(period_start, period_type="monthly")
        match = [r for r in recips if r["recipient_email"] == "readiness@example.com"]
        assert len(match) == 1
        assert match[0]["all_approved"] is False

        # assemble_owner_email must also report all_approved=False
        assembled = assemble_owner_email("readiness@example.com", period_start)
        assert assembled["all_approved"] is False
        assert assembled["notes_html"] == ""

    def test_send_400_names_portfolio_missing_approved_text(self, client):
        """POST send returns 400 with the portfolio name when approved text is empty."""
        from accounts.models import User
        from accounting.models import PortfolioStatement
        from comms.models import PortfolioMonthlyNote
        from core.models import Owner, Portfolio, Property, Unit

        admin = User.objects.create_user(
            username="gating_admin", email="ga@vesta.com",
            password="pass", role="admin",
        )
        client.force_login(admin)

        portfolio = Portfolio.objects.create(rentvine_id=901, name="Gating Port")
        prop = Property.objects.create(
            portfolio=portfolio, rentvine_id=901,
            address_line_1="2 Test St", city="Testville", state="NC",
            postal_code="28801",
        )
        Unit.objects.create(
            property=prop, rentvine_id=901, unit_number="", is_active=True,
        )
        owner = Owner.objects.create(
            rentvine_contact_id=901, name="Gate Owner",
            first_name="Gate", email="gating@example.com", is_active=True,
        )
        owner.portfolios.add(portfolio)

        period_start = date(2026, 11, 1)
        period_end = date(2026, 11, 30)

        # Statement must exist so the send endpoint reaches the all_approved gate
        PortfolioStatement.objects.create(
            portfolio=portfolio, rentvine_statement_id=9901,
            period_start=period_start, period_end=period_end,
            beginning_balance=0, total_income=1000, total_expenses=500,
            total_adjustments=0, ending_balance=500, total_distribution=500,
            status="2",
        )

        PortfolioMonthlyNote.objects.create(
            portfolio=portfolio, period_type="monthly",
            period_start=period_start, period_end=period_end,
            financials_html="<p>fin</p>", notes_html="<p>notes</p>",
            generated_note="November was quiet.",
            approved_generated_note="",   # empty despite approved status
            status="approved",
        )

        resp = client.post(
            "/api/reports/owner-sends/recipients/gating@example.com/send?month=2026-11"
        )
        assert resp.status_code == 400
        data = resp.json()
        assert "Gating Port" in data.get("gating_portfolios", [])
