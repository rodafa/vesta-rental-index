"""
Tests for the prior weekly notes selector and its integration into the
leasing note detail view.
"""

from datetime import date

import pytest

from accounts.models import User
from core.models import Portfolio
from leasing.models import PortfolioLeasingNote
from leasing.selectors import get_prior_weekly_notes


pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def portfolio():
    return Portfolio.objects.create(rentvine_id=1, name="Test Portfolio")


@pytest.fixture
def other_portfolio():
    return Portfolio.objects.create(rentvine_id=2, name="Other Portfolio")


@pytest.fixture
def admin_user():
    return User.objects.create_user(
        username="admin", email="admin@vesta.com",
        password="testpass", role="admin",
    )


def _make_note(portfolio, period_start, period_end, status="approved",
               is_edited=False, notes_html="<p>Note content.</p>"):
    return PortfolioLeasingNote.objects.create(
        portfolio=portfolio,
        period_type="weekly",
        period_start=period_start,
        period_end=period_end,
        status=status,
        is_edited=is_edited,
        notes_html=notes_html,
    )


# ---------------------------------------------------------------------------
# Selector tests
# ---------------------------------------------------------------------------


class TestGetPriorWeeklyNotes:
    def test_returns_approved_notes_newest_first(self, portfolio):
        _make_note(portfolio, date(2026, 11, 3), date(2026, 11, 9))
        _make_note(portfolio, date(2026, 11, 10), date(2026, 11, 16))
        _make_note(portfolio, date(2026, 11, 17), date(2026, 11, 23))

        result = get_prior_weekly_notes(portfolio.id, date(2026, 11, 24))

        assert len(result) == 3
        assert result[0]["period_start"] == date(2026, 11, 17)
        assert result[1]["period_start"] == date(2026, 11, 10)
        assert result[2]["period_start"] == date(2026, 11, 3)

    def test_excludes_drafts(self, portfolio):
        _make_note(portfolio, date(2026, 11, 3), date(2026, 11, 9),
                   status="draft")
        _make_note(portfolio, date(2026, 11, 10), date(2026, 11, 16),
                   status="approved")

        result = get_prior_weekly_notes(portfolio.id, date(2026, 11, 24))

        assert len(result) == 1
        assert result[0]["period_start"] == date(2026, 11, 10)

    def test_excludes_current_week(self, portfolio):
        _make_note(portfolio, date(2026, 11, 17), date(2026, 11, 23))
        _make_note(portfolio, date(2026, 11, 10), date(2026, 11, 16))

        # current_period_start matches the Nov 17 note exactly
        result = get_prior_weekly_notes(portfolio.id, date(2026, 11, 17))

        assert len(result) == 1
        assert result[0]["period_start"] == date(2026, 11, 10)

    def test_limit_caps_results(self, portfolio):
        from datetime import timedelta
        base = date(2026, 9, 7)
        for week_num in range(6):
            start = base + timedelta(weeks=week_num)
            end = start + timedelta(days=6)
            _make_note(portfolio, start, end)

        result = get_prior_weekly_notes(
            portfolio.id, date(2026, 11, 24), limit=4,
        )

        assert len(result) == 4

    def test_custom_limit(self, portfolio):
        from datetime import timedelta
        base = date(2026, 9, 7)
        for week_num in range(6):
            start = base + timedelta(weeks=week_num)
            end = start + timedelta(days=6)
            _make_note(portfolio, start, end)

        result = get_prior_weekly_notes(
            portfolio.id, date(2026, 11, 24), limit=2,
        )

        assert len(result) == 2

    def test_empty_history(self, portfolio):
        result = get_prior_weekly_notes(portfolio.id, date(2026, 11, 24))
        assert result == []

    def test_is_edited_flag_propagated(self, portfolio):
        _make_note(portfolio, date(2026, 11, 10), date(2026, 11, 16),
                   is_edited=True)
        _make_note(portfolio, date(2026, 11, 3), date(2026, 11, 9),
                   is_edited=False)

        result = get_prior_weekly_notes(portfolio.id, date(2026, 11, 24))

        assert result[0]["is_edited"] is True
        assert result[1]["is_edited"] is False

    def test_notes_html_returned(self, portfolio):
        _make_note(portfolio, date(2026, 11, 10), date(2026, 11, 16),
                   notes_html="<p>Edited content here.</p>")

        result = get_prior_weekly_notes(portfolio.id, date(2026, 11, 24))

        assert result[0]["notes_html"] == "<p>Edited content here.</p>"

    def test_other_portfolio_excluded(self, portfolio, other_portfolio):
        _make_note(portfolio, date(2026, 11, 10), date(2026, 11, 16))
        _make_note(other_portfolio, date(2026, 11, 10), date(2026, 11, 16))

        result = get_prior_weekly_notes(portfolio.id, date(2026, 11, 24))

        assert len(result) == 1

    def test_monthly_notes_excluded(self, portfolio):
        """Only weekly notes are returned, not monthly."""
        _make_note(portfolio, date(2026, 11, 10), date(2026, 11, 16))
        # Create a monthly note manually
        PortfolioLeasingNote.objects.create(
            portfolio=portfolio,
            period_type="monthly",
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
            status="approved",
            notes_html="<p>Monthly note.</p>",
        )

        result = get_prior_weekly_notes(portfolio.id, date(2026, 11, 24))

        assert len(result) == 1
        assert result[0]["period_start"] == date(2026, 11, 10)


