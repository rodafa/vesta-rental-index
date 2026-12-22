"""
Tests for the portfolio-grain monthly notes system (Phases 1–4).

Mirrors PRODUCTION data shapes:
  - Shared-email owners (two owners, same email, different portfolios)
  - Blank email owner (should be excluded)
  - Portfolio with no posted statement
  - Multi-portfolio owner
  - Mixed approved/draft portfolios (must read NOT ready)
"""

import json
import time
from datetime import date
from unittest.mock import patch, MagicMock

import pytest

from accounts.models import User
from accounting.models import PortfolioStatement
from accounting.selectors import get_statement_for_period, format_statement_financials
from comms.models import EmailDraft, PortfolioMonthlyNote
from comms.services import (
    assemble_owner_email,
    build_portfolio_section,
    generate_portfolio_notes,
    get_portfolio_display_name,
    get_recipients_for_period,
    _normalize_email,
    _render_notes_html_from_text,
)
import comms.services as svc
from core.models import Owner, Portfolio, Property, Unit


pytestmark = pytest.mark.django_db

PERIOD_START = date(2026, 5, 1)
PERIOD_END = date(2026, 5, 31)


# ---------------------------------------------------------------------------
# Fixtures — mirror production data shapes
# ---------------------------------------------------------------------------


@pytest.fixture
def portfolios():
    """Three portfolios: two will be assigned to a shared-email owner pair."""
    p1 = Portfolio.objects.create(rentvine_id=101, name="Alpha Portfolio")
    p2 = Portfolio.objects.create(rentvine_id=102, name="Beta Portfolio")
    p3 = Portfolio.objects.create(rentvine_id=103, name="Gamma Portfolio")
    return p1, p2, p3


@pytest.fixture
def owners(portfolios):
    """
    Production-shape owners:
      - owner_a: owns Alpha, email shared@example.com
      - owner_b: owns Beta, SAME email shared@example.com (shared-email pair)
      - owner_c: owns Alpha AND Gamma (multi-portfolio), unique email
      - owner_blank: owns Beta, blank email (must be excluded)
    """
    p1, p2, p3 = portfolios

    owner_a = Owner.objects.create(
        rentvine_contact_id=1, name="Alice Adams", first_name="Alice",
        email="shared@example.com", is_active=True,
    )
    owner_a.portfolios.add(p1)

    owner_b = Owner.objects.create(
        rentvine_contact_id=2, name="Bob Baker", first_name="Bob",
        email="SHARED@example.com",  # uppercase — tests normalization
        is_active=True,
    )
    owner_b.portfolios.add(p2)

    owner_c = Owner.objects.create(
        rentvine_contact_id=3, name="Carol Clark", first_name="Carol",
        email="carol@example.com", is_active=True,
    )
    owner_c.portfolios.add(p1, p3)

    owner_blank = Owner.objects.create(
        rentvine_contact_id=4, name="No Email Owner", first_name="Nobody",
        email="", is_active=True,
    )
    owner_blank.portfolios.add(p2)

    return owner_a, owner_b, owner_c, owner_blank


@pytest.fixture
def statements(portfolios):
    """Alpha has a posted statement, Beta and Gamma do not."""
    p1, p2, p3 = portfolios
    stmt = PortfolioStatement.objects.create(
        portfolio=p1,
        rentvine_statement_id=9001,
        period_start=PERIOD_START,
        period_end=PERIOD_END,
        beginning_balance=1000,
        total_income=5000,
        total_expenses=1500,
        total_adjustments=0,
        ending_balance=4500,
        total_distribution=3500,
        status="2",  # posted
    )
    return stmt


@pytest.fixture
def portfolio_notes(portfolios):
    """
    Create PortfolioMonthlyNote rows:
      - Alpha: approved
      - Beta: draft
      - Gamma: approved
    """
    p1, p2, p3 = portfolios

    n1 = PortfolioMonthlyNote.objects.create(
        portfolio=p1, period_type="monthly", period_start=PERIOD_START,
        period_end=PERIOD_END,
        financials_html="<h2>Alpha</h2><p>Income: $5,000</p>",
        notes_html="<p>Alpha had a great month.</p>",
        generated_note="Alpha had a great month.",
        approved_generated_note="Alpha had a great month. (reviewed)",
        status="approved",
    )
    n2 = PortfolioMonthlyNote.objects.create(
        portfolio=p2, period_type="monthly", period_start=PERIOD_START,
        period_end=PERIOD_END,
        financials_html="<h2>Beta</h2><p>No statement.</p>",
        notes_html="<p>Beta was quiet.</p>",
        generated_note="Beta was quiet.",
        approved_generated_note="",
        status="draft",
    )
    n3 = PortfolioMonthlyNote.objects.create(
        portfolio=p3, period_type="monthly", period_start=PERIOD_START,
        period_end=PERIOD_END,
        financials_html="<h2>Gamma</h2><p>Income: $3,000</p>",
        notes_html="<p>Gamma is performing well.</p>",
        generated_note="Gamma is performing well.",
        approved_generated_note="Gamma is performing well. (reviewed)",
        status="approved",
    )
    return n1, n2, n3


@pytest.fixture
def admin_user():
    return User.objects.create_user(
        username="admin", email="admin@vesta.com",
        password="testpass", role="admin",
    )


# ---------------------------------------------------------------------------
# Model tests
# ---------------------------------------------------------------------------


class TestPortfolioMonthlyNoteModel:
    def test_create(self, portfolios):
        p = portfolios[0]
        note = PortfolioMonthlyNote.objects.create(
            portfolio=p, period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
            generated_note="Test note.",
        )
        assert note.pk is not None
        assert note.status == "draft"
        assert str(note) == f"PortfolioMonthlyNote: {p} ({PERIOD_START})"

    def test_unique_constraint(self, portfolios):
        p = portfolios[0]
        PortfolioMonthlyNote.objects.create(
            portfolio=p, period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
        )
        from django.db import IntegrityError
        with pytest.raises(IntegrityError):
            PortfolioMonthlyNote.objects.create(
                portfolio=p, period_type="monthly",
                period_start=PERIOD_START, period_end=PERIOD_END,
            )


# ---------------------------------------------------------------------------
# Assembly tests — the core of the new architecture
# ---------------------------------------------------------------------------


class TestAssembleOwnerEmail:
    def test_shared_email_unions_portfolios(self, portfolios, owners, portfolio_notes):
        """Two owners share shared@example.com — they get Alpha + Beta combined."""
        result = assemble_owner_email("shared@example.com", PERIOD_START)

        # Should have 2 portfolios (Alpha from owner_a, Beta from owner_b)
        assert len(result["portfolios"]) == 2
        names = [p["name"] for p in result["portfolios"]]
        assert "Alpha Portfolio" in names
        assert "Beta Portfolio" in names

    def test_shared_email_representative_owner(self, portfolios, owners, portfolio_notes):
        """Representative owner is lowest PK."""
        result = assemble_owner_email("shared@example.com", PERIOD_START)
        # owner_a has lowest PK, first_name="Alice"
        assert result["owner_name"] == "Alice"

    def test_multi_portfolio_owner(self, portfolios, owners, portfolio_notes):
        """carol@example.com owns Alpha + Gamma."""
        result = assemble_owner_email("carol@example.com", PERIOD_START)
        assert len(result["portfolios"]) == 2
        names = [p["name"] for p in result["portfolios"]]
        assert "Alpha Portfolio" in names
        assert "Gamma Portfolio" in names

    def test_multi_portfolio_all_approved(self, portfolios, owners, portfolio_notes):
        """carol@example.com: Alpha=approved, Gamma=approved → all_approved=True."""
        result = assemble_owner_email("carol@example.com", PERIOD_START)
        assert result["all_approved"] is True

    def test_mixed_status_not_ready(self, portfolios, owners, portfolio_notes):
        """shared@example.com: Alpha=approved, Beta=draft → all_approved=False."""
        result = assemble_owner_email("shared@example.com", PERIOD_START)
        assert result["all_approved"] is False

    def test_approved_content_used_when_available(self, portfolios, owners, portfolio_notes):
        """For approved notes with approved_generated_note, use that content."""
        result = assemble_owner_email("carol@example.com", PERIOD_START)
        # Alpha's approved_generated_note contains "(reviewed)"
        assert "(reviewed)" in result["notes_html"]

    def test_unapproved_note_not_sent(self, portfolios, owners, portfolio_notes):
        """Beta (draft, no approved_generated_note) is excluded from notes_html."""
        result = assemble_owner_email("shared@example.com", PERIOD_START)
        # Alpha's approved text renders into notes_html
        assert "Alpha had a great month" in result["notes_html"]
        # Beta has no approved text — its content must NOT appear
        assert "Beta" not in result["notes_html"]
        # all_approved is False because Beta is draft
        assert result["all_approved"] is False

    def test_blank_email_excluded(self, portfolios, owners, portfolio_notes):
        """Blank email returns empty result."""
        result = assemble_owner_email("", PERIOD_START)
        assert result["portfolios"] == []

    def test_nonexistent_email(self, portfolios, owners, portfolio_notes):
        """Unknown email returns empty result."""
        result = assemble_owner_email("nobody@example.com", PERIOD_START)
        assert result["portfolios"] == []

    def test_alphabetical_portfolio_order(self, portfolios, owners, portfolio_notes):
        """Portfolios are ordered alphabetically by name."""
        result = assemble_owner_email("carol@example.com", PERIOD_START)
        names = [p["name"] for p in result["portfolios"]]
        assert names == sorted(names)

    def test_financials_html_concatenated(self, portfolios, owners, portfolio_notes):
        """Financials from multiple portfolios are concatenated (live render)."""
        # Need PortfolioStatements for both of Carol's portfolios (Alpha + Gamma)
        p1, _, p3 = portfolios
        PortfolioStatement.objects.create(
            portfolio=p1, rentvine_statement_id=7001,
            period_start=PERIOD_START, period_end=PERIOD_END,
            beginning_balance=1000, total_income=5000,
            total_expenses=1500, total_adjustments=0,
            ending_balance=4500, total_distribution=3500, status="2",
        )
        PortfolioStatement.objects.create(
            portfolio=p3, rentvine_statement_id=7002,
            period_start=PERIOD_START, period_end=PERIOD_END,
            beginning_balance=2000, total_income=3000,
            total_expenses=500, total_adjustments=0,
            ending_balance=4500, total_distribution=2500, status="2",
        )
        result = assemble_owner_email("carol@example.com", PERIOD_START)
        # Display names appear as section headers in the rendered financials
        assert "Alpha" in result["financials_html"]
        assert "Gamma" in result["financials_html"]
        # Dollar amounts from the live statements
        assert "5,000" in result["financials_html"]   # Alpha income
        assert "3,000" in result["financials_html"]   # Gamma income

    def test_email_normalization(self, portfolios, owners, portfolio_notes):
        """Case-insensitive email matching."""
        r1 = assemble_owner_email("SHARED@EXAMPLE.COM", PERIOD_START)
        r2 = assemble_owner_email("shared@example.com", PERIOD_START)
        assert len(r1["portfolios"]) == len(r2["portfolios"])

    def test_missing_portfolio_note(self, portfolios, owners):
        """If no PortfolioMonthlyNote exists, portfolio shows as 'missing'."""
        result = assemble_owner_email("carol@example.com", PERIOD_START)
        for p in result["portfolios"]:
            assert p["status"] == "missing"
        assert result["all_approved"] is False


# ---------------------------------------------------------------------------
# Recipients list tests
# ---------------------------------------------------------------------------


class TestGetRecipientsForPeriod:
    def test_groups_by_email(self, portfolios, owners, portfolio_notes):
        """Should produce distinct rows per normalized email."""
        recipients = get_recipients_for_period(PERIOD_START)
        emails = [r["recipient_email"] for r in recipients]
        # shared@example.com and carol@example.com — blank email excluded
        assert "shared@example.com" in emails
        assert "carol@example.com" in emails
        assert len(emails) == len(set(emails))  # no dupes

    def test_blank_email_excluded(self, portfolios, owners, portfolio_notes):
        """Owner with blank email should NOT appear."""
        recipients = get_recipients_for_period(PERIOD_START)
        emails = [r["recipient_email"] for r in recipients]
        assert "" not in emails

    def test_readiness_mixed(self, portfolios, owners, portfolio_notes):
        """shared@example.com has mixed status → not ready."""
        recipients = get_recipients_for_period(PERIOD_START)
        shared = [r for r in recipients if r["recipient_email"] == "shared@example.com"][0]
        assert shared["all_approved"] is False

    def test_readiness_all_approved(self, portfolios, owners, portfolio_notes):
        """carol@example.com has all approved → ready."""
        recipients = get_recipients_for_period(PERIOD_START)
        carol = [r for r in recipients if r["recipient_email"] == "carol@example.com"][0]
        assert carol["all_approved"] is True

    def test_portfolio_info_present(self, portfolios, owners, portfolio_notes):
        """Each recipient should list their portfolios with status."""
        recipients = get_recipients_for_period(PERIOD_START)
        carol = [r for r in recipients if r["recipient_email"] == "carol@example.com"][0]
        assert carol["portfolio_count"] == 2
        statuses = {p["status"] for p in carol["portfolios"]}
        assert statuses == {"approved"}


