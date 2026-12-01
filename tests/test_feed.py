"""
tests/test_feed.py — Pure-logic tests for the feed builder.

No Django setup needed, no DB fixtures.
"""
from maintenance.work_order_dates import completed_event_date, cancelled_event_date
from comms.feed import (
    FeedEvent,
    from_mason_fact,
    from_process_fact,
    from_lease_fact,
    build_feed,
    render_feed_block,
    render_watching_block,
    _contains_recommendation,
    _mason_key,
    recommendation_event,
)


# ── Helpers ────────────────────────────────────────────────────────────

PERIOD_START = "2026-11-01"
PERIOD_END = "2026-11-30"


def _mason_completed_fact(**overrides):
    """Minimal completed Mason fact dict."""
    base = {
        "address": "123 Main St",
        "unit_number": "",
        "description": "Fix faucet",
        "work_performed_note": "",
        "completed_date": "2026-11-15",
        "cost": None,
        "rentvine_id": 42,
    }
    base.update(overrides)
    return base


def _mason_open_fact(**overrides):
    base = {
        "address": "456 Oak Ave",
        "unit_number": "B",
        "description": "Broken window",
        "status": "open",
        "open_since": "2026-11-05",
        "scheduled_date": None,
    }
    base.update(overrides)
    return base


def _mason_deferred_fact(**overrides):
    base = {
        "address": "100 Elm St",
        "unit_number": "",
        "description": "Replace outlet",
        "cancelled_date": "2026-11-10",
        "cancel_reason": "Owner declined",
    }
    base.update(overrides)
    return base


def _process_fact(**overrides):
    base = {
        "process_id": "9001",
        "name": "Late Rent - 123 Main St",
        "category": "late_rent",
        "stage_name": "Notice Sent",
        "stage_status": "active",
        "created_at": "2026-11-10T12:00:00-05:00",
        "closed_at": None,
        "address": "123 Main St",
        "unit_number": "",
        "status_line": "Notice sent, waiting for response",
        "activity_band": "lightly worked",
        "surfaced_fragments": [],
    }
    base.update(overrides)
    return base


# =====================================================================
# 1. Date chain tests — completed
# =====================================================================

def test_mason_completed_date_chain_sc_work_done_wins():
    fact = {
        "sc_work_done_date": "2026-11-03",
        "visit_logdate": "2026-10-01",
        "local_date_closed": "2026-11-02",
        "completed_date": "2026-11-01",
    }
    assert completed_event_date(fact) == "2026-11-03"


def test_mason_completed_date_chain_visit_fallback():
    fact = {
        "visit_logdate": "2026-10-01",
        "local_date_closed": "2026-11-02",
        "completed_date": "2026-11-01",
    }
    assert completed_event_date(fact) == "2026-10-01"


def test_mason_completed_date_chain_local_closed_fallback():
    fact = {
        "local_date_closed": "2026-11-02",
        "completed_date": "2026-11-01",
    }
    assert completed_event_date(fact) == "2026-11-02"


def test_mason_completed_date_chain_completed_date_fallback():
    fact = {
        "completed_date": "2026-11-01",
    }
    assert completed_event_date(fact) == "2026-11-01"


# =====================================================================
# 2. Date chain tests — cancelled
# =====================================================================

def test_mason_cancelled_date_chain_sc_cancelled_wins():
    fact = {
        "sc_cancelled_date": "2026-11-05",
        "local_date_closed": "2026-11-10",
        "cancelled_date": "2026-11-08",
    }
    assert cancelled_event_date(fact) == "2026-11-05"


def test_mason_cancelled_date_chain_local_closed_fallback():
    fact = {
        "local_date_closed": "2026-11-10",
        "cancelled_date": "2026-11-08",
    }
    assert cancelled_event_date(fact) == "2026-11-10"


# =====================================================================
# 3. Feed builder — open items
# =====================================================================

def test_open_before_month_watching_only():
    """Open WO reported before month → Watching only, no dated line."""
    fact = _mason_open_fact(open_since="2026-10-15")
    ev = from_mason_fact(fact, "open")
    # Override date to be from fact's created_at (before month)
    ev2 = FeedEvent(
        date="2026-10-15",
        address=ev.address,
        unit_number=ev.unit_number,
        kind=ev.kind,
        fact_text=ev.fact_text,
        state="open",
        source="mason",
        key=ev.key,
    )
    feed, watching = build_feed([ev2], PERIOD_START, PERIOD_END)
    assert len(feed) == 0
    assert len(watching) == 1
    assert watching[0].key == ev2.key


