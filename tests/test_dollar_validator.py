"""Tests for _validate_dollar_amounts and _extract_leasing_dollar_amounts."""

import re

from comms.feed import FeedEvent
from comms.services import _validate_dollar_amounts, _extract_leasing_dollar_amounts, _DOLLAR_RE


def test_validate_allows_leasing_rents():
    """Dollar validator accepts leasing rent amounts passed via leasing_amounts."""
    ai_result = {
        "intro": "Rent was adjusted from $1,850 to $1,795.",
        "maintenance_summary": "",
        "watching": "Currently asking $1,795.",
        "process_summaries": {},
    }
    cost_facts = {}  # no maintenance costs
    leasing_amounts = {"$1,850", "$1,795"}

    mismatches = _validate_dollar_amounts(ai_result, cost_facts, leasing_amounts)
    assert mismatches == [], f"Expected no mismatches, got {mismatches}"


def test_validate_rejects_unknown_dollar():
    """Dollar validator still rejects amounts not in cost_facts or leasing_amounts."""
    ai_result = {
        "intro": "Total renovation cost was $5,000.",
        "maintenance_summary": "",
        "watching": "",
        "process_summaries": {},
    }
    cost_facts = {}
    leasing_amounts = {"$1,795"}

    mismatches = _validate_dollar_amounts(ai_result, cost_facts, leasing_amounts)
    assert mismatches == ["$5,000"]


def test_validate_allows_cents_variant():
    """AI text "$1,795.00" is allowed when leasing_amounts has "$1,795"."""
    ai_result = {
        "intro": "Asking rent is $1,795.00.",
        "maintenance_summary": "",
        "watching": "",
        "process_summaries": {},
    }
    cost_facts = {}
    # Build leasing_amounts as _extract_leasing_dollar_amounts would: "$1,795"
    # plus the .00 variant automatically added when no decimal in the original.
    leasing_amounts = {"$1,795", "$1,795.00"}

    mismatches = _validate_dollar_amounts(ai_result, cost_facts, leasing_amounts)
    assert mismatches == [], f"Expected no mismatches, got {mismatches}"


def test_extract_reads_feedevent_objects():
    """_extract_leasing_dollar_amounts reads FeedEvent dataclass attributes."""
    leasing_event = FeedEvent(
        date="2026-11-18",
        address="90 Moody Ave",
        unit_number="",
        kind="price_change",
        fact_text="rent adjusted from $1,850 to $1,795",
        state="done",
        source="leasing",
        key="leasing:1:price_change:2026-11-18",
    )
    mason_event = FeedEvent(
        date="2026-11-05",
        address="90 Moody Ave",
        unit_number="",
        kind="completed",
        fact_text="paid $605",
        state="done",
        source="mason",
        key="mason:1:completed",
    )

    result = _extract_leasing_dollar_amounts([leasing_event, mason_event], [])
    assert "$1,850" in result
    assert "$1,795" in result
    assert "$605" not in result


def test_extract_ignores_dict_without_leasing_source():
    """_extract_leasing_dollar_amounts skips dict events whose source != 'leasing'."""
    mason_dict = {"source": "mason", "fact_text": "paid $400"}
    leasing_dict = {"source": "leasing", "fact_text": "asking $2,100"}

    result = _extract_leasing_dollar_amounts([mason_dict, leasing_dict], [])
    assert "$2,100" in result
    assert "$400" not in result


def test_regex_no_trailing_comma():
    """Dollar amounts followed by a comma in prose extract without the comma."""
    text = "from $2,599 to $2,499, then to $2,449, and most recently to $2,349"
    found = _DOLLAR_RE.findall(text)
    assert found == ["$2,599", "$2,499", "$2,449", "$2,349"]


def test_regex_unformatted_amount():
    """Unformatted amount like $1500 extracts as $1500, not $150."""
    found = _DOLLAR_RE.findall("rent is $1500 per month")
    assert found == ["$1500"]


def test_extract_includes_lease_source():
    """_extract_leasing_dollar_amounts includes source='lease' events."""
    lease_event = FeedEvent(
        date=None,
        address="123 Main St",
        unit_number="",
        kind="notice_pending_move_out",
        fact_text="notice pending move out | notice 2026-10-15 | expected move-out 2026-12-31 | rent $1,500.00",
        state="standing",
        source="lease",
        key="lease:123 Main St::notice_pending_move_out",
    )
    result = _extract_leasing_dollar_amounts([], [lease_event])
    assert "$1,500.00" in result