# ---------------------------------------------------------------------------
# View integration tests
# ---------------------------------------------------------------------------


class TestLeaseNoteDetailPriorNotes:
    def test_prior_notes_in_context(self, client, admin_user, portfolio):
        prior = _make_note(portfolio, date(2026, 11, 10), date(2026, 11, 16))
        current = _make_note(portfolio, date(2026, 11, 17), date(2026, 11, 23),
                             status="draft")

        client.force_login(admin_user)
        resp = client.get(f"/dashboard/leasing-notes/{current.pk}/")

        assert resp.status_code == 200
        ctx_prior = resp.context["prior_notes"]
        assert len(ctx_prior) == 1
        assert ctx_prior[0]["period_start"] == date(2026, 11, 10)

    def test_prior_notes_empty_state_rendered(self, client, admin_user, portfolio):
        current = _make_note(portfolio, date(2026, 11, 17), date(2026, 11, 23),
                             status="draft")

        client.force_login(admin_user)
        resp = client.get(f"/dashboard/leasing-notes/{current.pk}/")

        assert resp.status_code == 200
        assert "No previous notes." in resp.content.decode()

    def test_edited_badge_rendered(self, client, admin_user, portfolio):
        _make_note(portfolio, date(2026, 11, 10), date(2026, 11, 16),
                   is_edited=True)
        current = _make_note(portfolio, date(2026, 11, 17), date(2026, 11, 23),
                             status="draft")

        client.force_login(admin_user)
        resp = client.get(f"/dashboard/leasing-notes/{current.pk}/")

        html = resp.content.decode()
        # The prior-week section should contain the Edited badge
        assert "Edited" in html
        # Verify the badge appears inside a prior-week details block
        assert "prior-week" in html

    def test_first_prior_note_expanded(self, client, admin_user, portfolio):
        _make_note(portfolio, date(2026, 11, 3), date(2026, 11, 9))
        _make_note(portfolio, date(2026, 11, 10), date(2026, 11, 16))
        current = _make_note(portfolio, date(2026, 11, 17), date(2026, 11, 23),
                             status="draft")

        client.force_login(admin_user)
        resp = client.get(f"/dashboard/leasing-notes/{current.pk}/")

        html = resp.content.decode()
        # First <details> should have 'open', second should not
        # Find all prior-week details blocks
        import re
        details_blocks = re.findall(
            r'<details class="prior-week"([^>]*)>', html,
        )
        assert len(details_blocks) == 2
        assert "open" in details_blocks[0]
        assert "open" not in details_blocks[1]