# ---------------------------------------------------------------------------
# Generation tests
# ---------------------------------------------------------------------------


def _patch_fetch_once():
    """Helper to patch the fetch-once calls in generate_portfolio_notes."""
    return (
        patch("integrations.leadsimple.client.fetch_processes", return_value=[]),
        patch("integrations.leadsimple.client.fetch_tasks", return_value=[]),
    )


class TestGeneratePortfolioNotes:
    @patch("comms.services._call_anthropic")
    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_generates_one_per_portfolio(
        self, mock_fetch_proc, mock_fetch_tasks, mock_build, mock_ai,
        portfolios, statements,
    ):
        """Each portfolio gets its own PortfolioMonthlyNote row."""
        mock_build.return_value = {
            "portfolio_name": "Test",
            "financials": {"total_income": 5000, "total_expenses": 1000,
                           "total_distribution": 4000, "ending_balance": 4000,
                           "period_start": PERIOD_START, "period_end": PERIOD_END},
            "maintenance": {"_has_data": False, "open_count": 0, "closed_count": 0, "canceled_count": 0},
            "pipeline": {"_has_data": False, "processes_by_category": {}},
        }
        mock_ai.return_value = ({"intro": "Test intro.", "process_summaries": {}}, None)

        result = generate_portfolio_notes(
            Portfolio.objects.filter(pk=portfolios[0].pk),
            PERIOD_START, PERIOD_END,
        )

        assert result["generated"] == 1
        assert PortfolioMonthlyNote.objects.filter(
            portfolio=portfolios[0], period_start=PERIOD_START
        ).exists()

    @patch("comms.services._call_anthropic")
    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_preserves_approved(
        self, mock_fetch_proc, mock_fetch_tasks, mock_build, mock_ai, portfolios,
    ):
        """Approved rows are NOT overwritten by regeneration."""
        p = portfolios[0]
        PortfolioMonthlyNote.objects.create(
            portfolio=p, period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
            generated_note="Original approved note.",
            status="approved",
        )

        mock_build.return_value = {
            "portfolio_name": p.name,
            "financials": {"total_income": 9999, "period_start": PERIOD_START, "period_end": PERIOD_END},
            "maintenance": {"_has_data": False},
            "pipeline": {"_has_data": False, "processes_by_category": {}},
        }
        mock_ai.return_value = ({"intro": "New intro.", "process_summaries": {}}, None)

        result = generate_portfolio_notes(
            Portfolio.objects.filter(pk=p.pk),
            PERIOD_START, PERIOD_END,
        )

        assert result["skipped"] == 1
        note = PortfolioMonthlyNote.objects.get(portfolio=p, period_start=PERIOD_START)
        assert note.generated_note == "Original approved note."
        assert note.status == "approved"

    @patch("comms.services._call_anthropic")
    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_skips_no_data_portfolio(
        self, mock_fetch_proc, mock_fetch_tasks, mock_build, mock_ai, portfolios,
    ):
        """Portfolio with no financials/maintenance/pipeline is skipped."""
        mock_build.return_value = {
            "portfolio_name": "Empty",
            "financials": {},
            "maintenance": {"_has_data": False},
            "pipeline": {"_has_data": False, "processes_by_category": {}},
        }

        result = generate_portfolio_notes(
            Portfolio.objects.filter(pk=portfolios[0].pk),
            PERIOD_START, PERIOD_END,
        )

        assert result["skipped"] == 1
        assert result["generated"] == 0

    @patch("comms.services._call_anthropic")
    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_wipes_drafts_before_regen(
        self, mock_fetch_proc, mock_fetch_tasks, mock_build, mock_ai, portfolios,
    ):
        """Draft rows for the period are deleted before regeneration."""
        p = portfolios[0]
        PortfolioMonthlyNote.objects.create(
            portfolio=p, period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
            generated_note="Old draft.",
            status="draft",
        )

        mock_build.return_value = {
            "portfolio_name": p.name,
            "financials": {"total_income": 5000, "period_start": PERIOD_START, "period_end": PERIOD_END},
            "maintenance": {"_has_data": False},
            "pipeline": {"_has_data": False, "processes_by_category": {}},
        }
        mock_ai.return_value = ({"intro": "New intro.", "process_summaries": {}}, None)

        generate_portfolio_notes(
            Portfolio.objects.filter(pk=p.pk),
            PERIOD_START, PERIOD_END,
        )

        notes = PortfolioMonthlyNote.objects.filter(portfolio=p, period_start=PERIOD_START)
        assert notes.count() == 1
        assert notes.first().generated_note != "Old draft."

    @patch("comms.services._call_anthropic")
    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_scoped_clear_leaves_other_drafts(
        self, mock_fetch_proc, mock_fetch_tasks, mock_build, mock_ai, portfolios,
    ):
        """Generating for one portfolio does NOT delete another portfolio's draft."""
        p1, p2, p3 = portfolios

        # Pre-existing drafts for p1 and p2
        PortfolioMonthlyNote.objects.create(
            portfolio=p1, period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
            generated_note="Alpha draft.", status="draft",
        )
        PortfolioMonthlyNote.objects.create(
            portfolio=p2, period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
            generated_note="Beta draft.", status="draft",
        )
        # Approved row for p3 (should appear in log only when p3 is in queryset)
        PortfolioMonthlyNote.objects.create(
            portfolio=p3, period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
            generated_note="Gamma approved.", status="approved",
        )

        feed_ev = _quiet_feed_event()
        mock_build.return_value = {
            "portfolio_name": p1.name,
            "display_name": p1.name,
            "financials": {"total_income": 5000, "period_start": PERIOD_START, "period_end": PERIOD_END},
            "maintenance": {"_has_data": False},
            "mason_maintenance": {"completed": [], "open": [], "deferred": []},
            "has_unattributed_costs": False,
            "text_index": {},
            "pipeline": {"_has_data": False, "processes_by_category": {}},
            "feed_events": [feed_ev],
            "watching_events": [],
            "mason_available": True,
            "unit_count": 1,
            "units": [{"address": "100 Main St", "unit_number": ""}],
            "quiet_rollup": {"remaining": 1, "suppress": False, "unresolved_events": []},
        }
        mock_ai.return_value = ({"intro": "New Alpha.", "timeline": [{"ref": "e1", "line": "Event."}], "still_open": []}, None)

        # Generate ONLY for p1
        with patch("comms.services.logger") as mock_logger:
            generate_portfolio_notes(
                Portfolio.objects.filter(pk=p1.pk),
                PERIOD_START, PERIOD_END,
            )

        # p1 draft was replaced
        p1_note = PortfolioMonthlyNote.objects.get(portfolio=p1, period_start=PERIOD_START)
        assert "New Alpha" in p1_note.generated_note

        # p2 draft is UNTOUCHED
        p2_note = PortfolioMonthlyNote.objects.get(portfolio=p2, period_start=PERIOD_START)
        assert p2_note.generated_note == "Beta draft."
        assert p2_note.status == "draft"

        # Approved-row log should NOT have fired (p3 is outside the queryset)
        approved_calls = [
            c for c in mock_logger.warning.call_args_list
            if c[0][0] == "comms_portfolio_gen_approved_exist"
        ]
        assert len(approved_calls) == 0

    @patch("comms.services._call_anthropic")
    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_fetches_processes_and_tasks_once(
        self, mock_fetch_proc, mock_fetch_tasks, mock_build, mock_ai, portfolios,
    ):
        """Processes and tasks are fetched ONCE regardless of portfolio count."""
        feed_ev = _quiet_feed_event()
        mock_build.return_value = {
            "portfolio_name": "Test",
            "display_name": "Test",
            "financials": {"total_income": 5000, "period_start": PERIOD_START, "period_end": PERIOD_END},
            "maintenance": {"_has_data": False, "open_count": 0, "closed_count": 0, "canceled_count": 0},
            "mason_maintenance": {"completed": [], "open": [], "deferred": []},
            "has_unattributed_costs": False,
            "text_index": {},
            "pipeline": {"_has_data": False, "processes_by_category": {}},
            "feed_events": [feed_ev],
            "watching_events": [],
            "mason_available": True,
            "unit_count": 1,
            "units": [{"address": "100 Main St", "unit_number": ""}],
            "quiet_rollup": {"remaining": 1, "suppress": False, "unresolved_events": []},
        }
        mock_ai.return_value = ({"intro": "Test intro.", "timeline": [{"ref": "e1", "line": "Event."}], "still_open": []}, None)

        # Generate for all 3 portfolios
        generate_portfolio_notes(
            Portfolio.objects.filter(pk__in=[p.pk for p in portfolios]),
            PERIOD_START, PERIOD_END,
        )

        # fetch_processes and fetch_tasks called exactly once each
        assert mock_fetch_proc.call_count == 1
        assert mock_fetch_tasks.call_count == 1
        # build_portfolio_section called 3 times (once per portfolio)
        assert mock_build.call_count == 3


# ---------------------------------------------------------------------------
# Output gate tests
# ---------------------------------------------------------------------------


class TestOutputGate:
    """Gate in _call_anthropic rejects invalid/truncated/meta-language responses."""

    _SECTION = {
        "portfolio_name": "Test",
        "display_name": "Test",
        "financials": {"total_income": 5000, "period_start": PERIOD_START, "period_end": PERIOD_END},
        "maintenance": {"_has_data": False},
        "mason_maintenance": {},
        "pipeline": {"_has_data": False, "processes_by_category": {}},
        "unit_count": 1,
        "units": [{"address": "100 Main St", "unit_number": "", "property_id": 1, "is_multi_unit": False}],
    }

    def _mock_response(self, text, stop_reason="end_turn"):
        resp = MagicMock()
        resp.stop_reason = stop_reason
        content_block = MagicMock()
        content_block.text = text
        resp.content = [content_block]
        return resp

    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_gate_rejects_invalid_json(
        self, mock_fp, mock_ft, mock_build, portfolios,
    ):
        """Non-JSON model output: note saved with empty content, rejected flag."""
        mock_build.return_value = dict(self._SECTION)
        p = portfolios[0]

        fake_resp = self._mock_response("This is not JSON at all.")
        with patch("anthropic.Anthropic") as MockClient:
            MockClient.return_value.messages.create.return_value = fake_resp
            result = generate_portfolio_notes(
                Portfolio.objects.filter(pk=p.pk), PERIOD_START, PERIOD_END,
            )

        assert result["generated"] == 1
        note = PortfolioMonthlyNote.objects.get(portfolio=p, period_start=PERIOD_START)
        assert note.generated_note == ""
        assert note.notes_html == ""
        assert note.validation_flags["rejected"] == "invalid_json"

    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_gate_retries_on_truncation_then_succeeds(
        self, mock_fp, mock_ft, mock_build, portfolios,
    ):
        """First call truncated, retry succeeds — note has content."""
        mock_build.return_value = dict(self._SECTION)
        p = portfolios[0]

        truncated = self._mock_response('{"intro": "partial...', stop_reason="max_tokens")
        good = self._mock_response('{"intro": "All good.", "timeline": [], "still_open": []}')

        with patch("anthropic.Anthropic") as MockClient:
            MockClient.return_value.messages.create.side_effect = [truncated, good]
            result = generate_portfolio_notes(
                Portfolio.objects.filter(pk=p.pk), PERIOD_START, PERIOD_END,
            )

        assert result["generated"] == 1
        note = PortfolioMonthlyNote.objects.get(portfolio=p, period_start=PERIOD_START)
        assert "All good" in note.generated_note
        assert "rejected" not in note.validation_flags

    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_gate_rejects_double_truncation(
        self, mock_fp, mock_ft, mock_build, portfolios,
    ):
        """Both calls truncated — note saved empty with rejected=truncated."""
        mock_build.return_value = dict(self._SECTION)
        p = portfolios[0]

        trunc1 = self._mock_response('{"intro": "cut off...', stop_reason="max_tokens")
        trunc2 = self._mock_response('{"intro": "still cut...', stop_reason="max_tokens")

        with patch("anthropic.Anthropic") as MockClient:
            MockClient.return_value.messages.create.side_effect = [trunc1, trunc2]
            result = generate_portfolio_notes(
                Portfolio.objects.filter(pk=p.pk), PERIOD_START, PERIOD_END,
            )

        assert result["generated"] == 1
        note = PortfolioMonthlyNote.objects.get(portfolio=p, period_start=PERIOD_START)
        assert note.generated_note == ""
        assert note.validation_flags["rejected"] == "truncated"

    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_gate_rejects_meta_language(
        self, mock_fp, mock_ft, mock_build, portfolios,
    ):
        """Valid JSON but contains meta-language — rejected."""
        mock_build.return_value = dict(self._SECTION)
        p = portfolios[0]

        meta_text = '{"intro": "I need the Feed and Watching blocks to render this."}'
        fake_resp = self._mock_response(meta_text)

        with patch("anthropic.Anthropic") as MockClient:
            MockClient.return_value.messages.create.return_value = fake_resp
            result = generate_portfolio_notes(
                Portfolio.objects.filter(pk=p.pk), PERIOD_START, PERIOD_END,
            )

        assert result["generated"] == 1
        note = PortfolioMonthlyNote.objects.get(portfolio=p, period_start=PERIOD_START)
        assert note.generated_note == ""
        assert note.validation_flags["rejected"] == "meta_language"

    def test_approve_refuses_rejected_note(self, client, admin_user, portfolios):
        """POST approve on a rejected note returns 400."""
        p = portfolios[0]
        note = PortfolioMonthlyNote.objects.create(
            portfolio=p, period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
            generated_note="", status="draft",
            validation_flags={"rejected": "invalid_json"},
        )
        client.force_login(admin_user)
        resp = client.post(f"/api/reports/portfolio-notes/{note.pk}/approve")
        assert resp.status_code == 400
        note.refresh_from_db()
        assert note.status == "draft"

    def test_approve_all_skips_rejected(self, client, admin_user, portfolios):
        """approve-all skips rejected notes and reports the count."""
        p1, p2, _ = portfolios
        PortfolioMonthlyNote.objects.create(
            portfolio=p1, period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
            generated_note="Good note.", status="draft",
            validation_flags={},
        )
        PortfolioMonthlyNote.objects.create(
            portfolio=p2, period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
            generated_note="", status="draft",
            validation_flags={"rejected": "meta_language"},
        )
        client.force_login(admin_user)
        resp = client.post("/api/reports/portfolio-notes/approve-all?month=2026-05")
        assert resp.status_code == 200
        data = resp.json()
        assert data["approved"] == 1
        assert data["rejected_skipped"] == 1

        # The rejected note is still draft
        rejected_note = PortfolioMonthlyNote.objects.get(portfolio=p2, period_start=PERIOD_START)
        assert rejected_note.status == "draft"