def test_open_in_month_feed_and_watching():
    """Open WO reported inside month → both dated line and watching pointer."""
    fact = _mason_open_fact(open_since="2026-11-05")
    ev = from_mason_fact(fact, "open")
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert len(watching) == 1
    assert feed[0].key == watching[0].key


def test_standing_lease_watching_only():
    """Standing lease (notice_pending_move_out) → Watching only."""
    fact = {
        "type": "notice_pending_move_out",
        "notice_date": "2026-10-01",
        "expected_move_out_date": "2026-12-31",
        "rent_amount": None,
        "address": "789 Pine Rd",
        "unit_number": "",
    }
    ev = from_lease_fact(fact, "standing")
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 0
    assert len(watching) == 1


def test_standing_process_watching_only():
    """Open process created before month → Watching only, with since."""
    fact = _process_fact(created_at="2026-09-15T10:00:00-05:00")
    ev = from_process_fact(fact)
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 0
    assert len(watching) == 1
    assert watching[0].since == "2026-09-15"


def test_process_created_in_month_feed():
    """Open process created inside month → dated line + watching."""
    fact = _process_fact(created_at="2026-11-10T12:00:00-05:00")
    ev = from_process_fact(fact)
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert feed[0].date == "2026-11-10"
    assert len(watching) == 1


def test_process_closed_in_month_feed():
    """Closed process → dated line on closed_at, no watching."""
    fact = _process_fact(
        closed_at="2026-11-20T14:00:00-05:00",
        created_at="2026-10-01T10:00:00-05:00",
    )
    ev = from_process_fact(fact)
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert feed[0].date == "2026-11-20"
    assert len(watching) == 0


# =====================================================================
# 4. Sort and dedup
# =====================================================================

def test_feed_sorted_ascending():
    ev1 = FeedEvent("2026-11-20", "B St", "", "completed", "job B", "done", "mason", "mason:2")
    ev2 = FeedEvent("2026-11-05", "A St", "", "completed", "job A", "done", "mason", "mason:1")
    feed, _ = build_feed([ev1, ev2], PERIOD_START, PERIOD_END)
    assert feed[0].date == "2026-11-05"
    assert feed[1].date == "2026-11-20"