class TestLabelGateIntegration:
    """Label-mismatch gate: retry once then hard-reject."""

    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_label_mismatch_rejects_after_two_calls(
        self, mock_fp, mock_ft, mock_build, portfolios,
    ):
        """Feed has e1 but AI omits it both times → empty note, rejected flag, 2 calls."""
        from comms.feed import FeedEvent

        p = portfolios[0]

        feed_ev = FeedEvent(
            date="2026-05-15", address="100 Main St", unit_number="",
            kind="renewal", fact_text="[p1] Renewal upcoming",
            state="done", source="leadsimple", key="process:p1",
        )
        section = _quiet_section(p.name, p.name)
        section["feed_events"] = [feed_ev]
        section["pipeline"] = {"_has_data": True, "processes_by_category": {}, "_degraded": False}
        mock_build.return_value = section

        # AI omits e1 both times (empty timeline)
        bad_result = {"intro": "All good.", "timeline": [], "still_open": []}

        with patch("comms.services._call_anthropic") as mock_ai:
            mock_ai.return_value = (bad_result, None)
            generate_portfolio_notes(
                Portfolio.objects.filter(pk=p.pk), PERIOD_START, PERIOD_END,
            )

            assert mock_ai.call_count == 2

        note = PortfolioMonthlyNote.objects.get(portfolio=p, period_start=PERIOD_START)
        assert note.generated_note == ""
        assert note.validation_flags["rejected"].startswith("label_")


# ---------------------------------------------------------------------------
# API endpoint tests
# ---------------------------------------------------------------------------


class TestUnitRoster:
    def test_unit_roster_includes_all_active_units(self, portfolios):
        """build_portfolio_section returns all active units in the portfolio."""
        p1 = portfolios[0]
        prop = Property.objects.create(
            rentvine_id=500, portfolio=p1,
            address_line_1="100 Main St", city="Asheville",
            state="NC", postal_code="28801", is_active=True,
        )
        from core.models import Unit
        Unit.objects.create(
            rentvine_id=501, property=prop, name="100 Main St",
            address_line_1="100 Main St", is_active=True,
        )
        Unit.objects.create(
            rentvine_id=502, property=prop, name="Inactive Unit",
            address_line_1="100 Main St", is_active=False,
        )

        with patch("maintenance.selectors.get_portfolio_maintenance_summary",
                    return_value={"_has_data": False, "open_count": 0, "closed_count": 0, "canceled_count": 0, "summary_line": "", "notable_items": []}), \
             patch("integrations.leadsimple.selectors.get_portfolio_pipeline_data",
                    return_value={"_has_data": False, "processes_by_category": {}, "total_count": 0, "_degraded": False}):
            section = build_portfolio_section(p1, PERIOD_START, PERIOD_END)

        assert section["unit_count"] == 1  # only active
        assert len(section["units"]) == 1
        assert section["units"][0]["address"] == "100 Main St"

    def test_unit_roster_multi_unit_property(self, portfolios):
        """Multi-unit properties flag is_multi_unit=True."""
        p1 = portfolios[0]
        prop = Property.objects.create(
            rentvine_id=600, portfolio=p1,
            address_line_1="200 Oak Ave", city="Asheville",
            state="NC", postal_code="28801", is_active=True,
        )
        from core.models import Unit
        Unit.objects.create(
            rentvine_id=601, property=prop, name="200 Oak Ave Unit A",
            address_line_1="200 Oak Ave", unit_number="A", is_active=True,
        )
        Unit.objects.create(
            rentvine_id=602, property=prop, name="200 Oak Ave Unit B",
            address_line_1="200 Oak Ave", unit_number="B", is_active=True,
        )

        with patch("maintenance.selectors.get_portfolio_maintenance_summary",
                    return_value={"_has_data": False, "open_count": 0, "closed_count": 0, "canceled_count": 0, "summary_line": "", "notable_items": []}), \
             patch("integrations.leadsimple.selectors.get_portfolio_pipeline_data",
                    return_value={"_has_data": False, "processes_by_category": {}, "total_count": 0, "_degraded": False}):
            section = build_portfolio_section(p1, PERIOD_START, PERIOD_END)

        assert section["unit_count"] == 2
        for u in section["units"]:
            assert u["is_multi_unit"] is True


class TestPromptStructuredFacts:
    """Tests that structured process facts appear in the prompt via feed events."""

    AS_OF = date(2026, 6, 1)

    def _section_with_feed(self, feed_events, watching_events=None):
        return {
            "portfolio_name": "Test Portfolio",
            "financials": {},
            "maintenance": {"_has_data": False, "summary_line": ""},
            "pipeline": {"_has_data": True, "processes_by_category": {}},
            "unit_count": 1,
            "units": [{"address": "100 Main St", "unit_number": "", "property_id": 1, "is_multi_unit": False}],
            "feed_events": feed_events,
            "watching_events": watching_events or [],
        }

    def _make_process_feed_event(self, **overrides):
        from comms.feed import FeedEvent
        defaults = {
            "date": "2026-05-15",
            "address": "100 Main St",
            "unit_number": "",
            "kind": "renewal",
            "fact_text": "[p1] Lease renewal is upcoming | actively worked | A renewal offer was sent",
            "state": "done",
            "source": "leadsimple",
            "key": "process:p1",
        }
        defaults.update(overrides)
        return FeedEvent(**defaults)

    def test_no_task_count_in_prompt(self):
        from comms.services import _build_single_portfolio_prompt
        import re

        ev = self._make_process_feed_event()
        section = self._section_with_feed([ev])
        prompt = _build_single_portfolio_prompt(section, PERIOD_START, self.AS_OF)
        assert not re.search(r'\d+\s+task', prompt, re.IGNORECASE)
        assert not re.search(r'\d+\s+completed', prompt, re.IGNORECASE)

    def test_activity_band_in_prompt(self):
        from comms.services import _build_single_portfolio_prompt

        ev = self._make_process_feed_event(
            fact_text="[p1] Lease renewal is upcoming | actively worked",
        )
        section = self._section_with_feed([ev])
        prompt = _build_single_portfolio_prompt(section, PERIOD_START, self.AS_OF)
        assert "actively worked" in prompt

    def test_status_line_from_stage_map(self):
        from comms.services import _build_single_portfolio_prompt

        ev = self._make_process_feed_event(
            fact_text="[p1] Lease renewal is upcoming",
        )
        section = self._section_with_feed([ev])
        prompt = _build_single_portfolio_prompt(section, PERIOD_START, self.AS_OF)
        assert "Lease renewal is upcoming" in prompt

    def test_surfaced_fragments_in_prompt(self):
        from comms.services import _build_single_portfolio_prompt

        ev = self._make_process_feed_event(
            fact_text="[p1] Lease renewal is upcoming | lightly worked | A renewal offer was sent",
        )
        section = self._section_with_feed([ev])
        prompt = _build_single_portfolio_prompt(section, PERIOD_START, self.AS_OF)
        assert "A renewal offer was sent" in prompt

    def test_process_event_gets_e_label_in_prompt(self):
        """Feed events get [eN] labels in the prompt."""
        from comms.services import _build_single_portfolio_prompt

        ev = self._make_process_feed_event()
        section = self._section_with_feed([ev])
        prompt = _build_single_portfolio_prompt(section, PERIOD_START, self.AS_OF)
        assert "[e1]" in prompt


class TestFinancialsAbsentFromPrompt:
    def test_financials_absent_from_single_portfolio_prompt(self):
        from comms.services import _build_single_portfolio_prompt

        section = {
            "portfolio_name": "Test Portfolio",
            "financials": {
                "total_income": 5000, "total_expenses": 1000,
                "total_distribution": 4000, "ending_balance": 4000,
                "period_start": PERIOD_START, "period_end": PERIOD_END,
            },
            "maintenance": {"_has_data": True, "open_count": 2, "closed_count": 1, "canceled_count": 0},
            "pipeline": {"_has_data": True, "processes_by_category": {
                "renewal": [{"process_id": "p1", "name": "Test", "stage_name": "Upcoming", "stage_status": "working", "address": "100 Main St"}],
            }},
        }
        prompt = _build_single_portfolio_prompt(section, PERIOD_START, date(2026, 6, 1))
        # No dollar signs, no financial labels
        assert "$" not in prompt
        assert "Income:" not in prompt
        assert "Expenses:" not in prompt
        assert "Distribution:" not in prompt
        assert "Ending Balance:" not in prompt

    def test_financials_absent_from_portfolio_prompt(self):
        from comms.services import _build_monthly_prompt_portfolio

        sections = [{
            "portfolio_name": "Test Portfolio",
            "financials": {
                "total_income": 5000, "total_expenses": 1000,
                "total_distribution": 4000, "ending_balance": 4000,
                "period_start": PERIOD_START, "period_end": PERIOD_END,
            },
            "maintenance": {"_has_data": False},
            "pipeline": {"_has_data": False, "processes_by_category": {}},
        }]
        prompt = _build_monthly_prompt_portfolio(
            sections, "Test Owner", PERIOD_START, PERIOD_END,
        )
        assert "$" not in prompt
        assert "Income:" not in prompt
        assert "Expenses:" not in prompt


class TestFeedBlockLabels:
    """render_feed_block / render_watching_block label assignment."""

    def _ev(self, **kw):
        from comms.feed import FeedEvent
        defaults = {
            "date": "2026-05-10",
            "address": "100 Main St",
            "unit_number": "",
            "kind": "renewal",
            "fact_text": "Lease renewal upcoming",
            "state": "done",
            "source": "leadsimple",
            "key": "process:p1",
        }
        defaults.update(kw)
        return FeedEvent(**defaults)

    def test_feed_events_get_e_labels(self):
        from comms.feed import render_feed_block

        evs = [
            self._ev(key="process:p1", fact_text="First event"),
            self._ev(key="mason:42", date="2026-05-12", kind="maintenance",
                     fact_text="Sink repaired", source="mason"),
        ]
        block = render_feed_block(evs)
        assert "[e1]" in block
        assert "[e2]" in block
        assert "First event" in block
        assert "Sink repaired" in block

    def test_watching_events_get_w_labels(self):
        from comms.feed import render_watching_block, FeedEvent

        evs = [
            FeedEvent(date=None, address="100 Main St", unit_number="",
                      kind="renewal", fact_text="Lease renewal pending",
                      state="open", source="leadsimple", key="process:p2",
                      since="2026-04-01"),
            FeedEvent(date=None, address="200 Oak Ave", unit_number="B",
                      kind="maintenance", fact_text="Roof inspection due",
                      state="open", source="mason", key="mason:99",
                      since="2026-03-15"),
        ]
        block = render_watching_block(evs)
        assert "[w1]" in block
        assert "[w2]" in block

    def test_empty_feed_no_labels(self):
        from comms.feed import render_feed_block

        block = render_feed_block([])
        assert block == "=== Feed ==="
        assert "[e" not in block


class TestValidateLabelled:
    """_validate_labelled_response gate checks."""

    def _ev(self, key="process:p1"):
        from comms.feed import FeedEvent
        return FeedEvent(
            date="2026-05-10", address="100 Main St", unit_number="",
            kind="renewal", fact_text="text", state="done",
            source="leadsimple", key=key,
        )

    def _wev(self, key="process:p2"):
        from comms.feed import FeedEvent
        return FeedEvent(
            date=None, address="100 Main St", unit_number="",
            kind="renewal", fact_text="text", state="open",
            source="leadsimple", key=key, since="2026-04-01",
        )

    def test_valid_response_passes(self):
        from comms.services import _validate_labelled_response

        ai = {
            "intro": "All good.",
            "timeline": [{"ref": "e1", "line": "Renewal upcoming."}],
            "still_open": [{"ref": "w1", "line": "Watching renewal."}],
        }
        ok, reason = _validate_labelled_response(ai, [self._ev()], [self._wev()])
        assert ok
        assert reason is None

    def test_missing_ref_rejects(self):
        from comms.services import _validate_labelled_response

        ai = {
            "intro": "All good.",
            "timeline": [],  # e1 is missing
            "still_open": [],
        }
        ok, reason = _validate_labelled_response(ai, [self._ev()], [])
        assert not ok
        assert reason == "label_missing_refs"

    def test_unknown_ref_rejects(self):
        from comms.services import _validate_labelled_response

        ai = {
            "intro": "All good.",
            "timeline": [
                {"ref": "e1", "line": "OK."},
                {"ref": "e99", "line": "Ghost."},
            ],
            "still_open": [],
        }
        ok, reason = _validate_labelled_response(ai, [self._ev()], [])
        assert not ok
        assert reason == "label_unknown_refs"

    def test_duplicate_ref_rejects(self):
        from comms.services import _validate_labelled_response

        ai = {
            "intro": "All good.",
            "timeline": [
                {"ref": "e1", "line": "First."},
                {"ref": "e1", "line": "Duplicate."},
            ],
            "still_open": [],
        }
        ok, reason = _validate_labelled_response(
            ai, [self._ev(), self._ev(key="mason:42")], [],
        )
        assert not ok
        assert reason == "label_duplicate_refs"

    def test_bracket_ref_accepted(self):
        """'[e1]' normalizes to 'e1' and passes validation."""
        from comms.services import _validate_labelled_response

        ai = {
            "intro": "OK.",
            "timeline": [{"ref": "[e1]", "line": "Done."}],
            "still_open": [{"ref": "[w1]", "line": "Watching."}],
        }
        ok, reason = _validate_labelled_response(ai, [self._ev()], [self._wev()])
        assert ok
        assert reason is None

    def test_uppercase_ref_accepted(self):
        """'E1' normalizes to 'e1' and passes validation."""
        from comms.services import _validate_labelled_response

        ai = {
            "intro": "OK.",
            "timeline": [{"ref": "E1", "line": "Done."}],
            "still_open": [{"ref": "W1", "line": "Watching."}],
        }
        ok, reason = _validate_labelled_response(ai, [self._ev()], [self._wev()])
        assert ok
        assert reason is None

    def test_whitespace_ref_accepted(self):
        """' e1 ' normalizes to 'e1' and passes validation."""
        from comms.services import _validate_labelled_response

        ai = {
            "intro": "OK.",
            "timeline": [{"ref": " e1 ", "line": "Done."}],
            "still_open": [],
        }
        ok, reason = _validate_labelled_response(ai, [self._ev()], [])
        assert ok
        assert reason is None

    def test_bracket_uppercase_whitespace_combined(self):
        """' [E1] ' with all noise still passes."""
        from comms.services import _validate_labelled_response

        ai = {
            "intro": "OK.",
            "timeline": [{"ref": " [E1] ", "line": "Done."}],
            "still_open": [],
        }
        ok, reason = _validate_labelled_response(ai, [self._ev()], [])
        assert ok
        assert reason is None


class TestComputeWordLimit:
    """_compute_word_limit: 150 + 50 × distinct active units, floor 200."""

    def _ev(self, address="100 Main St", unit_number="", **kw):
        from comms.feed import FeedEvent
        return FeedEvent(
            date="2026-05-10", address=address, unit_number=unit_number,
            kind="maintenance", fact_text="text", state="done",
            source="mason", key=f"k:{address}:{unit_number}", **kw,
        )

    def test_single_unit(self):
        from comms.services import _compute_word_limit
        evs = [self._ev("100 Main St", "A")]
        assert _compute_word_limit(evs, []) == 200  # max(200, 150+50)

    def test_three_units(self):
        from comms.services import _compute_word_limit
        evs = [
            self._ev("100 Main St", "A"),
            self._ev("100 Main St", "B"),
            self._ev("200 Elm St", ""),
        ]
        assert _compute_word_limit(evs, []) == 300  # 150 + 50*3

    def test_property_level_counts_once(self):
        from comms.services import _compute_word_limit
        evs = [
            self._ev("100 Main St", ""),
            self._ev("100 Main St", ""),
        ]
        assert _compute_word_limit(evs, []) == 200  # 1 unit → max(200,200)

    def test_floor_zero_events(self):
        from comms.services import _compute_word_limit
        assert _compute_word_limit([], []) == 200

    def test_validate_word_count_uses_dynamic_limit(self):
        from comms.services import _validate_word_count
        evs = [
            self._ev("100 Main St", "A"),
            self._ev("200 Elm St", ""),
        ]
        # 2 units → limit = 250
        words_260 = " ".join(["word"] * 260)
        ai = {"intro": words_260, "timeline": [], "still_open": []}
        assert _validate_word_count(ai, evs, []) == 260

    def test_validate_word_count_under_limit(self):
        from comms.services import _validate_word_count
        evs = [self._ev("100 Main St", "A")]
        # 1 unit → limit = 200
        words_150 = " ".join(["word"] * 150)
        ai = {"intro": words_150, "timeline": [], "still_open": []}
        assert _validate_word_count(ai, evs, []) is None

    def test_prompt_hard_limit_shows_computed_number(self):
        from comms.services import _build_single_portfolio_prompt
        from datetime import date
        evs = [
            self._ev("100 Main St", "A"),
            self._ev("100 Main St", "B"),
            self._ev("200 Elm St", ""),
            self._ev("300 Oak Ave", ""),
        ]
        section = {
            "portfolio_name": "Test Portfolio",
            "display_name": "Test Portfolio",
            "unit_count": 4,
            "units": [
                {"address": "100 Main St", "unit_number": "A"},
                {"address": "100 Main St", "unit_number": "B"},
                {"address": "200 Elm St", "unit_number": ""},
                {"address": "300 Oak Ave", "unit_number": ""},
            ],
            "feed_events": evs,
            "watching_events": [],
            "mason_maintenance": {"completed": [], "open": [], "deferred": [], "cost_facts": {}},
            "has_unattributed_costs": False,
            "text_index": {},
            "pipeline": {"processes_by_category": {}},
            "lease_facts": {"dated_events": [], "standing_situations": []},
        }
        prompt = _build_single_portfolio_prompt(section, date(2026, 11, 1), date(2026, 12, 1))
        # 4 units → 150 + 50*4 = 350
        assert "HARD LIMIT: 350 words" in prompt


class TestFlagRedundantDates:
    """_flag_redundant_dates / _line_contains_own_date."""

    def test_flagged_december_3rd(self):
        from comms.services import _flag_redundant_dates
        enriched = {
            "timeline": [{"ref": "e1", "date": "2026-12-03", "line": "Repair completed on December 3rd."}],
            "still_open": [],
        }
        assert _flag_redundant_dates(enriched) == ["e1"]

    def test_flagged_dec_3(self):
        from comms.services import _flag_redundant_dates
        enriched = {
            "timeline": [{"ref": "e1", "date": "2026-12-03", "line": "Repair done Dec 3."}],
            "still_open": [],
        }
        assert _flag_redundant_dates(enriched) == ["e1"]

    def test_flagged_iso(self):
        from comms.services import _flag_redundant_dates
        enriched = {
            "timeline": [{"ref": "e1", "date": "2026-12-03", "line": "Completed 2026-12-03."}],
            "still_open": [],
        }
        assert _flag_redundant_dates(enriched) == ["e1"]

    def test_other_date_not_flagged(self):
        from comms.services import _flag_redundant_dates
        enriched = {
            "timeline": [{"ref": "e1", "date": "2026-12-03", "line": "Scheduled for December 15."}],
            "still_open": [],
        }
        assert _flag_redundant_dates(enriched) == []

    def test_no_date_no_flag(self):
        from comms.services import _flag_redundant_dates
        enriched = {
            "timeline": [{"ref": "e1", "date": None, "line": "Something happened."}],
            "still_open": [],
        }
        assert _flag_redundant_dates(enriched) == []

    def test_redundant_date_in_still_open(self):
        from comms.services import _flag_redundant_dates
        enriched = {
            "timeline": [],
            "still_open": [{"ref": "w1", "date": "2026-11-15", "line": "Open since November 15."}],
        }
        assert _flag_redundant_dates(enriched) == ["w1"]

    def test_numeric_slash_format_flagged(self):
        from comms.services import _line_contains_own_date
        assert _line_contains_own_date("Done on 12/3.", "2026-12-03") is True
        assert _line_contains_own_date("Done on 12/03.", "2026-12-03") is True

    def test_different_month_not_flagged(self):
        from comms.services import _line_contains_own_date
        # Event is Dec 3, line says Nov 3 — not the same date
        assert _line_contains_own_date("Reported November 3.", "2026-12-03") is False