def test_feed_dedup_by_key():
    ev1 = FeedEvent("2026-11-05", "A St", "", "completed", "job A v1", "done", "mason", "mason:1")
    ev2 = FeedEvent("2026-11-06", "A St", "", "completed", "job A v2", "done", "mason", "mason:1")
    feed, _ = build_feed([ev1, ev2], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert feed[0].fact_text == "job A v1"  # first wins


def test_watching_no_duplicates_from_feed():
    """An open event creates both feed + watching — only one watching entry."""
    ev = FeedEvent("2026-11-10", "A St", "", "open", "stuff", "open", "mason", "mason:1")
    feed, watching = build_feed([ev, ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert len(watching) == 1


# =====================================================================
# 5. Named regression tests (26 Sellers, Alleman keys)
# =====================================================================

def test_26_sellers_sc_vs_visit():
    """26 Sellers: sc work_done Nov 3 beats visit logDate Oct 1, event date Nov 3."""
    fact = {
        "sc_work_done_date": "2026-11-03",
        "visit_logdate": "2026-10-01",
        "local_date_closed": None,
        "completed_date": "2026-10-01",
    }
    assert completed_event_date(fact) == "2026-11-03"


def test_alleman_keys_sc_vs_local():
    """Alleman keys: sc work_done Oct 30 beats local.date_closed Nov 2, event date Oct 30."""
    fact = {
        "sc_work_done_date": "2026-10-30",
        "visit_logdate": None,
        "local_date_closed": "2026-11-02",
        "completed_date": "2026-10-22",
    }
    assert completed_event_date(fact) == "2026-10-30"


# =====================================================================
# 6. Additional tests (original batch)
# =====================================================================

def test_completed_line_folds_reported_date():
    """Completed WO: the reported (created) date is folded into fact_text."""
    fact = _mason_completed_fact(created_at="2026-10-20")
    ev = from_mason_fact(fact, "completed")
    assert "reported 2026-10-20" in ev.fact_text


def test_completed_in_month_reported_before_month_is_one_line():
    """Job reported before month, completed inside → ONE feed line on completion date."""
    fact = _mason_completed_fact(
        completed_date="2026-11-15",
        sc_work_done_date="2026-11-15",
        created_at="2026-10-01",
    )
    ev = from_mason_fact(fact, "completed")
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert feed[0].date == "2026-11-15"
    assert len(watching) == 0


def test_cancelled_line_keeps_cancel_reason():
    """Deferred WO: cancel reason stays in fact_text on the feed line."""
    fact = _mason_deferred_fact(cancelled_date="2026-11-10")
    ev = from_mason_fact(fact, "deferred")
    assert "Owner declined" in ev.fact_text
    # Also shows up in feed (inside period)
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert "Owner declined" in feed[0].fact_text


def test_eviction_watching_line_carries_since_date():
    """Eviction (open process created before month) → Watching with since date."""
    fact = _process_fact(
        category="late_rent",
        stage_name="Eviction Filed",
        created_at="2026-09-01T10:00:00-05:00",
    )
    ev = from_process_fact(fact)
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 0
    assert len(watching) == 1
    assert watching[0].since == "2026-09-01"


def test_feed_key_shared_between_feed_and_watching_pointer():
    """An open event inside the month: feed and watching share the same key."""
    fact = _mason_open_fact(open_since="2026-11-05")
    ev = from_mason_fact(fact, "open")
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert len(watching) == 1
    assert feed[0].key == watching[0].key


def test_sc_work_done_most_recent_event_wins():
    """The _resolve_sc_status_date helper picks the most recent event.

    This tests the pure date chain only — the enrichment helper
    (_resolve_sc_status_date) is in integrations/mason/services.py and
    requires the Mason sweep to run. We test the downstream chain.
    """
    fact = {
        "sc_work_done_date": "2026-11-03",
        "visit_logdate": "2026-10-01",
        "completed_date": "2026-10-01",
    }
    assert completed_event_date(fact) == "2026-11-03"


def test_empty_unit_renders_address_only():
    """When unit_number is empty, location is address only (no dash)."""
    ev = FeedEvent(
        "2026-11-01", "100 Main St", "", "completed", "stuff", "done", "mason", "k"
    )
    assert ev.location == "100 Main St"
    assert " - " not in ev.location


def test_unit_label_uses_dash_format():
    """When unit_number is present, format is 'address - unit'."""
    ev = FeedEvent(
        "2026-11-01", "100 Main St", "2A", "completed", "stuff", "done", "mason", "k"
    )
    assert ev.location == "100 Main St - 2A"
    assert ", Unit" not in ev.location


# =====================================================================
# 7. 3a-FIX new tests
# =====================================================================

def test_open_wos_same_description_different_units_both_kept():
    """Two open WOs with same description on different units → both kept."""
    fact_a = _mason_open_fact(
        address="100 Main St", unit_number="A",
        description="Replace smoke detector",
        open_since="2026-11-05",
    )
    fact_b = _mason_open_fact(
        address="100 Main St", unit_number="B",
        description="Replace smoke detector",
        open_since="2026-11-06",
    )
    ev_a = from_mason_fact(fact_a, "open")
    ev_b = from_mason_fact(fact_b, "open")
    # Keys must differ because units differ
    assert ev_a.key != ev_b.key
    feed, watching = build_feed([ev_a, ev_b], PERIOD_START, PERIOD_END)
    assert len(feed) == 2
    assert len(watching) == 2


def test_mason_key_never_bare_description():
    """_mason_key never returns a key that is just 'mason:<description>'."""
    # With rentvine_id
    fact_rv = {"rentvine_id": 99, "address": "A", "unit_number": "", "description": "Fix door"}
    assert _mason_key(fact_rv) == "mason:99"

    # Without rentvine_id — includes address and unit_number
    fact_no_rv = {"address": "A St", "unit_number": "2", "description": "Fix door"}
    key = _mason_key(fact_no_rv)
    assert key == "mason:A St|2|Fix door"
    assert "|" in key  # proves it is not bare description


def test_deferred_in_month_has_feed_line_and_pointer_with_reason():
    """Deferred WO inside the month → feed line + watching pointer with reason."""
    fact = _mason_deferred_fact(cancelled_date="2026-11-10")
    ev = from_mason_fact(fact, "deferred")
    assert ev.state == "deferred"

    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert feed[0].date == "2026-11-10"
    assert "Owner declined" in feed[0].fact_text

    assert len(watching) == 1
    assert watching[0].key == feed[0].key
    assert "deferred: Owner declined" in watching[0].fact_text
    assert watching[0].since == "2026-11-10"


def test_deferred_outside_month_watching_only_with_reason_and_since():
    """Deferred WO outside the month → Watching only, with reason and since."""
    fact = _mason_deferred_fact(cancelled_date="2026-10-05")
    ev = from_mason_fact(fact, "deferred")

    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 0
    assert len(watching) == 1
    assert "deferred: Owner declined" in watching[0].fact_text
    assert watching[0].since == "2026-10-05"


def test_done_event_outside_period_not_in_feed():
    """A done event whose date is outside the period is silently dropped."""
    ev = FeedEvent(
        "2026-10-15", "A St", "", "completed", "old job", "done", "mason", "mason:99"
    )
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 0
    assert len(watching) == 0


def test_tech_recommendation_becomes_watching_entry():
    """Completed WO with tech recommendation → standing Watching entry."""
    fact = _mason_completed_fact(
        work_performed_note="We recommend replacing the water heater",
    )
    rec = recommendation_event(fact)
    assert rec is not None
    assert rec.state == "standing"
    assert rec.kind == "tech_recommendation"
    assert "recommend replacing" in rec.fact_text
    assert rec.key.endswith(":rec")

    # Goes to watching only via build_feed
    feed, watching = build_feed([rec], PERIOD_START, PERIOD_END)
    assert len(feed) == 0
    assert len(watching) == 1


def test_completed_without_recommendation_returns_none():
    """Completed WO without a recommendation → recommendation_event returns None."""
    fact = _mason_completed_fact(
        work_performed_note="Replaced the faucet cartridge, running fine now",
    )
    assert recommendation_event(fact) is None


def test_open_pointer_carries_short_description():
    """Watching pointer for open item inside month carries short description."""
    fact = _mason_open_fact(
        description="A very long work order description that goes on and on",
        open_since="2026-11-05",
    )
    ev = from_mason_fact(fact, "open")
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(watching) == 1
    pointer = watching[0]
    # fact_text should be the first pipe-segment (the description), truncated to 60
    assert pointer.fact_text == "A very long work order description that goes on and on"
    assert pointer.fact_text != ev.fact_text  # not the full text with status etc.
    assert len(pointer.fact_text) <= 60


# =====================================================================
# 8. Stage 3b — process fact [ID] prefix and category param
# =====================================================================

def test_process_fact_text_starts_with_id():
    """from_process_fact must prefix fact_text with [process_id]."""
    fact = _process_fact(process_id="9001")
    ev = from_process_fact(fact)
    assert ev.fact_text.startswith("[9001] ")


def test_process_category_param_sets_kind():
    """Passing category= to from_process_fact overrides fact's category for kind."""
    fact = _process_fact()
    ev = from_process_fact(fact, category="renewal")
    assert ev.kind == "renewal"


def test_watching_only_process_line_carries_id():
    """Open process created before month → Watching only, [ID] in fact_text."""
    fact = _process_fact(process_id="7777", created_at="2026-09-15T10:00:00-05:00")
    ev = from_process_fact(fact)
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 0
    assert len(watching) == 1
    assert "[7777]" in watching[0].fact_text


# =====================================================================
# 9. Stage 3b-FIX — renderer normalization
# =====================================================================

def test_render_feed_line_is_single_line_for_multiline_text():
    """Feed renderer collapses newlines/tabs in fact_text to spaces."""
    ev = FeedEvent(
        "2026-11-05", "100 Main St", "A", "completed",
        "Fixed door\n\n-------\nmason: x", "done", "mason", "mason:99",
    )
    block = render_feed_block([ev])
    # Header + one event line = two lines total
    event_lines = block.split("\n")[1:]
    assert len(event_lines) == 1
    assert "\n" not in event_lines[0]
    assert "Fixed door" in event_lines[0]
    assert "mason: x" in event_lines[0]


def test_render_watching_line_is_single_line_for_multiline_text():
    """Watching renderer collapses newlines/tabs in fact_text to spaces."""
    ev = FeedEvent(
        None, "100 Main St", "A", "open",
        "Leaking pipe\n\n-------\nmason: y", "open", "mason", "mason:88",
        since="2026-10-01",
    )
    block = render_watching_block([ev])
    # Header + one event line = two lines total
    event_lines = block.split("\n")[1:]
    assert len(event_lines) == 1
    assert "\n" not in event_lines[0]
    assert "Leaking pipe" in event_lines[0]
    assert "mason: y" in event_lines[0]