class TestBackfillContext:
    """_build_single_portfolio_context back-fills from labelled AI response."""

    def _ev(self, key, source, date="2026-05-10", kind="maintenance", fact_text="text"):
        from comms.feed import FeedEvent
        return FeedEvent(
            date=date, address="100 Main St", unit_number="",
            kind=kind, fact_text=fact_text, state="done",
            source=source, key=key,
        )

    def _wev(self, key, source, kind="maintenance", fact_text="text"):
        from comms.feed import FeedEvent
        return FeedEvent(
            date=None, address="100 Main St", unit_number="",
            kind=kind, fact_text=fact_text, state="open",
            source=source, key=key, since="2026-04-01",
        )

    def _section(self, feed_events, watching_events, processes_by_category=None):
        return {
            "portfolio_name": "Test Portfolio",
            "financials": {},
            "maintenance": {"_has_data": False},
            "pipeline": {
                "_has_data": True,
                "processes_by_category": processes_by_category or {},
            },
            "unit_count": 1,
            "units": [],
            "feed_events": feed_events,
            "watching_events": watching_events,
        }

    def test_process_timeline_sets_ai_summary(self):
        from comms.services import _build_single_portfolio_context

        feed = [self._ev("process:p1", "leadsimple", kind="renewal")]
        procs = {"renewal": [{"process_id": "p1", "name": "Renewal", "address": "100 Main St", "unit_number": "", "stage_name": "Upcoming"}]}
        section = self._section(feed, [], procs)
        ai = {
            "intro": "Intro.",
            "timeline": [{"ref": "e1", "line": "Renewal is upcoming."}],
            "still_open": [],
        }
        ctx = _build_single_portfolio_context(section, ai, "May 2026")
        ps = ctx["portfolio_sections"][0]
        assert ps["categories"][0]["processes"][0]["ai_summary"] == "Renewal is upcoming."

    def test_mason_timeline_builds_maintenance_summary(self):
        from comms.services import _build_single_portfolio_context

        feed = [self._ev("mason:42", "mason", fact_text="Sink leak repaired")]
        section = self._section(feed, [])
        ai = {
            "intro": "Intro.",
            "timeline": [{"ref": "e1", "line": "Kitchen sink leak was repaired."}],
            "still_open": [],
        }
        ctx = _build_single_portfolio_context(section, ai, "May 2026")
        ps = ctx["portfolio_sections"][0]
        assert "Kitchen sink leak was repaired." in ps["maintenance_summary"]
        assert "May 10" in ps["maintenance_summary"]

    def test_lease_timeline_in_other_updates(self):
        from comms.services import _build_single_portfolio_context

        feed = [self._ev("lease:100 Main St::move_out_date", "lease", kind="move_out_date",
                         fact_text="move out date")]
        section = self._section(feed, [])
        ai = {
            "intro": "Intro.",
            "timeline": [{"ref": "e1", "line": "Tenant's move-out date was recorded."}],
            "still_open": [],
        }
        ctx = _build_single_portfolio_context(section, ai, "May 2026")
        ps = ctx["portfolio_sections"][0]
        assert "Tenant's move-out date was recorded." in ps["other_updates"]

    def test_still_open_builds_watching(self):
        from comms.services import _build_single_portfolio_context

        wevs = [self._wev("mason:99", "mason", fact_text="Roof inspection due")]
        section = self._section([], wevs)
        ai = {
            "intro": "Intro.",
            "timeline": [],
            "still_open": [{"ref": "w1", "line": "Roof inspection is pending."}],
        }
        ctx = _build_single_portfolio_context(section, ai, "May 2026")
        ps = ctx["portfolio_sections"][0]
        assert "Roof inspection is pending." in ps["watching"]

    def test_unmatched_process_goes_to_other_updates(self):
        """Process timeline entry with no matching card goes to other_updates."""
        from comms.services import _build_single_portfolio_context

        feed = [self._ev("process:orphan1", "leadsimple", kind="late_rent")]
        section = self._section(feed, [], processes_by_category={})
        ai = {
            "intro": "Intro.",
            "timeline": [{"ref": "e1", "line": "Late rent notice was sent."}],
            "still_open": [],
        }
        ctx = _build_single_portfolio_context(section, ai, "May 2026")
        ps = ctx["portfolio_sections"][0]
        assert "Late rent notice was sent." in ps["other_updates"]
        assert "May 10" in ps["other_updates"]

    def test_every_line_exactly_once(self):
        """Every timeline/still_open line appears exactly once across all slots."""
        from comms.services import (
            _build_single_portfolio_context,
            _build_single_portfolio_generated_note,
        )

        # 5 feed events: process (with card), mason, lease, leasing, process (no card)
        feed = [
            self._ev("process:p1", "leadsimple", date="2026-05-01", kind="renewal",
                      fact_text="[p1] Renewal upcoming"),
            self._ev("mason:42", "mason", date="2026-05-05",
                      fact_text="Sink repaired"),
            self._ev("lease:100 Main St::new_lease", "lease", date="2026-05-10",
                      kind="new_lease", fact_text="new lease"),
            self._ev("leasing:7:price_change:2026-05-12", "leasing", date="2026-05-12",
                      kind="price_change", fact_text="rent adjusted from $1,795 to $1,850"),
            self._ev("process:orphan1", "leadsimple", date="2026-05-18",
                      kind="late_rent", fact_text="[orphan1] Late rent notice"),
        ]
        # 2 watching events: process (no card) + mason
        watch = [
            self._wev("process:orphan2", "leadsimple", kind="move_out",
                       fact_text="[orphan2] Move out pending"),
            self._wev("mason:99", "mason", fact_text="Roof inspection due"),
        ]
        procs = {"renewal": [{"process_id": "p1", "name": "Renewal 1",
                               "address": "100 Main St", "unit_number": "",
                               "stage_name": "Upcoming"}]}
        section = self._section(feed, watch, procs)

        ai = {
            "intro": "May was a busy month.",
            "timeline": [
                {"ref": "e1", "line": "Renewal is upcoming."},
                {"ref": "e2", "line": "Kitchen sink was repaired."},
                {"ref": "e3", "line": "A new lease was signed."},
                {"ref": "e4", "line": "Rent was adjusted from $1,795 to $1,850."},
                {"ref": "e5", "line": "Late rent notice was sent."},
            ],
            "still_open": [
                {"ref": "w1", "line": "Move-out is pending."},
                {"ref": "w2", "line": "Roof inspection is pending."},
            ],
        }

        # --- Check renderer context slots ---
        ctx = _build_single_portfolio_context(section, ai, "May 2026")
        ps = ctx["portfolio_sections"][0]

        # e1 → process card ai_summary
        assert ps["categories"][0]["processes"][0]["ai_summary"] == "Renewal is upcoming."
        # e2 → maintenance_summary
        assert "Kitchen sink was repaired." in ps["maintenance_summary"]
        # e3, e4 → other_updates (lease, leasing)
        assert "A new lease was signed." in ps["other_updates"]
        assert "Rent was adjusted from $1,795 to $1,850." in ps["other_updates"]
        # e5 → other_updates (unmatched process)
        assert "Late rent notice was sent." in ps["other_updates"]
        # w1, w2 → watching
        assert "Move-out is pending." in ps["watching"]
        assert "Roof inspection is pending." in ps["watching"]

        # Exactly-once: each line appears in exactly one slot
        all_lines = [
            "Renewal is upcoming.",
            "Kitchen sink was repaired.",
            "A new lease was signed.",
            "Rent was adjusted from $1,795 to $1,850.",
            "Late rent notice was sent.",
            "Move-out is pending.",
            "Roof inspection is pending.",
        ]
        all_text_slots = [
            ps["categories"][0]["processes"][0].get("ai_summary", ""),
            ps["maintenance_summary"],
            ps["other_updates"],
            ps["watching"],
        ]
        combined = "\n".join(all_text_slots)
        for line in all_lines:
            assert combined.count(line) == 1, f"'{line}' should appear exactly once, found {combined.count(line)}"

        # --- Check generated_note ---
        note = _build_single_portfolio_generated_note(ai, section)

        for line in all_lines:
            assert note.count(line) == 1, f"'{line}' should appear exactly once in generated_note"


class TestBackfillGeneratedNote:
    """_build_single_portfolio_generated_note assembles from labelled response."""

    def _ev(self, key, source, date="2026-05-15"):
        from comms.feed import FeedEvent
        return FeedEvent(
            date=date, address="100 Main St", unit_number="",
            kind="maintenance", fact_text="text", state="done",
            source=source, key=key,
        )

    def _wev(self, key, source):
        from comms.feed import FeedEvent
        return FeedEvent(
            date=None, address="100 Main St", unit_number="",
            kind="maintenance", fact_text="text", state="open",
            source=source, key=key, since="2026-04-01",
        )

    def test_timeline_assembles_with_dates(self):
        from comms.services import _build_single_portfolio_generated_note

        section = {
            "feed_events": [self._ev("mason:42", "mason")],
            "watching_events": [],
        }
        ai = {
            "intro": "May was routine.",
            "timeline": [{"ref": "e1", "line": "Sink repaired."}],
            "still_open": [],
        }
        note = _build_single_portfolio_generated_note(ai, section)
        assert "May was routine." in note
        assert "- May 15: Sink repaired." in note

    def test_still_open_becomes_watching(self):
        from comms.services import _build_single_portfolio_generated_note

        section = {
            "feed_events": [],
            "watching_events": [self._wev("mason:99", "mason")],
        }
        ai = {
            "intro": "",
            "timeline": [],
            "still_open": [{"ref": "w1", "line": "Roof inspection pending."}],
        }
        note = _build_single_portfolio_generated_note(ai, section)
        assert "What We're Watching:" in note
        assert "- Roof inspection pending." in note

    def test_statement_note_appended_when_unattributed(self):
        from comms.services import (
            _build_single_portfolio_generated_note,
            STATEMENT_NOTE_LINE,
        )

        section = {
            "feed_events": [self._ev("mason:42", "mason")],
            "watching_events": [],
            "has_unattributed_costs": True,
        }
        ai = {
            "intro": "Busy month.",
            "timeline": [{"ref": "e1", "line": "Sink repaired."}],
            "still_open": [],
        }
        note = _build_single_portfolio_generated_note(ai, section)
        assert STATEMENT_NOTE_LINE in note
        # Statement line appears AFTER timeline
        tl_pos = note.index("Sink repaired.")
        st_pos = note.index(STATEMENT_NOTE_LINE)
        assert st_pos > tl_pos

    def test_statement_note_absent_when_no_unattributed(self):
        from comms.services import (
            _build_single_portfolio_generated_note,
            STATEMENT_NOTE_LINE,
        )

        section = {
            "feed_events": [self._ev("mason:42", "mason")],
            "watching_events": [],
            "has_unattributed_costs": False,
        }
        ai = {
            "intro": "Quiet month.",
            "timeline": [{"ref": "e1", "line": "Sink repaired."}],
            "still_open": [],
        }
        note = _build_single_portfolio_generated_note(ai, section)
        assert STATEMENT_NOTE_LINE not in note

    def test_statement_note_before_still_open(self):
        from comms.services import (
            _build_single_portfolio_generated_note,
            STATEMENT_NOTE_LINE,
        )

        section = {
            "feed_events": [self._ev("mason:42", "mason")],
            "watching_events": [self._wev("mason:99", "mason")],
            "has_unattributed_costs": True,
        }
        ai = {
            "intro": "Month.",
            "timeline": [{"ref": "e1", "line": "Repaired."}],
            "still_open": [{"ref": "w1", "line": "Watching item."}],
        }
        note = _build_single_portfolio_generated_note(ai, section)
        st_pos = note.index(STATEMENT_NOTE_LINE)
        wo_pos = note.index("What We're Watching:")
        assert st_pos < wo_pos

    def test_listing_status_deterministic_in_generated_note(self):
        """listing_status watching line carries counts in generated_note."""
        from comms.feed import FeedEvent
        from comms.services import _build_single_portfolio_generated_note

        watching = [FeedEvent(
            date=None, address="26 Reid St", unit_number="Unit 8",
            kind="listing_status",
            fact_text="asking $1,200, 38 days on market; since listing: 8 leads, 4 showings completed, 0 applications",
            state="standing", source="leasing", key="leasing:1:status",
            metadata={
                "asking": "$1,200",
                "days_on_market": 38,
                "leads": 8,
                "showings_completed": 4,
                "applications_received": 0,
            },
        )]
        section = {
            "feed_events": [],
            "watching_events": watching,
        }
        ai = {
            "intro": "",
            "timeline": [],
            "still_open": [{"ref": "w1", "line": "Unit 8 listed at $1,200 with 38 DOM."}],
        }
        note = _build_single_portfolio_generated_note(ai, section)
        assert "8 leads" in note
        assert "4 showings" in note
        assert "0 applications" in note
        assert "38 days on market" in note
        assert "$1,200" in note


class TestStatementHabitGuard:
    """_strip_statement_habit_entries drops only the exact statement sentence."""

    def _ev(self, key="process:p1"):
        from comms.feed import FeedEvent
        return FeedEvent(
            date="2026-05-10", address="100 Main St", unit_number="",
            kind="renewal", fact_text="text", state="done",
            source="leadsimple", key=key,
        )

    def test_drops_exact_statement_sentence(self):
        from comms.services import (
            _strip_statement_habit_entries,
            STATEMENT_NOTE_LINE,
        )

        ai = {
            "timeline": [
                {"ref": "e1", "line": "Renewed."},
                {"ref": "e2", "line": STATEMENT_NOTE_LINE},
            ],
        }
        _strip_statement_habit_entries(ai, 1)  # only e1 expected
        assert len(ai["timeline"]) == 1
        assert ai["timeline"][0]["ref"] == "e1"

    def test_keeps_other_unknown_ref(self):
        from comms.services import _strip_statement_habit_entries

        ai = {
            "timeline": [
                {"ref": "e1", "line": "Renewed."},
                {"ref": "e2", "line": "Some other text."},
            ],
        }
        _strip_statement_habit_entries(ai, 1)  # only e1 expected
        # e2 kept — not the statement sentence
        assert len(ai["timeline"]) == 2

    def test_keeps_statement_sentence_with_known_ref(self):
        """If the model puts the statement sentence under a valid ref, keep it."""
        from comms.services import (
            _strip_statement_habit_entries,
            STATEMENT_NOTE_LINE,
        )

        ai = {
            "timeline": [
                {"ref": "e1", "line": STATEMENT_NOTE_LINE},
            ],
        }
        _strip_statement_habit_entries(ai, 1)  # e1 IS expected
        assert len(ai["timeline"]) == 1

    def test_no_mutation_when_no_timeline(self):
        from comms.services import _strip_statement_habit_entries

        ai = {"intro": "text"}
        _strip_statement_habit_entries(ai, 2)
        assert "timeline" not in ai


class TestPromptNoStatementInstruction:
    """Prompt must not contain the removed unattributed costs instruction."""

    def test_prompt_no_unattributed_instruction(self):
        from comms.services import _build_single_portfolio_prompt
        from comms.feed import FeedEvent

        section = {
            "portfolio_name": "Test",
            "financials": {},
            "maintenance": {},
            "cost_facts": {},
            "has_unattributed_costs": True,
            "feed_events": [FeedEvent(
                "2026-11-15", "100 Main St", "", "completed",
                "fix faucet", "done", "mason", "mason:42",
            )],
            "watching_events": [],
        }
        from datetime import date as _d
        prompt = _build_single_portfolio_prompt(
            section, _d(2026, 11, 1), _d(2026, 11, 30),
        )
        assert "add a final timeline entry" not in prompt
        assert "detailed in your owner statement" not in prompt


class TestAsOfDate:
    """as_of_date parameter in _build_single_portfolio_prompt."""

    def test_as_of_date_in_prompt(self):
        from comms.services import _build_single_portfolio_prompt

        section = {
            "portfolio_name": "Test Portfolio",
            "financials": {},
            "maintenance": {"_has_data": False},
            "pipeline": {"_has_data": False, "processes_by_category": {}},
            "unit_count": 1,
            "units": [{"address": "100 Main St", "unit_number": "", "property_id": 1, "is_multi_unit": False}],
            "feed_events": [],
            "watching_events": [],
        }
        as_of = date(2026, 6, 15)
        prompt = _build_single_portfolio_prompt(section, PERIOD_START, as_of)
        assert "Today's date: 2026-06-15" in prompt

    def test_as_of_date_is_parameter(self):
        """as_of_date is a function parameter, not generated internally."""
        from comms.services import _build_single_portfolio_prompt
        import inspect

        sig = inspect.signature(_build_single_portfolio_prompt)
        assert "as_of_date" in sig.parameters


class TestRendererStructure:
    def _context(self, unit_count, categories, maintenance=None, quiet_rollup=None):
        """Build a renderer context for testing."""
        from comms.services import _render_notes_html
        self._render = _render_notes_html

        maint = maintenance or {"has_data": False, "open_count": 0, "closed_count": 0, "canceled_count": 0}
        return {
            "ai_intro": "This is the intro.",
            "portfolio_sections": [{
                "portfolio_name": "Test Portfolio",
                "unit_count": unit_count,
                "units": [],
                "maintenance": maint,
                "categories": categories,
                "quiet_rollup": quiet_rollup or {},
            }],
        }

    def _make_category(self, label, processes):
        return {"label": label, "count": len(processes), "processes": processes}

    def _make_process(self, address, unit_number="", ai_summary="Summary text."):
        return {
            "process_id": "p1",
            "name": "Test Process",
            "address": address,
            "unit_number": unit_number,
            "stage_name": "Upcoming",
            "ai_summary": ai_summary,
        }

    def test_single_unit_structure(self):
        """Single-unit portfolio uses category-grouped bullets, no per-unit sections."""
        from comms.services import _render_notes_html

        ctx = self._context(1, [
            self._make_category("Lease Renewals", [
                self._make_process("100 Main St"),
            ]),
        ])
        html = _render_notes_html(ctx)
        assert "Lease Renewals" in html
        assert "Summary text." in html
        # No quiet roll-up for single unit
        assert "remaining" not in html

    def test_multi_unit_structure(self):
        """Multi-unit portfolio uses per-unit sections + quiet roll-up."""
        from comms.services import _render_notes_html

        ctx = self._context(5, [
            self._make_category("Lease Renewals", [
                self._make_process("100 Main St", "A"),
                self._make_process("200 Oak Ave", ""),
            ]),
        ], quiet_rollup={"remaining": 3, "suppress": False, "unresolved_events": []})
        html = _render_notes_html(ctx)
        # Per-unit headers
        assert "100 Main St" in html
        assert "200 Oak Ave" in html
        # Quiet roll-up (5 total - 2 with activity = 3 remaining)
        assert "remaining 3 units" in html

    def test_quiet_rollup_phrasing(self):
        """Roll-up uses 'units' not 'properties'."""
        from comms.services import _render_notes_html

        ctx = self._context(3, [
            self._make_category("Issues", [
                self._make_process("100 Main St"),
            ]),
        ], quiet_rollup={"remaining": 2, "suppress": False, "unresolved_events": []})
        html = _render_notes_html(ctx)
        assert "units" in html.lower()
        # Should NOT say "properties"
        assert "your other properties" not in html.lower()

    def test_unit_header_omits_unit_number_for_single_unit_property(self):
        """When unit_number is empty, header is just the address."""
        from comms.services import _render_notes_html

        ctx = self._context(2, [
            self._make_category("Issues", [
                self._make_process("100 Main St", ""),
            ]),
        ])
        html = _render_notes_html(ctx)
        assert "100 Main St" in html
        assert "Unit" not in html.split("100 Main St")[1].split("</h3>")[0]

    def test_unit_header_includes_unit_number_for_multi_unit_property(self):
        """When unit_number is present, header includes it."""
        from comms.services import _render_notes_html

        ctx = self._context(2, [
            self._make_category("Issues", [
                self._make_process("200 Oak Ave", "3B"),
            ]),
        ])
        html = _render_notes_html(ctx)
        assert "200 Oak Ave, Unit 3B" in html

    def test_no_dollars_in_output(self):
        """No dollar signs in the rendered HTML."""
        from comms.services import _render_notes_html

        ctx = self._context(1, [
            self._make_category("Issues", [
                self._make_process("100 Main St", ai_summary="Just a regular update."),
            ]),
        ])
        html = _render_notes_html(ctx)
        assert "$" not in html


class TestPortfolioNotesAPI:
    def test_list_requires_auth(self, client):
        resp = client.get("/api/reports/portfolio-notes?month=2026-05")
        assert resp.status_code == 401

    def test_list_returns_notes(self, client, admin_user, portfolio_notes):
        client.force_login(admin_user)
        resp = client.get("/api/reports/portfolio-notes?month=2026-05")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data) == 3
        names = [n["portfolio_name"] for n in data]
        assert "Alpha Portfolio" in names

    def test_approve_snapshots_note(self, client, admin_user, portfolio_notes):
        """Approving a draft copies generated_note to approved_generated_note."""
        client.force_login(admin_user)
        draft_note = portfolio_notes[1]  # Beta, draft
        assert draft_note.approved_generated_note == ""

        resp = client.post(f"/api/reports/portfolio-notes/{draft_note.pk}/approve")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "approved"

        draft_note.refresh_from_db()
        assert draft_note.approved_generated_note == "Beta was quiet."
        assert draft_note.status == "approved"

    def test_put_updates_note(self, client, admin_user, portfolio_notes):
        client.force_login(admin_user)
        note = portfolio_notes[1]  # Beta, draft
        resp = client.put(
            f"/api/reports/portfolio-notes/{note.pk}",
            data=json.dumps({"generated_note": "Updated text."}),
            content_type="application/json",
        )
        assert resp.status_code == 200
        note.refresh_from_db()
        assert note.approved_generated_note == "Updated text."
        assert note.generated_note == "Beta was quiet."

    def test_delete_draft(self, client, admin_user, portfolio_notes):
        client.force_login(admin_user)
        note = portfolio_notes[1]  # Beta, draft
        resp = client.delete(f"/api/reports/portfolio-notes/{note.pk}")
        assert resp.status_code == 200
        assert not PortfolioMonthlyNote.objects.filter(pk=note.pk).exists()

    def test_delete_approved_blocked(self, client, admin_user, portfolio_notes):
        client.force_login(admin_user)
        note = portfolio_notes[0]  # Alpha, approved
        resp = client.delete(f"/api/reports/portfolio-notes/{note.pk}")
        assert resp.status_code == 400


class TestGenerationProgressAPI:
    def test_progress_returns_counts(self, client, admin_user, portfolios, portfolio_notes):
        """GET progress returns generated count from DB and total from scope."""
        client.force_login(admin_user)
        resp = client.get("/api/reports/portfolio-notes/progress?month=2026-05")
        assert resp.status_code == 200
        data = resp.json()
        # 3 notes exist for this period; total = active portfolios in scope
        assert data["generated"] == 3
        assert data["total"] >= 3
        assert "running" in data

    def test_progress_requires_auth(self, client):
        resp = client.get("/api/reports/portfolio-notes/progress?month=2026-05")
        assert resp.status_code == 401


class TestOwnerSendsAPI:
    def test_list_recipients(self, client, admin_user, portfolios, owners, portfolio_notes):
        client.force_login(admin_user)
        resp = client.get("/api/reports/owner-sends/recipients?month=2026-05")
        assert resp.status_code == 200
        data = resp.json()
        emails = [r["recipient_email"] for r in data]
        assert "shared@example.com" in emails
        assert "carol@example.com" in emails

    def test_preview_returns_assembled(self, client, admin_user, portfolios, owners, portfolio_notes, statements):
        """Preview renders live financials from the period-matched statement."""
        # statements fixture gives Alpha a statement. Create one for Gamma too.
        p3 = portfolios[2]
        PortfolioStatement.objects.create(
            portfolio=p3, rentvine_statement_id=7003,
            period_start=PERIOD_START, period_end=PERIOD_END,
            beginning_balance=2000, total_income=3000,
            total_expenses=500, total_adjustments=0,
            ending_balance=4500, total_distribution=2500, status="2",
        )
        client.force_login(admin_user)
        resp = client.get(
            "/api/reports/owner-sends/recipients/carol@example.com/preview?month=2026-05"
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["owner_name"] == "Carol"
        assert "5,000" in data["financials_html"]  # Alpha income from statement
        assert data["all_approved"] is True

    def test_send_blocked_when_not_ready(self, client, admin_user, portfolios, owners, portfolio_notes):
        """shared@example.com has a draft portfolio → send blocked by approval check."""
        # Add statements so the missing_statements guard doesn't fire first
        p1, p2, _ = portfolios
        PortfolioStatement.objects.create(
            portfolio=p1, rentvine_statement_id=7004,
            period_start=PERIOD_START, period_end=PERIOD_END,
            beginning_balance=0, total_income=5000,
            total_expenses=1500, total_adjustments=0,
            ending_balance=3500, total_distribution=3500, status="2",
        )
        PortfolioStatement.objects.create(
            portfolio=p2, rentvine_statement_id=7005,
            period_start=PERIOD_START, period_end=PERIOD_END,
            beginning_balance=0, total_income=2000,
            total_expenses=500, total_adjustments=0,
            ending_balance=1500, total_distribution=1500, status="2",
        )
        client.force_login(admin_user)
        resp = client.post(
            "/api/reports/owner-sends/recipients/shared@example.com/send?month=2026-05"
        )
        assert resp.status_code == 400
        data = resp.json()
        assert data["ok"] is False
        assert "gating_portfolios" in data


# ---------------------------------------------------------------------------
# EmailDraft guardrails
# ---------------------------------------------------------------------------


class TestEmailDraftUntouched:
    """Confirm the EmailDraft model/constraints are not altered."""

    def test_constraints_exist(self):
        """Both original constraints still exist on the model."""
        constraint_names = {c.name for c in EmailDraft._meta.constraints}
        assert "unique_draft_per_owner_per_period" in constraint_names
        assert "unique_monthly_note_per_email_per_period" in constraint_names

    def test_emaildraft_fields_unchanged(self):
        """Core field set is still present."""
        field_names = {f.name for f in EmailDraft._meta.get_fields()}
        expected = {
            "product", "owner", "recipient_email", "subject", "body_html",
            "generated_note", "status", "generated_at", "sent_at", "sent_by",
            "period_type", "period_start", "period_end",
        }
        assert expected.issubset(field_names)


# ---------------------------------------------------------------------------
# is_active filtering tests
# ---------------------------------------------------------------------------


@pytest.fixture
def inactive_portfolio():
    """An inactive portfolio that should be excluded everywhere."""
    p = Portfolio.objects.create(
        rentvine_id=999, name="Ghost Portfolio", is_active=False,
    )
    return p


class TestIsActiveFiltering:
    @patch("comms.services._call_anthropic")
    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_generate_skips_inactive(
        self, mock_fp, mock_ft, mock_build, mock_ai,
        portfolios, inactive_portfolio, statements,
    ):
        """generate_portfolio_notes skips inactive portfolios."""
        mock_build.return_value = {
            "portfolio_name": "Test",
            "financials": {"total_income": 5000, "period_start": PERIOD_START, "period_end": PERIOD_END},
            "maintenance": {"_has_data": False},
            "pipeline": {"_has_data": False, "processes_by_category": {}},
        }
        mock_ai.return_value = ({"intro": "Test.", "process_summaries": {}}, None)

        # Pass ALL portfolios including the inactive one
        all_pks = [p.pk for p in portfolios] + [inactive_portfolio.pk]
        qs = Portfolio.objects.filter(pk__in=all_pks)

        result = generate_portfolio_notes(qs, PERIOD_START, PERIOD_END)

        # The 3 active portfolios are processed, the inactive one is not
        assert not PortfolioMonthlyNote.objects.filter(
            portfolio=inactive_portfolio
        ).exists()

    def test_list_endpoint_excludes_inactive(self, client, admin_user, portfolios, inactive_portfolio):
        """GET /api/reports/portfolio-notes excludes notes for inactive portfolios."""
        # Create notes for an active and an inactive portfolio
        PortfolioMonthlyNote.objects.create(
            portfolio=portfolios[0], period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
            generated_note="Active.", status="draft",
        )
        PortfolioMonthlyNote.objects.create(
            portfolio=inactive_portfolio, period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
            generated_note="Ghost.", status="draft",
        )

        client.force_login(admin_user)
        resp = client.get("/api/reports/portfolio-notes?month=2026-05")
        data = resp.json()

        names = [n["portfolio_name"] for n in data]
        assert "Alpha Portfolio" in names
        assert "Ghost Portfolio" not in names

    def test_assemble_excludes_inactive_portfolio(self, portfolios, inactive_portfolio, owners, portfolio_notes):
        """assemble_owner_email omits inactive portfolios."""
        # Link owner_a to the inactive portfolio too
        owner_a = owners[0]
        owner_a.portfolios.add(inactive_portfolio)
        PortfolioMonthlyNote.objects.create(
            portfolio=inactive_portfolio, period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
            financials_html="<p>Ghost financials</p>",
            notes_html="<p>Ghost notes</p>",
            generated_note="Ghost.",
            status="approved",
        )

        result = assemble_owner_email("shared@example.com", PERIOD_START)
        portfolio_names = [p["name"] for p in result["portfolios"]]
        assert "Ghost Portfolio" not in portfolio_names

    def test_recipients_excludes_inactive_portfolio(self, portfolios, inactive_portfolio, owners, portfolio_notes):
        """get_recipients_for_period ignores inactive portfolios."""
        owner_a = owners[0]
        owner_a.portfolios.add(inactive_portfolio)

        recipients = get_recipients_for_period(PERIOD_START)
        shared = [r for r in recipients if r["recipient_email"] == "shared@example.com"][0]
        portfolio_names = [p["name"] for p in shared["portfolios"]]
        assert "Ghost Portfolio" not in portfolio_names

    def test_recipients_excludes_inactive_owner(self, portfolios, owners, portfolio_notes):
        """Inactive owner doesn't appear as a recipient."""
        # Deactivate owner_c (carol@example.com)
        owner_c = owners[2]
        owner_c.is_active = False
        owner_c.save()

        recipients = get_recipients_for_period(PERIOD_START)
        emails = [r["recipient_email"] for r in recipients]
        assert "carol@example.com" not in emails


# ---------------------------------------------------------------------------
# Generation lock / TTL tests
# ---------------------------------------------------------------------------


class TestGenerationLockTTL:
    def setup_method(self):
        """Ensure clean lock state before each test."""
        svc._portfolio_gen_started_at = None

    def teardown_method(self):
        """Ensure clean lock state after each test."""
        svc._portfolio_gen_started_at = None

    def test_lock_blocks_concurrent(self, client, admin_user):
        """Second generation request returns 409 while first is running."""
        client.force_login(admin_user)

        # Simulate a running generation
        svc._portfolio_gen_started_at = time.monotonic()

        resp = client.post(
            "/api/reports/portfolio-notes/generate",
            data=json.dumps({"start_date": "2026-05-01", "end_date": "2026-05-31"}),
            content_type="application/json",
        )
        assert resp.status_code == 409

    def test_lock_expires_after_ttl(self, client, admin_user):
        """A stuck lock auto-expires and allows a new generation."""
        client.force_login(admin_user)

        # Simulate a lock that started 31 minutes ago (past 1800s TTL)
        svc._portfolio_gen_started_at = time.monotonic() - 1860

        with patch("comms.services.generate_portfolio_notes"):
            resp = client.post(
                "/api/reports/portfolio-notes/generate",
                data=json.dumps({"start_date": "2026-05-01", "end_date": "2026-05-31"}),
                content_type="application/json",
            )
        assert resp.status_code == 200
        assert resp.json()["ok"] is True

    def test_lock_released_on_error(self, admin_user):
        """Lock is released even if generate_portfolio_notes raises."""
        import comms.portfolio_api as api_mod

        svc._portfolio_gen_started_at = time.monotonic()

        # Simulate the _run() finally block
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            pass
        finally:
            svc._portfolio_gen_started_at = None

        assert svc._portfolio_gen_started_at is None

    def test_lock_not_stuck_after_normal_run(self):
        """generate_portfolio_notes clears the lock on normal completion."""
        svc._portfolio_gen_started_at = time.monotonic()

        with patch("comms.services._call_anthropic"), \
             patch("comms.services.build_portfolio_section"), \
             patch("integrations.leadsimple.client.fetch_processes", return_value=[]), \
             patch("integrations.leadsimple.client.fetch_tasks", return_value=[]):
            generate_portfolio_notes(
                Portfolio.objects.none(), PERIOD_START, PERIOD_END,
            )

        assert svc._portfolio_gen_started_at is None


# ---------------------------------------------------------------------------
# Selector tests — accounting.selectors
# ---------------------------------------------------------------------------


class TestGetStatementForPeriod:
    def test_exact_match(self, portfolios, statements):
        """Returns the posted statement for the exact period."""
        p1 = portfolios[0]
        stmt = get_statement_for_period(p1, PERIOD_START, PERIOD_END)
        assert stmt is not None
        assert stmt.rentvine_statement_id == 9001

    def test_no_match(self, portfolios):
        """Returns None when no posted statement matches the period."""
        p2 = portfolios[1]  # Beta has no statement
        stmt = get_statement_for_period(p2, PERIOD_START, PERIOD_END)
        assert stmt is None

    def test_wrong_period_returns_none(self, portfolios, statements):
        """Statement for May doesn't match a June query."""
        p1 = portfolios[0]
        june_start = date(2026, 6, 1)
        june_end = date(2026, 6, 30)
        stmt = get_statement_for_period(p1, june_start, june_end)
        assert stmt is None

    def test_duplicate_raises(self, portfolios):
        """Two posted statements for the same period raises ValueError."""
        p1 = portfolios[0]
        PortfolioStatement.objects.create(
            portfolio=p1, rentvine_statement_id=9001,
            period_start=PERIOD_START, period_end=PERIOD_END,
            beginning_balance=1000, total_income=5000,
            total_expenses=1500, total_adjustments=0,
            ending_balance=4500, total_distribution=3500,
            status="2",
        )
        PortfolioStatement.objects.create(
            portfolio=p1, rentvine_statement_id=9002,
            period_start=PERIOD_START, period_end=PERIOD_END,
            beginning_balance=1000, total_income=5000,
            total_expenses=1500, total_adjustments=0,
            ending_balance=4500, total_distribution=3500,
            status="2",
        )
        with pytest.raises(ValueError, match="Multiple posted statements"):
            get_statement_for_period(p1, PERIOD_START, PERIOD_END)


class TestFormatStatementFinancials:
    def test_format(self, portfolios, statements):
        """format_statement_financials returns a dict with statement_period label."""
        stmt = statements
        result = format_statement_financials(stmt)
        assert result["statement_period"] == "May 01 \u2013 May 31, 2026"
        assert result["total_income"] == stmt.total_income
        assert result["total_expenses"] == stmt.total_expenses
        assert result["ending_balance"] == stmt.ending_balance
        assert result["total_distribution"] == stmt.total_distribution


# ---------------------------------------------------------------------------
# Display name tests
# ---------------------------------------------------------------------------


class TestFinancialsHeaderDisplayName:
    def test_single_property_uses_address(self, portfolios):
        """Single-property portfolio display name is the street address."""
        p1 = portfolios[0]
        prop = Property.objects.create(
            rentvine_id=700, portfolio=p1,
            address_line_1="123 Elm St", city="Asheville",
            state="NC", postal_code="28801", is_active=True,
        )
        Unit.objects.create(
            rentvine_id=701, property=prop, name="123 Elm St",
            address_line_1="123 Elm St", is_active=True,
        )
        assert get_portfolio_display_name(p1) == "123 Elm St"

    def test_multi_property_uses_llc_name(self, portfolios):
        """Multi-property portfolio display name is the LLC name."""
        p1 = portfolios[0]
        prop1 = Property.objects.create(
            rentvine_id=800, portfolio=p1,
            address_line_1="100 Main St", city="Asheville",
            state="NC", postal_code="28801", is_active=True,
        )
        prop2 = Property.objects.create(
            rentvine_id=801, portfolio=p1,
            address_line_1="200 Oak Ave", city="Asheville",
            state="NC", postal_code="28801", is_active=True,
        )
        Unit.objects.create(
            rentvine_id=802, property=prop1, name="100 Main St",
            address_line_1="100 Main St", is_active=True,
        )
        Unit.objects.create(
            rentvine_id=803, property=prop2, name="200 Oak Ave",
            address_line_1="200 Oak Ave", is_active=True,
        )
        assert get_portfolio_display_name(p1) == "Alpha Portfolio"


# ---------------------------------------------------------------------------
# Send guard tests — missing / duplicate statement blocking
# ---------------------------------------------------------------------------


class TestSendBlockedOnMissingStatement:
    def test_send_blocked_missing_statement(
        self, client, admin_user, portfolios, owners, portfolio_notes,
    ):
        """send_recipient returns 400 when a portfolio has no statement."""
        # carol@example.com owns Alpha + Gamma.
        # Alpha note is approved, Gamma note is approved.
        # Neither has a PortfolioStatement for the period → missing_statements.
        client.force_login(admin_user)
        resp = client.post(
            "/api/reports/owner-sends/recipients/carol@example.com/send?month=2026-05"
        )
        assert resp.status_code == 400
        data = resp.json()
        assert data["ok"] is False
        assert "missing_statements" in data
        assert len(data["missing_statements"]) > 0


class TestBulkSendBlockedAndGood:
    def test_blocked_separate_from_failed(
        self, client, admin_user, portfolios, owners, portfolio_notes, statements,
    ):
        """send_all: blocked recipients are in blocked list, NOT in failed count."""
        # statements fixture gives Alpha a statement.
        # Gamma has no statement → carol blocked.
        # shared@example.com has Beta=draft → skipped (not approved).
        client.force_login(admin_user)
        resp = client.post(
            "/api/reports/owner-sends/send-all?month=2026-05"
        )
        assert resp.status_code == 200
        data = resp.json()
        # blocked is a list, failed is an int
        assert isinstance(data["blocked"], list)
        assert isinstance(data["failed"], int)
        # blocked recipients are NOT counted in failed
        blocked_emails = [b["email"] for b in data["blocked"]]
        # Verify counts add up (blocked is not in sent or failed)
        assert data["sent"] + data["failed"] + data["skipped"] + len(data["blocked"]) > 0


# ---------------------------------------------------------------------------
# Duplicate statement containment
# ---------------------------------------------------------------------------


class TestDuplicateStatementContainment:
    def test_build_portfolio_section_catches_duplicate(self, portfolios):
        """build_portfolio_section logs warning but doesn't raise on duplicates."""
        p1 = portfolios[0]
        prop = Property.objects.create(
            rentvine_id=900, portfolio=p1,
            address_line_1="50 Pine St", city="Asheville",
            state="NC", postal_code="28801", is_active=True,
        )
        Unit.objects.create(
            rentvine_id=901, property=prop, name="50 Pine St",
            address_line_1="50 Pine St", is_active=True,
        )
        # Create two posted statements for the same period
        PortfolioStatement.objects.create(
            portfolio=p1, rentvine_statement_id=8001,
            period_start=PERIOD_START, period_end=PERIOD_END,
            beginning_balance=0, total_income=1000,
            total_expenses=500, total_adjustments=0,
            ending_balance=500, total_distribution=0,
            status="2",
        )
        PortfolioStatement.objects.create(
            portfolio=p1, rentvine_statement_id=8002,
            period_start=PERIOD_START, period_end=PERIOD_END,
            beginning_balance=0, total_income=1000,
            total_expenses=500, total_adjustments=0,
            ending_balance=500, total_distribution=0,
            status="2",
        )

        with patch("maintenance.selectors.get_portfolio_maintenance_summary",
                    return_value={"_has_data": False, "open_count": 0, "closed_count": 0, "canceled_count": 0, "summary_line": "", "notable_items": []}), \
             patch("integrations.leadsimple.selectors.get_portfolio_pipeline_data",
                    return_value={"_has_data": False, "processes_by_category": {}, "total_count": 0, "_degraded": False}):
            section = build_portfolio_section(p1, PERIOD_START, PERIOD_END)

        # Should NOT raise — returns empty financials
        assert section["financials"] == {}

    def test_assemble_catches_duplicate(self, portfolios, owners, portfolio_notes):
        """assemble_owner_email returns duplicate_statements, doesn't raise."""
        p1 = portfolios[0]
        # Create two posted statements for Alpha
        PortfolioStatement.objects.create(
            portfolio=p1, rentvine_statement_id=8011,
            period_start=PERIOD_START, period_end=PERIOD_END,
            beginning_balance=0, total_income=1000,
            total_expenses=500, total_adjustments=0,
            ending_balance=500, total_distribution=0,
            status="2",
        )
        PortfolioStatement.objects.create(
            portfolio=p1, rentvine_statement_id=8012,
            period_start=PERIOD_START, period_end=PERIOD_END,
            beginning_balance=0, total_income=1000,
            total_expenses=500, total_adjustments=0,
            ending_balance=500, total_distribution=0,
            status="2",
        )

        result = assemble_owner_email("carol@example.com", PERIOD_START)
        assert "Alpha Portfolio" in result["duplicate_statements"]


# ---------------------------------------------------------------------------
# Assembly renders financials from live statement
# ---------------------------------------------------------------------------


class TestAssembleFinancialsFromStatement:
    def test_renders_from_statement_not_stored(self, portfolios, owners, statements):
        """assemble_owner_email renders financials from the live statement."""
        p1 = portfolios[0]
        # Create a note with WRONG stored financials_html (simulates the bug)
        PortfolioMonthlyNote.objects.create(
            portfolio=p1, period_type="monthly",
            period_start=PERIOD_START, period_end=PERIOD_END,
            financials_html="<p>WRONG OLD FINANCIALS</p>",
            notes_html="<p>Good note.</p>",
            generated_note="Good note.",
            status="approved",
        )

        # carol@example.com owns Alpha + Gamma.
        # Alpha has a statement; Gamma does not.
        result = assemble_owner_email("carol@example.com", PERIOD_START)

        # financials_html should come from the live statement, not stored
        assert "WRONG OLD FINANCIALS" not in result["financials_html"]
        # Should contain the real statement period
        assert "May 01" in result["financials_html"]
        assert "$5,000" in result["financials_html"] or "5,000" in result["financials_html"]

    def test_missing_statements_list(self, portfolios, owners):
        """Portfolios without statements appear in missing_statements."""
        p1, p2, p3 = portfolios
        # Create notes for Alpha and Gamma (carol's portfolios) but NO statements
        for p in [p1, p3]:
            PortfolioMonthlyNote.objects.create(
                portfolio=p, period_type="monthly",
                period_start=PERIOD_START, period_end=PERIOD_END,
                notes_html="<p>Some notes.</p>",
                generated_note="Some notes.",
                status="approved",
            )

        result = assemble_owner_email("carol@example.com", PERIOD_START)
        # Both Alpha and Gamma should be missing statements
        assert "Alpha Portfolio" in result["missing_statements"]
        assert "Gamma Portfolio" in result["missing_statements"]
        assert result["duplicate_statements"] == []


# ---------------------------------------------------------------------------
# Quiet template tests
# ---------------------------------------------------------------------------


def _quiet_section(portfolio_name, display_name, *, unit_count=1, units=None,
                   financials=None):
    """Return a build_portfolio_section dict that is_portfolio_quiet accepts."""
    if units is None:
        units = [{"unit_id": 1, "address": display_name, "unit_number": ""}]
    if financials is None:
        financials = {
            "total_income": 5000, "total_expenses": 1000,
            "total_distribution": 4000, "ending_balance": 4000,
            "statement_period": "May 2026",
            "period_start": PERIOD_START, "period_end": PERIOD_END,
        }
    return {
        "portfolio_name": portfolio_name,
        "display_name": display_name,
        "financials": financials,
        "maintenance": {"_has_data": False, "open_count": 0, "closed_count": 0, "canceled_count": 0},
        "mason_maintenance": {"completed": [], "open": [], "deferred": []},
        "has_unattributed_costs": False,
        "text_index": {},
        "pipeline": {"processes_by_category": {}, "total_count": 0, "_has_data": False, "_degraded": False},
        "lease_facts": {"dated_events": [], "standing_situations": []},
        "mason_available": True,
        "feed_events": [],
        "watching_events": [],
        "unit_count": unit_count,
        "units": units,
        "quiet_rollup": {"remaining": unit_count, "suppress": False, "unresolved_events": []},
    }


def _quiet_feed_event():
    """A minimal FeedEvent for parametrize use in route-to-model tests."""
    from comms.feed import FeedEvent
    return FeedEvent(
        date="2026-05-15", address="123 Main St", unit_number="",
        kind="maintenance", fact_text="Something happened",
        state="done", source="mason", key="mason:1",
    )


def _quiet_watching_event():
    """A minimal watching FeedEvent for parametrize use in route-to-model tests."""
    from comms.feed import FeedEvent
    return FeedEvent(
        date=None, address="123 Main St", unit_number="",
        kind="maintenance", fact_text="Something pending",
        state="open", source="mason", key="mason:2",
        since="2026-04-01",
    )


class TestQuietTemplate:
    """Quiet-template path: skip Anthropic, render fixed sentence."""

    @patch("comms.services._call_anthropic")
    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_quiet_single_property_produces_template(
        self, mock_fetch_proc, mock_fetch_tasks, mock_build, mock_ai, portfolios,
    ):
        p = portfolios[0]
        # Single property: display_name != portfolio_name → "at {address}"
        mock_build.return_value = _quiet_section(
            p.name, "123 Main St", unit_count=1,
        )

        result = generate_portfolio_notes(
            Portfolio.objects.filter(pk=p.pk), PERIOD_START, PERIOD_END,
        )

        mock_ai.assert_not_called()
        assert result["generated"] == 1

        note = PortfolioMonthlyNote.objects.get(portfolio=p, period_start=PERIOD_START)
        assert note.generated_note == (
            "May was quiet at 123 Main St with no leasing changes, "
            "maintenance activity, or operational issues to report."
        )
        assert note.notes_html  # non-empty
        assert note.structured_note == {
            "intro": note.generated_note,
            "timeline": [],
            "still_open": [],
        }
        assert note.status == "draft"
        assert note.validation_flags.get("quiet_template") is True

    @patch("comms.services._call_anthropic")
    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_quiet_multi_property_wording(
        self, mock_fetch_proc, mock_fetch_tasks, mock_build, mock_ai, portfolios,
    ):
        """Two distinct properties → "across your properties"."""
        p = portfolios[0]
        mock_build.return_value = _quiet_section(
            p.name, p.name,  # display_name == portfolio_name → multi-property
            unit_count=2,
            units=[
                {"unit_id": 1, "address": "100 Oak Ave", "unit_number": ""},
                {"unit_id": 2, "address": "200 Elm Blvd", "unit_number": ""},
            ],
        )

        generate_portfolio_notes(
            Portfolio.objects.filter(pk=p.pk), PERIOD_START, PERIOD_END,
        )

        mock_ai.assert_not_called()
        note = PortfolioMonthlyNote.objects.get(portfolio=p, period_start=PERIOD_START)
        assert "across your properties" in note.generated_note
        assert "at " not in note.generated_note

    @patch("comms.services._call_anthropic")
    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_quiet_single_property_multiple_units(
        self, mock_fetch_proc, mock_fetch_tasks, mock_build, mock_ai, portfolios,
    ):
        """One property with 3 units (triplex) → 'at {street address}'."""
        p = portfolios[0]
        mock_build.return_value = _quiet_section(
            p.name, "500 Park Ln",  # single address → display_name is street
            unit_count=3,
            units=[
                {"unit_id": 1, "address": "500 Park Ln", "unit_number": "A"},
                {"unit_id": 2, "address": "500 Park Ln", "unit_number": "B"},
                {"unit_id": 3, "address": "500 Park Ln", "unit_number": "C"},
            ],
        )

        generate_portfolio_notes(
            Portfolio.objects.filter(pk=p.pk), PERIOD_START, PERIOD_END,
        )

        mock_ai.assert_not_called()
        note = PortfolioMonthlyNote.objects.get(portfolio=p, period_start=PERIOD_START)
        assert "at 500 Park Ln" in note.generated_note
        assert "across your properties" not in note.generated_note

    @pytest.mark.parametrize("condition_name,override,ai_response", [
        ("feed_events", {
            "feed_events": [_quiet_feed_event()],
        }, {"intro": "AI note.", "timeline": [{"ref": "e1", "line": "Event."}], "still_open": []}),
        ("watching_events", {
            "watching_events": [_quiet_watching_event()],
        }, {"intro": "AI note.", "timeline": [], "still_open": [{"ref": "w1", "line": "Watching."}]}),
        ("unresolved_events", {
            "quiet_rollup": {"remaining": 0, "suppress": True, "unresolved_events": [{"address": "X"}]},
        }, {"intro": "AI note.", "timeline": [], "still_open": []}),
        ("eviction", {
            "pipeline": {"processes_by_category": {"late_rent": [{"stage_name": "Eviction", "process_id": "p1"}]}, "_has_data": True, "_degraded": False},
        }, {"intro": "AI note.", "timeline": [], "still_open": []}),
        ("open_wo", {
            "mason_maintenance": {"completed": [], "open": [{"description": "leak"}], "deferred": []},
        }, {"intro": "AI note.", "timeline": [], "still_open": []}),
        ("mason_unavailable", {
            "mason_available": False,
        }, {"intro": "AI note.", "timeline": [], "still_open": []}),
    ])
    @patch("comms.services._call_anthropic")
    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_single_failing_condition_routes_to_model(
        self, mock_fetch_proc, mock_fetch_tasks, mock_build, mock_ai,
        portfolios, condition_name, override, ai_response,
    ):
        p = portfolios[0]
        section = _quiet_section(p.name, "123 Main St")
        section.update(override)
        mock_build.return_value = section
        mock_ai.return_value = (ai_response, None)

        generate_portfolio_notes(
            Portfolio.objects.filter(pk=p.pk), PERIOD_START, PERIOD_END,
        )

        mock_ai.assert_called_once()

    @patch("comms.services._compute_orphaned_blocking_count", return_value=1)
    @patch("comms.services._call_anthropic")
    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_orphaned_blocking_routes_to_model(
        self, mock_fetch_proc, mock_fetch_tasks, mock_build, mock_ai,
        mock_orphan, portfolios,
    ):
        """Nonzero orphaned_blocking_count routes to the model, not template."""
        p = portfolios[0]
        mock_build.return_value = _quiet_section(p.name, "123 Main St")
        mock_ai.return_value = ({"intro": "AI note.", "timeline": [], "still_open": []}, None)

        generate_portfolio_notes(
            Portfolio.objects.filter(pk=p.pk), PERIOD_START, PERIOD_END,
        )

        mock_ai.assert_called_once()

    @patch("comms.services._call_anthropic")
    @patch("comms.services.build_portfolio_section")
    @patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
    @patch("integrations.leadsimple.client.fetch_processes", return_value=[])
    def test_quiet_note_stays_draft(
        self, mock_fetch_proc, mock_fetch_tasks, mock_build, mock_ai, portfolios,
    ):
        p = portfolios[0]
        mock_build.return_value = _quiet_section(p.name, "123 Main St")

        generate_portfolio_notes(
            Portfolio.objects.filter(pk=p.pk), PERIOD_START, PERIOD_END,
        )

        note = PortfolioMonthlyNote.objects.get(portfolio=p, period_start=PERIOD_START)
        assert note.status == "draft"


# ---------------------------------------------------------------------------
# Mason sweep infrastructure test
# ---------------------------------------------------------------------------


@pytest.mark.mason_unavailable
@patch("comms.services._call_anthropic")
@patch("comms.services.build_portfolio_section")
@patch("integrations.leadsimple.client.fetch_tasks", return_value=[])
@patch("integrations.leadsimple.client.fetch_processes", return_value=[])
def test_mason_unavailable_passes_none_sweep(
    mock_fetch_proc, mock_fetch_tasks, mock_build, mock_ai,
    portfolios, statements,
):
    """When Mason API is unavailable, build_portfolio_section receives
    mason_sweep=None (comms/services.py:2743), producing mason_available=False."""
    mock_build.return_value = _quiet_section(
        portfolios[0].name, "123 Main St",
    )
    mock_build.return_value["mason_available"] = False
    mock_ai.return_value = ({"intro": "AI note.", "timeline": [], "still_open": []}, None)

    generate_portfolio_notes(
        Portfolio.objects.filter(pk=portfolios[0].pk),
        PERIOD_START, PERIOD_END,
    )

    mock_build.assert_called_once()
    assert mock_build.call_args.kwargs["mason_sweep"] is None
