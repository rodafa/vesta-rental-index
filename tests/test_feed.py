"""
tests/test_feed.py — Pure-logic tests for the feed builder.

No Django setup needed, no DB fixtures.
"""
from maintenance.work_order_dates import completed_event_date, cancelled_event_date
from comms.feed import (
    FeedEvent,
    from_mason_fact,
    from_process_fact,
    build_maintenance_text_index,
    maintenance_fact_text,
    _shorten,
    _humanize_category,
    from_lease_fact,
    from_leasing_snapshots,
    build_feed,
    render_feed_block,
    render_watching_block,
    _contains_recommendation,
    _format_rent,
    _mason_key,
    _resolve_display_date,
    _split_leasing_address,
    recommendation_event,
    _redact_vendor,
    _strip_corp_suffix,
    _redact_vendor_from_title,
    is_portfolio_quiet,
    enrich_structured_note,
    _normalize_ref,
    _scheduled_date_has_passed,
    _build_listing_line,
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
    """Ruling 12.22: open WO reported inside month → Feed only, no watching."""
    fact = _mason_open_fact(open_since="2026-11-05")
    ev = from_mason_fact(fact, "open")
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert len(watching) == 0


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
    """Ruling 12.22: open process created inside month → Feed only."""
    fact = _process_fact(created_at="2026-11-10T12:00:00-05:00")
    ev = from_process_fact(fact)
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert feed[0].date == "2026-11-10"
    assert len(watching) == 0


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
    """Ruling 12.22: open event in period → Feed only, no watching entry."""
    ev = FeedEvent("2026-11-10", "A St", "", "open", "stuff", "open", "mason", "mason:1")
    feed, watching = build_feed([ev, ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert len(watching) == 0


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
    """Ruling 12.22: open event inside month → Feed only, no watching pointer."""
    fact = _mason_open_fact(open_since="2026-11-05")
    ev = from_mason_fact(fact, "open")
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert len(watching) == 0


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
    assert len(watching) == 0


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


def test_deferred_in_month_has_feed_line_and_short_pointer():
    """Ruling 12.22: deferred WO inside month → Feed only, no watching pointer."""
    fact = _mason_deferred_fact(cancelled_date="2026-11-10")
    ev = from_mason_fact(fact, "deferred")
    assert ev.state == "deferred"

    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert feed[0].date == "2026-11-10"
    assert "Owner declined" in feed[0].fact_text

    assert len(watching) == 0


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
    """Watching pointer for open item BEFORE period carries text from text_index."""
    fact = _mason_open_fact(
        work_order_number="12345",
        open_since="2026-10-05",
    )
    text_index = {
        "12345": {
            "title": "Replace kitchen faucet and disposal unit",
            "ai_summary": "",
            "vendor_name": "",
            "date_closed": None,
        },
    }
    ev = from_mason_fact(fact, "open", text_index=text_index)
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 0
    assert len(watching) == 1
    pointer = watching[0]
    assert "Replace kitchen faucet and disposal unit" in pointer.fact_text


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


# =====================================================================
# 10. Leasing snapshots — date resolution
# =====================================================================

def test_resolve_date_same_month():
    assert _resolve_display_date("Nov 18", "2026-11-17", "2026-11-23") == "2026-11-18"


def test_resolve_date_next_month():
    assert _resolve_display_date("Dec 4", "2026-11-24", "2026-11-30") == "2026-12-04"


def test_resolve_date_jan_in_dec_note():
    assert _resolve_display_date("Jan 5", "2026-12-28", "2027-01-03") == "2027-01-05"


def test_resolve_date_dec_in_jan_note():
    assert _resolve_display_date("Dec 28", "2027-01-05", "2027-01-11") == "2026-12-28"


def test_resolve_date_time_suffix():
    assert _resolve_display_date("Dec 4 at 2:00pm", "2026-11-24", "2026-11-30") == "2026-12-04"


def test_resolve_date_invalid():
    assert _resolve_display_date(None, "2026-11-01", "2026-11-30") is None
    assert _resolve_display_date("", "2026-11-01", "2026-11-30") is None
    assert _resolve_display_date("Foo 3", "2026-11-01", "2026-11-30") is None
    assert _resolve_display_date("Feb 30", "2026-02-01", "2026-02-28") is None


def test_resolve_date_past_only_old_listing():
    """past_only=True: Sep 20 within a Nov note stays 2026."""
    assert _resolve_display_date(
        "Sep 20", "2026-11-24", "2026-11-30", past_only=True,
    ) == "2026-09-20"


def test_resolve_date_past_only_across_year():
    """past_only=True: Dec 20 in a Jan 2027 note -> 2026-12-20."""
    assert _resolve_display_date(
        "Dec 20", "2027-01-05", "2027-01-11", past_only=True,
    ) == "2026-12-20"


def test_resolve_date_past_only_same_month():
    """past_only=True: Nov 18 within a Nov note stays 2026."""
    assert _resolve_display_date(
        "Nov 18", "2026-11-24", "2026-11-30", past_only=True,
    ) == "2026-11-18"


# =====================================================================
# 11. Leasing snapshots — price changes
# =====================================================================

def test_price_change_event():
    snaps = [{
        "period_start": "2026-11-17", "period_end": "2026-11-23",
        "unit_contexts": [{
            "unit_id": 145,
            "address": "90 Moody Avenue - Unit #2",
            "advertised_rent": "1795.00",
            "days_on_market": 4,
            "rentengine_status": "Available",
            "price_changes": [
                {"old_rent": "1850.00", "new_rent": "1795.00", "date_display": "Nov 18"},
            ],
            "since_listed": {},
            "since_listed_date_display": None,
            "upcoming_tours": [],
        }],
    }]
    events = from_leasing_snapshots(snaps, "2026-11-01", "2026-11-30")
    price = [e for e in events if e.kind == "listing_price_change"]
    assert len(price) == 1
    ev = price[0]
    assert ev.date == "2026-11-18"
    assert ev.fact_text == "listing price lowered from $1,850 to $1,795"
    assert ev.state == "done"
    assert ev.source == "leasing"
    assert ev.key == "leasing:145:listing_price_change:2026-11-18"
    assert ev.address == "90 Moody Avenue"
    assert ev.unit_number == "Unit #2"


def test_price_change_deduped_across_weeks():
    """Note A has the change, Note B has []: exactly one event."""
    ctx_base = {
        "unit_id": 145, "address": "90 Moody Avenue - Unit #2",
        "advertised_rent": "1795.00", "days_on_market": 4,
        "rentengine_status": "Available", "since_listed": {},
        "since_listed_date_display": None, "upcoming_tours": [],
    }
    snap_a = {
        "period_start": "2026-11-17", "period_end": "2026-11-23",
        "unit_contexts": [{
            **ctx_base,
            "price_changes": [
                {"old_rent": "1850.00", "new_rent": "1795.00", "date_display": "Nov 18"},
            ],
        }],
    }
    snap_b = {
        "period_start": "2026-11-24", "period_end": "2026-11-30",
        "unit_contexts": [{
            **ctx_base, "days_on_market": 11,
            "price_changes": [],
            "since_listed": {"leads": 1, "showings_completed": 0, "applications_received": 0},
            "since_listed_date_display": "Nov 18",
        }],
    }
    events = from_leasing_snapshots([snap_a, snap_b], "2026-11-01", "2026-11-30")
    assert len([e for e in events if e.kind == "listing_price_change"]) == 1


def test_two_price_changes_two_events():
    snaps = [{
        "period_start": "2026-11-17", "period_end": "2026-11-23",
        "unit_contexts": [{
            "unit_id": 145, "address": "90 Moody Avenue - Unit #2",
            "advertised_rent": "1795.00", "days_on_market": 4,
            "rentengine_status": "Available",
            "price_changes": [
                {"old_rent": "1900.00", "new_rent": "1850.00", "date_display": "Nov 15"},
                {"old_rent": "1850.00", "new_rent": "1795.00", "date_display": "Nov 18"},
            ],
            "since_listed": {}, "since_listed_date_display": None,
            "upcoming_tours": [],
        }],
    }]
    events = from_leasing_snapshots(snaps, "2026-11-01", "2026-11-30")
    price = [e for e in events if e.kind == "listing_price_change"]
    assert len(price) == 2
    assert price[0].date == "2026-11-15"
    assert price[1].date == "2026-11-18"


# =====================================================================
# 12. Leasing snapshots — standing status events
# =====================================================================

def test_status_uses_latest_snapshot():
    snap_a = {
        "period_start": "2026-11-10", "period_end": "2026-11-16",
        "unit_contexts": [{
            "unit_id": 121, "address": "34 Huffman Road - Unit A",
            "advertised_rent": "1550.00", "days_on_market": 10,
            "rentengine_status": "Available", "price_changes": [],
            "since_listed": {"leads": 5, "showings_completed": 1, "applications_received": 0},
            "since_listed_date_display": "Nov 5", "upcoming_tours": [],
        }],
    }
    snap_b = {
        "period_start": "2026-11-24", "period_end": "2026-11-30",
        "unit_contexts": [{
            "unit_id": 121, "address": "34 Huffman Road - Unit A",
            "advertised_rent": "1550.00", "days_on_market": 24,
            "rentengine_status": "Available", "price_changes": [],
            "since_listed": {"leads": 6, "showings_completed": 1, "applications_received": 0},
            "since_listed_date_display": "Nov 5",
            "upcoming_tours": ["Dec 4 at 2:00pm"],
        }],
    }
    events = from_leasing_snapshots([snap_a, snap_b], "2026-11-01", "2026-11-30")
    status = [e for e in events if e.kind == "listing_status"]
    assert len(status) == 1
    assert "24 days on market" in status[0].fact_text
    assert "10 days on market" not in status[0].fact_text


def test_status_since_listing_counts():
    """Pluralization: 6 leads, 1 lead, 1 application, 2 applications."""
    def _make(leads, showings, apps):
        snap = {
            "period_start": "2026-11-24", "period_end": "2026-11-30",
            "unit_contexts": [{
                "unit_id": 121, "address": "34 Huffman Road - Unit A",
                "advertised_rent": "1550.00", "days_on_market": 24,
                "rentengine_status": "Available", "price_changes": [],
                "since_listed": {
                    "leads": leads, "showings_completed": showings,
                    "applications_received": apps,
                },
                "since_listed_date_display": "Nov 5", "upcoming_tours": [],
            }],
        }
        events = from_leasing_snapshots([snap], "2026-11-01", "2026-11-30")
        return [e for e in events if e.kind == "listing_status"][0].fact_text

    text = _make(6, 1, 1)
    assert "6 leads" in text
    assert "1 showing completed" in text
    assert "1 application" in text

    text = _make(1, 0, 2)
    assert "1 lead" in text
    assert "1 leads" not in text
    assert "0 showings completed" in text
    assert "2 applications" in text


def test_status_omits_since_listing_when_empty():
    snap = {
        "period_start": "2026-11-03", "period_end": "2026-11-09",
        "unit_contexts": [{
            "unit_id": 121, "address": "34 Huffman Road - Unit A",
            "advertised_rent": "1550.00", "days_on_market": 3,
            "rentengine_status": "Available", "price_changes": [],
            "since_listed": {}, "since_listed_date_display": None,
            "upcoming_tours": [],
        }],
    }
    events = from_leasing_snapshots([snap], "2026-11-01", "2026-11-30")
    status = [e for e in events if e.kind == "listing_status"][0]
    assert "since listing" not in status.fact_text


def test_status_includes_upcoming_tour():
    snap = {
        "period_start": "2026-11-24", "period_end": "2026-11-30",
        "unit_contexts": [{
            "unit_id": 121, "address": "34 Huffman Road - Unit A",
            "advertised_rent": "1550.00", "days_on_market": 24,
            "rentengine_status": "Available", "price_changes": [],
            "since_listed": {"leads": 6, "showings_completed": 1, "applications_received": 0},
            "since_listed_date_display": "Nov 5",
            "upcoming_tours": ["Dec 4 at 2:00pm"],
        }],
    }
    events = from_leasing_snapshots([snap], "2026-11-01", "2026-11-30")
    status = [e for e in events if e.kind == "listing_status"][0]
    assert "tour Dec 4 at 2:00pm" in status.fact_text


def test_status_no_tour_when_empty():
    snap = {
        "period_start": "2026-11-24", "period_end": "2026-11-30",
        "unit_contexts": [{
            "unit_id": 121, "address": "34 Huffman Road - Unit A",
            "advertised_rent": "1550.00", "days_on_market": 24,
            "rentengine_status": "Available", "price_changes": [],
            "since_listed": {"leads": 6, "showings_completed": 1, "applications_received": 0},
            "since_listed_date_display": "Nov 5", "upcoming_tours": [],
        }],
    }
    events = from_leasing_snapshots([snap], "2026-11-01", "2026-11-30")
    status = [e for e in events if e.kind == "listing_status"][0]
    assert "tour" not in status.fact_text


def test_status_only_one_per_unit():
    snaps = [
        {
            "period_start": "2026-11-10", "period_end": "2026-11-16",
            "unit_contexts": [{
                "unit_id": 121, "address": "34 Huffman Road - Unit A",
                "advertised_rent": "1550.00", "days_on_market": 10,
                "rentengine_status": "Available", "price_changes": [],
                "since_listed": {}, "since_listed_date_display": None,
                "upcoming_tours": [],
            }],
        },
        {
            "period_start": "2026-11-24", "period_end": "2026-11-30",
            "unit_contexts": [{
                "unit_id": 121, "address": "34 Huffman Road - Unit A",
                "advertised_rent": "1550.00", "days_on_market": 24,
                "rentengine_status": "Available", "price_changes": [],
                "since_listed": {"leads": 6, "showings_completed": 1, "applications_received": 0},
                "since_listed_date_display": "Nov 5", "upcoming_tours": [],
            }],
        },
    ]
    events = from_leasing_snapshots(snaps, "2026-11-01", "2026-11-30")
    assert len([e for e in events if e.kind == "listing_status"]) == 1


def test_non_available_unit_no_status():
    snap = {
        "period_start": "2026-11-24", "period_end": "2026-11-30",
        "unit_contexts": [{
            "unit_id": 200, "address": "100 Main St",
            "advertised_rent": "1500.00", "days_on_market": 0,
            "rentengine_status": "Leased", "price_changes": [],
            "since_listed": {}, "since_listed_date_display": None,
            "upcoming_tours": [],
        }],
    }
    events = from_leasing_snapshots([snap], "2026-11-01", "2026-11-30")
    assert len([e for e in events if e.kind == "listing_status"]) == 0


def test_status_since_date_for_old_listing():
    """since_listed_date_display 'Sep 20' in a Nov note resolves via past_only."""
    snap = {
        "period_start": "2026-11-24", "period_end": "2026-11-30",
        "unit_contexts": [{
            "unit_id": 300, "address": "50 Elm St - Unit B",
            "advertised_rent": "1200.00", "days_on_market": 70,
            "rentengine_status": "Available", "price_changes": [],
            "since_listed": {"leads": 10, "showings_completed": 3, "applications_received": 0},
            "since_listed_date_display": "Sep 20", "upcoming_tours": [],
        }],
    }
    events = from_leasing_snapshots([snap], "2026-11-01", "2026-11-30")
    status = [e for e in events if e.kind == "listing_status"][0]
    assert status.since == "2026-09-20"


def test_status_drops_past_tour():
    """A tour dated within the month is NOT shown (only future tours shown)."""
    snap = {
        "period_start": "2026-11-17", "period_end": "2026-11-23",
        "unit_contexts": [{
            "unit_id": 121, "address": "34 Huffman Road - Unit A",
            "advertised_rent": "1550.00", "days_on_market": 10,
            "rentengine_status": "Available", "price_changes": [],
            "since_listed": {}, "since_listed_date_display": None,
            "upcoming_tours": ["Nov 25 at 10:00am"],
        }],
    }
    events = from_leasing_snapshots([snap], "2026-11-01", "2026-11-30")
    status = [e for e in events if e.kind == "listing_status"][0]
    assert "tour" not in status.fact_text


def test_status_drops_unparseable_tour():
    """Unparseable tour string is silently dropped."""
    snap = {
        "period_start": "2026-11-24", "period_end": "2026-11-30",
        "unit_contexts": [{
            "unit_id": 121, "address": "34 Huffman Road - Unit A",
            "advertised_rent": "1550.00", "days_on_market": 24,
            "rentengine_status": "Available", "price_changes": [],
            "since_listed": {}, "since_listed_date_display": None,
            "upcoming_tours": ["sometime soon"],
        }],
    }
    events = from_leasing_snapshots([snap], "2026-11-01", "2026-11-30")
    status = [e for e in events if e.kind == "listing_status"][0]
    assert "tour" not in status.fact_text


def test_days_on_market_singular():
    """DOM == 1 renders '1 day on market', not '1 days'."""
    snap = {
        "period_start": "2026-11-24", "period_end": "2026-11-30",
        "unit_contexts": [{
            "unit_id": 121, "address": "34 Huffman Road - Unit A",
            "advertised_rent": "1550.00", "days_on_market": 1,
            "rentengine_status": "Available", "price_changes": [],
            "since_listed": {}, "since_listed_date_display": None,
            "upcoming_tours": [],
        }],
    }
    events = from_leasing_snapshots([snap], "2026-11-01", "2026-11-30")
    status = [e for e in events if e.kind == "listing_status"][0]
    assert "1 day on market" in status.fact_text
    assert "1 days" not in status.fact_text


def test_format_rent_non_finite():
    """nan and inf must return None, never raise."""
    assert _format_rent("nan") is None
    assert _format_rent("inf") is None
    assert _format_rent("-inf") is None
    assert _format_rent(float("nan")) is None
    assert _format_rent(float("inf")) is None


# =====================================================================
# 13. Leasing snapshots — safety and shape
# =====================================================================

def test_no_listed_or_application_events():
    """from_leasing_snapshots never emits kind='listed' or 'application'."""
    snap = {
        "period_start": "2026-11-17", "period_end": "2026-11-23",
        "unit_contexts": [{
            "unit_id": 145, "address": "90 Moody Avenue - Unit #2",
            "advertised_rent": "1795.00", "days_on_market": 4,
            "rentengine_status": "Available",
            "price_changes": [
                {"old_rent": "1850.00", "new_rent": "1795.00", "date_display": "Nov 18"},
            ],
            "since_listed": {}, "since_listed_date_display": None,
            "upcoming_tours": [],
            "applications": [{"name": "John Doe"}],
        }],
    }
    events = from_leasing_snapshots([snap], "2026-11-01", "2026-11-30")
    kinds = {e.kind for e in events}
    assert "listed" not in kinds
    assert "application" not in kinds


def test_address_split_simple():
    addr, unit = _split_leasing_address("90 Moody Avenue - Unit #2")
    assert addr == "90 Moody Avenue"
    assert unit == "Unit #2"


def test_address_split_multi_dash():
    addr, unit = _split_leasing_address("34 Huffman Road - Unit A - Top Level Unit")
    assert addr == "34 Huffman Road"
    assert unit == "Unit A - Top Level Unit"


def test_address_without_unit():
    addr, unit = _split_leasing_address("100 Main St")
    assert addr == "100 Main St"
    assert unit == ""


def test_excluded_fields_never_leak():
    """Sentinel values in excluded fields must never appear in any event."""
    snap = {
        "period_start": "2026-11-24", "period_end": "2026-11-30",
        "unit_contexts": [{
            "unit_id": 121, "address": "34 Huffman Road - Unit A",
            "advertised_rent": "1550.00", "days_on_market": 24,
            "rentengine_status": "Available",
            "price_changes": [
                {"old_rent": "1475.00", "new_rent": "1550.00", "date_display": "Nov 6"},
            ],
            "since_listed": {"leads": 6, "showings_completed": 1, "applications_received": 0},
            "since_listed_date_display": "Nov 5",
            "upcoming_tours": ["Dec 4 at 2:00pm"],
            # Excluded fields with sentinels
            "market": {"data": "SENTINEL_MARKET"},
            "feedback": ["SENTINEL_FEEDBACK"],
            "team_notes": ["SENTINEL_TEAMNOTE"],
            "segment_benchmark": {"key": "SENTINEL_BENCH"},
            "ai_result": "SENTINEL_AI",
            "edited_notes": "SENTINEL_EDITED",
            "recommended_actions": "SENTINEL_REC_ACTION",
            "touchpoints_calls": "SENTINEL_TOUCHPOINTS",
            "new_leads_delta": "SENTINEL_DELTA",
            "price_review_suggested": "SENTINEL_REVIEW",
        }],
    }
    events = from_leasing_snapshots([snap], "2026-11-01", "2026-11-30")
    sentinels = [
        "SENTINEL_MARKET", "SENTINEL_FEEDBACK", "SENTINEL_TEAMNOTE",
        "SENTINEL_BENCH", "SENTINEL_AI", "SENTINEL_EDITED",
        "SENTINEL_REC_ACTION", "SENTINEL_TOUCHPOINTS", "SENTINEL_DELTA",
        "SENTINEL_REVIEW",
    ]
    for ev in events:
        for s in sentinels:
            assert s not in ev.fact_text, f"{s} leaked into fact_text"
            assert s not in ev.address, f"{s} leaked into address"
            assert s not in ev.unit_number, f"{s} leaked into unit_number"


def test_no_pipe_in_fact_text():
    """fact_text must never contain '|' — renderers use it as a separator."""
    snap = {
        "period_start": "2026-11-24", "period_end": "2026-11-30",
        "unit_contexts": [{
            "unit_id": 121, "address": "34 Huffman Road - Unit A",
            "advertised_rent": "1550.00", "days_on_market": 24,
            "rentengine_status": "Available",
            "price_changes": [
                {"old_rent": "1475.00", "new_rent": "1550.00", "date_display": "Nov 6"},
            ],
            "since_listed": {"leads": 6, "showings_completed": 1, "applications_received": 0},
            "since_listed_date_display": "Nov 5",
            "upcoming_tours": ["Dec 4 at 2:00pm"],
        }],
    }
    events = from_leasing_snapshots([snap], "2026-11-01", "2026-11-30")
    for ev in events:
        assert "|" not in ev.fact_text, f"pipe in fact_text: {ev.fact_text}"


def test_malformed_input_does_not_raise():
    """Missing keys, None values, empty lists — never raises."""
    # Empty list
    assert from_leasing_snapshots([], "2026-11-01", "2026-11-30") == []

    # Missing keys
    assert from_leasing_snapshots([{}], "2026-11-01", "2026-11-30") == []

    # None unit_contexts
    result = from_leasing_snapshots(
        [{"period_start": "2026-11-01", "period_end": "2026-11-07",
          "unit_contexts": None}],
        "2026-11-01", "2026-11-30",
    )
    assert result == []

    # Missing unit_id
    result = from_leasing_snapshots(
        [{"period_start": "2026-11-01", "period_end": "2026-11-07",
          "unit_contexts": [{"address": "X"}]}],
        "2026-11-01", "2026-11-30",
    )
    assert result == []

    # None advertised_rent + None price_changes + None upcoming_tours
    result = from_leasing_snapshots(
        [{"period_start": "2026-11-01", "period_end": "2026-11-07",
          "unit_contexts": [{
              "unit_id": 1, "address": "X",
              "advertised_rent": None, "days_on_market": None,
              "rentengine_status": "Available",
              "price_changes": None, "since_listed": None,
              "since_listed_date_display": None, "upcoming_tours": None,
          }]}],
        "2026-11-01", "2026-11-30",
    )
    assert isinstance(result, list)
    for ev in result:
        assert isinstance(ev, FeedEvent)


def test_render_watching_line_shape():
    """Watching renderer produces correct line shape for a leasing status event."""
    snap = {
        "period_start": "2026-11-24", "period_end": "2026-11-30",
        "unit_contexts": [{
            "unit_id": 145, "address": "90 Moody Avenue - Unit #2",
            "advertised_rent": "1795.00", "days_on_market": 11,
            "rentengine_status": "Available", "price_changes": [],
            "since_listed": {"leads": 1, "showings_completed": 0, "applications_received": 0},
            "since_listed_date_display": "Nov 18", "upcoming_tours": [],
        }],
    }
    events = from_leasing_snapshots([snap], "2026-11-01", "2026-11-30")
    status = [e for e in events if e.kind == "listing_status"]
    assert len(status) == 1

    feed, watching = build_feed(status, "2026-11-01", "2026-11-30")
    assert len(feed) == 0
    assert len(watching) == 1

    block = render_watching_block(watching)
    lines = block.split("\n")
    assert lines[0] == "=== Watching ==="
    assert len(lines) == 2
    line = lines[1]
    assert line.startswith("- [w1] 90 Moody Avenue - Unit #2 | listing_status | ")
    assert line.endswith(" | since 2026-11-18")


# =====================================================================
# Maintenance text index + fact text
# =====================================================================

def _wo_snapshot(**bucket_lists):
    """Build a work_order_snapshot dict from bucket keyword args."""
    return {b: bucket_lists.get(b, []) for b in ("open", "scheduled", "completed", "cancelled")}


def _snap(wo_snapshot, period_start="2026-11-01", period_end="2026-11-07"):
    return {
        "period_start": period_start,
        "period_end": period_end,
        "work_order_snapshot": wo_snapshot,
    }


def test_text_index_basic():
    wo = {
        "work_order_number": "100749",
        "title": "Driveway gravel regrade and drainage",
        "ai_summary": "KW EarthWorx redistributed displaced gravel.",
        "vendor_name": "KW EarthWorx - Koltyn",
        "date_closed": "2026-10-26",
        "description": "SHOULD NOT APPEAR",
    }
    snap = _snap(_wo_snapshot(completed=[{"work_orders": [wo]}]))
    idx = build_maintenance_text_index([snap])
    assert "100749" in idx
    entry = idx["100749"]
    assert entry["title"] == "Driveway gravel regrade and drainage"
    assert entry["ai_summary"] == "KW EarthWorx redistributed displaced gravel."
    assert entry["vendor_name"] == "KW EarthWorx - Koltyn"
    assert entry["date_closed"] == "2026-10-26"
    assert len(entry) == 4  # only the four allowed fields


def test_text_index_latest_wins():
    wo_old = {
        "work_order_number": "100749",
        "title": "Old title",
        "ai_summary": "Old summary.",
        "vendor_name": "Old vendor",
        "date_closed": None,
    }
    wo_new = {
        "work_order_number": "100749",
        "title": "New title",
        "ai_summary": "New summary.",
        "vendor_name": "New vendor",
        "date_closed": "2026-11-15",
    }
    snap1 = _snap(_wo_snapshot(open=[{"work_orders": [wo_old]}]),
                   period_start="2026-11-01", period_end="2026-11-07")
    snap2 = _snap(_wo_snapshot(completed=[{"work_orders": [wo_new]}]),
                   period_start="2026-11-08", period_end="2026-11-14")
    idx = build_maintenance_text_index([snap1, snap2])
    assert idx["100749"]["title"] == "New title"
    assert idx["100749"]["ai_summary"] == "New summary."
    assert idx["100749"]["date_closed"] == "2026-11-15"


def test_text_index_all_buckets():
    wo_open = {"work_order_number": "1", "title": "A"}
    wo_sched = {"work_order_number": "2", "title": "B"}
    wo_comp = {"work_order_number": "3", "title": "C"}
    wo_canc = {"work_order_number": "4", "title": "D"}
    snap = _snap(_wo_snapshot(
        open=[{"work_orders": [wo_open]}],
        scheduled=[{"work_orders": [wo_sched]}],
        completed=[{"work_orders": [wo_comp]}],
        cancelled=[{"work_orders": [wo_canc]}],
    ))
    idx = build_maintenance_text_index([snap])
    assert set(idx.keys()) == {"1", "2", "3", "4"}


def test_text_index_skips_missing_number():
    wo_ok = {"work_order_number": "10", "title": "OK"}
    wo_bad = {"title": "No number"}  # no work_order_number key
    wo_none = {"work_order_number": None, "title": "None number"}
    snap = _snap(_wo_snapshot(open=[{"work_orders": [wo_ok, wo_bad, wo_none]}]))
    idx = build_maintenance_text_index([snap])
    assert list(idx.keys()) == ["10"]


def test_text_index_excludes_raw_fields():
    wo = {
        "work_order_number": "50",
        "title": "Patch ceiling hole",
        "ai_summary": "Fixed.",
        "vendor_name": "V",
        "date_closed": "2026-11-01",
        "description": "SENTINEL_DESC",
        "_raw_description": "SENTINEL_RAW",
        "scope_of_work": "SENTINEL_SCOPE",
        "zi_human_summary": "SENTINEL_ZI",
    }
    snap = _snap(_wo_snapshot(completed=[{"work_orders": [wo]}]))
    idx = build_maintenance_text_index([snap])
    idx_repr = repr(idx)
    assert "SENTINEL_DESC" not in idx_repr
    assert "SENTINEL_RAW" not in idx_repr
    assert "SENTINEL_SCOPE" not in idx_repr
    assert "SENTINEL_ZI" not in idx_repr


def test_text_index_malformed_never_raises():
    # None snapshot
    assert build_maintenance_text_index(None) == {}
    # None in list
    assert build_maintenance_text_index([None]) == {}
    # Non-dict entry in work_orders
    snap = _snap({"completed": [{"work_orders": ["not a dict", 42, None]}]})
    assert build_maintenance_text_index([snap]) == {}
    # Empty list
    assert build_maintenance_text_index([]) == {}
    # Missing buckets entirely
    snap2 = _snap({})
    assert build_maintenance_text_index([snap2]) == {}
    # work_order_snapshot is None
    snap3 = {"period_start": "2026-11-01", "period_end": "2026-11-07",
             "work_order_snapshot": None}
    assert build_maintenance_text_index([snap3]) == {}


def test_fact_text_title_and_summary():
    idx = {
        "100942": {
            "title": "Patch ceiling hole",
            "ai_summary": "Ezequiel patched the ceiling hole on October 26th.",
            "vendor_name": "Ezequiel",
            "date_closed": "2026-10-26",
        },
    }
    result = maintenance_fact_text("100942", "2026-10-26", "Maintenance", idx)
    assert result == "Patch ceiling hole: a technician patched the ceiling hole on October 26th."


def test_fact_text_title_only_on_date_disagreement():
    idx = {
        "100942": {
            "title": "Exterior painting",
            "ai_summary": "Wilson AAX Painting LLC completed the full exterior painting on November 20th.",
            "vendor_name": "Wilson AAX Painting LLC",
            "date_closed": "2026-10-01",
        },
    }
    result = maintenance_fact_text("100942", "2026-11-03", "Maintenance", idx)
    assert result == "Exterior painting"
    assert "Wilson AAX" not in result


def test_fact_text_title_only_when_no_summary():
    idx = {
        "100239": {
            "title": "Install closet shelving",
            "ai_summary": "",
            "vendor_name": "",
            "date_closed": None,
        },
    }
    result = maintenance_fact_text("100239", "2026-11-05", "Maintenance", idx)
    assert result == "Install closet shelving"


def test_fact_text_dates_agree_uses_summary():
    idx = {
        "100906": {
            "title": "Propane tank fill-up",
            "ai_summary": "2020 Rentals completed the propane tank fill-up on October 29th.",
            "vendor_name": "2020 Rentals",
            "date_closed": "2026-10-29",
        },
    }
    result = maintenance_fact_text("100906", "2026-10-29", "Maintenance", idx)
    assert "Propane tank fill-up" in result
    assert "a technician completed" in result


def test_fact_text_missing_event_date_uses_summary():
    idx = {
        "100906": {
            "title": "Propane tank fill-up",
            "ai_summary": "2020 Rentals completed the propane tank fill-up.",
            "vendor_name": "2020 Rentals",
            "date_closed": "2026-10-29",
        },
    }
    result = maintenance_fact_text("100906", None, "Maintenance", idx)
    assert "Propane tank fill-up" in result
    assert "a technician completed" in result


def test_fact_text_fallback_with_category():
    result = maintenance_fact_text("99999", "2026-11-01", "Plumbing", {})
    assert result == "plumbing work"


def test_fact_text_fallback_multiword_category():
    result = maintenance_fact_text("99999", "2026-11-01", "Appliance Repair", {})
    assert result == "Appliance Repair work"


def test_fact_text_fallback_no_category():
    assert maintenance_fact_text("99999", "2026-11-01", None, {}) == "maintenance work"
    assert maintenance_fact_text("99999", "2026-11-01", "", {}) == "maintenance work"


def test_fact_text_strips_pipe():
    idx = {
        "200": {
            "title": "Fix faucet | kitchen",
            "ai_summary": "Done | billed.",
            "vendor_name": "V",
            "date_closed": "2026-11-01",
        },
    }
    result = maintenance_fact_text("200", "2026-11-01", "", idx)
    assert "|" not in result


def test_fact_text_collapses_whitespace():
    idx = {
        "300": {
            "title": "Fix roof",
            "ai_summary": "Vendor patched\n  the\n\nroof  leak.",
            "vendor_name": "V",
            "date_closed": "2026-11-01",
        },
    }
    result = maintenance_fact_text("300", "2026-11-01", "", idx)
    assert "\n" not in result
    assert "  " not in result
    assert "Fix roof: Vendor patched the roof leak." == result


def test_fact_text_never_raises():
    # int as work_order_number
    assert isinstance(maintenance_fact_text(12345, None, None, {}), str)
    # None as text_index — category "X" is non-empty so falls back to category
    assert maintenance_fact_text("1", "2026-11-01", "X", None) == "X work"
    assert maintenance_fact_text("1", "2026-11-01", None, None) == "maintenance work"
    # list as text_index
    assert maintenance_fact_text("1", "2026-11-01", None, [1, 2]) == "maintenance work"
    # all None
    assert maintenance_fact_text(None, None, None, None) == "maintenance work"
    # int as text_index
    assert maintenance_fact_text("1", "2026-11-01", "Plumbing", 42) == "plumbing work"


def test_mason_fact_with_text_index():
    """from_mason_fact with text_index produces title and summary in fact_text."""
    fact = _mason_completed_fact(
        work_order_number="100749",
        completed_date="2026-11-15",
        sc_work_done_date="2026-11-15",
        cost=2257.50,
    )
    text_index = {
        "100749": {
            "title": "Driveway gravel regrade and drainage",
            "ai_summary": "KW EarthWorx redistributed displaced gravel.",
            "vendor_name": "KW EarthWorx",
            "date_closed": "2026-11-15",
        },
    }
    ev = from_mason_fact(fact, "completed", text_index=text_index)
    assert "Driveway gravel regrade and drainage" in ev.fact_text
    assert "a technician redistributed displaced gravel" in ev.fact_text
    assert "cost: $2,257.50" in ev.fact_text


def test_mason_fact_fallback_to_category():
    """from_mason_fact with empty text_index and empty description falls back to category."""
    fact = _mason_open_fact(
        work_order_number="99999",
        category="plumbing",
        description="",
    )
    ev = from_mason_fact(fact, "open", text_index={})
    assert "plumbing work" in ev.fact_text


def test_mason_fact_description_preferred_over_category():
    """from_mason_fact prefers sanitized description over category when no title."""
    fact = _mason_open_fact(
        work_order_number="99999",
        category="plumbing",
        # description="Broken window" from _mason_open_fact base
    )
    ev = from_mason_fact(fact, "open", text_index={})
    assert "Broken window" in ev.fact_text


def test_mason_fact_never_contains_raw_description_when_title_exists():
    """When text_index has a title, the raw description never leaks."""
    sentinel = "SENTINEL_RAW_DESCRIPTION_DO_NOT_LEAK"
    fact = _mason_completed_fact(
        description=sentinel,
        work_order_number="100",
        completed_date="2026-11-15",
        sc_work_done_date="2026-11-15",
    )
    text_index = {
        "100": {
            "title": "Fix roof leak",
            "ai_summary": "Vendor patched the leak.",
            "vendor_name": "Vendor",
            "date_closed": "2026-11-15",
        },
    }
    ev = from_mason_fact(fact, "completed", text_index=text_index)
    assert sentinel not in ev.fact_text


def test_shorten_never_cuts_mid_word():
    """_shorten cuts at the last space before the limit, never mid-word."""
    text = "The quick brown fox jumps over the lazy dog"
    # Limit falls mid-word ("ov|er") → backs up to end of "jumps"
    assert _shorten(text, 27) == "The quick brown fox jumps"
    # Limit falls on a word boundary → clean cut
    assert _shorten(text, 25) == "The quick brown fox jumps"
    # Short text unchanged
    assert _shorten("hello", 60) == "hello"
    # No spaces: hard cut at limit
    assert _shorten("abcdefghij", 5) == "abcde"
    # Never exceeds limit
    for limit in range(1, len(text)):
        assert len(_shorten(text, limit)) <= limit


def test_humanize_category():
    """_humanize_category turns vendorType into human-readable text."""
    assert _humanize_category("plumbing") == "plumbing"
    assert _humanize_category("general_maintenance") == "general maintenance"
    assert _humanize_category("carpet_cleaning") == "carpet cleaning"
    assert _humanize_category("chimney_fireplace") == "chimney fireplace"
    assert _humanize_category("none") == ""
    assert _humanize_category("other_specify") == ""
    assert _humanize_category("other") == ""
    assert _humanize_category("unknown") == ""
    assert _humanize_category("") == ""
    assert _humanize_category(None) == ""
    assert _humanize_category(42) == ""


def test_mason_fact_category_general_maintenance():
    """from_mason_fact with empty index and vendorType general_maintenance."""
    fact = _mason_open_fact(
        work_order_number="99999",
        category="general_maintenance",
        description="",
    )
    ev = from_mason_fact(fact, "open", text_index={})
    assert "general maintenance work" in ev.fact_text


def test_require_matching_date_missing_date_closed():
    """require_matching_date with no date_closed returns title alone."""
    idx = {
        "200": {
            "title": "Propane fireplace inspection",
            "ai_summary": "Environmental Chimney is scheduled to inspect on December 8th.",
            "vendor_name": "Environmental Chimney",
            "date_closed": None,
        },
    }
    result = maintenance_fact_text("200", "2026-11-25", "Maintenance", idx,
                                   require_matching_date=True)
    assert result == "Propane fireplace inspection"
    assert "scheduled to inspect" not in result


def test_require_matching_date_with_matching_dates():
    """require_matching_date with matching dates includes the summary."""
    idx = {
        "300": {
            "title": "Driveway gravel regrade",
            "ai_summary": "KW EarthWorx redistributed displaced gravel.",
            "vendor_name": "KW EarthWorx",
            "date_closed": "2026-11-15",
        },
    }
    result = maintenance_fact_text("300", "2026-11-15", "Maintenance", idx,
                                   require_matching_date=True)
    assert "Driveway gravel regrade" in result
    assert "a technician redistributed" in result


def test_title_only_never_includes_summary():
    """title_only=True never appends ai_summary."""
    idx = {
        "400": {
            "title": "Exterior painting",
            "ai_summary": "Wilson AAX Painting LLC completed the full exterior painting.",
            "vendor_name": "Wilson AAX Painting LLC",
            "date_closed": "2026-11-20",
        },
    }
    result = maintenance_fact_text("400", "2026-11-20", "Maintenance", idx,
                                   title_only=True)
    assert result == "Exterior painting"
    assert "Wilson AAX" not in result


def test_title_only_fallback_to_category():
    """title_only=True with no index entry still returns category fallback."""
    result = maintenance_fact_text("99999", "2026-11-01", "Plumbing", {},
                                   title_only=True)
    assert result == "plumbing work"


# =====================================================================
# 14. Stage 7 — accuracy rules and input cleanups
# =====================================================================

def test_deferred_long_cancel_reason_capped_at_100():
    """Deferred fact with 300-char cancel reason: fact_text capped, full absent."""
    long_reason = (
        "Owner decided to postpone the project because the market conditions "
        "are not favorable and the contractor availability is limited during "
        "the winter months so we will revisit this in spring when weather "
        "permits and costs may be lower and scheduling is easier for all "
        "parties involved overall"
    )
    assert len(long_reason) > 200  # sanity
    fact = _mason_deferred_fact(cancel_reason=long_reason, cancelled_date="2026-11-10")
    ev = from_mason_fact(fact, "deferred")
    # fact_text contains at most 100 chars of the reason
    # Reason portion is after the " — "
    assert " — " in ev.fact_text
    _, reason_in_text = ev.fact_text.split(" — ", 1)
    assert len(reason_in_text) <= 100
    # Cap is a prefix of the original, cut exactly at a space
    assert long_reason.startswith(reason_in_text)
    assert len(reason_in_text) == len(long_reason) or long_reason[len(reason_in_text)] == " "
    # Full reason string is absent
    assert long_reason not in ev.fact_text


def test_deferred_watching_line_reason_capped():
    """Deferred Watching line reason is also capped at 100 (watching-only path)."""
    long_reason = (
        "Owner decided to postpone the project because the market conditions "
        "are not favorable and the contractor availability is limited during "
        "the winter months so we will revisit this in spring when weather "
        "permits and costs may be lower and scheduling is easier for all "
        "parties involved overall"
    )
    fact = _mason_deferred_fact(cancel_reason=long_reason, cancelled_date="2026-10-05")
    ev = from_mason_fact(fact, "deferred")
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 0  # outside period — watching only
    assert len(watching) == 1
    pointer = watching[0].fact_text
    # Extract reason from "(deferred: ...)" suffix
    assert "(deferred: " in pointer
    reason_start = pointer.index("(deferred: ") + len("(deferred: ")
    reason_end = pointer.rindex(")")
    reason_portion = pointer[reason_start:reason_end]
    assert len(reason_portion) <= 100
    # Full reason absent
    assert long_reason not in pointer


def test_deferred_cancelled_summary_suppressed():
    """Deferred fact with text_index ai_summary 'This work order was cancelled.' — suppressed."""
    text_index = {
        "500": {
            "title": "Replace bathroom exhaust fan",
            "ai_summary": "This work order was cancelled.",
            "vendor_name": "V",
            "date_closed": "2026-11-10",
        },
    }
    fact = _mason_deferred_fact(
        work_order_number="500",
        cancel_reason="Owner declined",
        cancelled_date="2026-11-10",
    )
    ev = from_mason_fact(fact, "deferred", text_index=text_index)
    assert "This work order was cancelled." not in ev.fact_text
    assert "Replace bathroom exhaust fan" in ev.fact_text


def test_completed_no_work_performed_in_fact_text():
    """Completed fact with work_performed_note: 'work performed' absent from fact_text."""
    fact = _mason_completed_fact(
        work_performed_note="Replaced the cartridge and tested flow",
        completed_date="2026-11-15",
        sc_work_done_date="2026-11-15",
    )
    ev = from_mason_fact(fact, "completed")
    assert "work performed" not in ev.fact_text
    assert "Replaced the cartridge" not in ev.fact_text


def test_recommendation_event_still_reads_work_performed_note():
    """Completed fact with recommendation in work_performed_note: recommendation_event still works."""
    fact = _mason_completed_fact(
        work_performed_note="I recommend replacing the water heater — it is 15 years old",
        completed_date="2026-11-15",
        sc_work_done_date="2026-11-15",
    )
    rec = recommendation_event(fact)
    assert rec is not None
    assert rec.kind == "tech_recommendation"
    assert "recommend replacing the water heater" in rec.fact_text


def test_deferred_inside_period_feed_only_no_watching():
    """Ruling 12.22: deferred inside period → Feed only, no watching pointer."""
    fact = _mason_deferred_fact(
        cancel_reason="Owner declined the repair after reviewing the estimate",
        cancelled_date="2026-11-10",
    )
    ev = from_mason_fact(fact, "deferred")
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    # Feed line carries the full (capped) reason
    assert "Owner declined" in feed[0].fact_text
    assert len(watching) == 0


def test_deferred_outside_period_watching_pointer_keeps_reason():
    """Deferred outside period: no Feed line, Watching pointer carries capped reason."""
    fact = _mason_deferred_fact(
        cancel_reason="Owner declined the repair after reviewing the estimate",
        cancelled_date="2026-10-05",
    )
    ev = from_mason_fact(fact, "deferred")
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 0
    assert len(watching) == 1
    assert "(deferred: Owner declined" in watching[0].fact_text
    assert watching[0].since == "2026-10-05"


# =====================================================================
# 15. Vendor redaction
# =====================================================================

def test_redact_vendor_name_with_suffix_same_in_summary():
    """(a) vendor_name with suffix, same string in summary."""
    text = "Environmental Chimney Service, Inc. inspected the fireplace."
    result = _redact_vendor(text, "Environmental Chimney Service, Inc.")
    assert result == "a technician inspected the fireplace."


def test_redact_vendor_name_without_suffix_summary_has_inc():
    """(b) vendor_name WITHOUT suffix, summary HAS ', Inc.' — no leftover."""
    text = "Environmental Chimney Service, Inc. inspected the fireplace."
    result = _redact_vendor(text, "Environmental Chimney Service")
    assert "Inc" not in result
    assert ", a technician" not in result  # no leading comma
    assert result == "a technician inspected the fireplace."


def test_redact_vendor_name_with_suffix_summary_without():
    """(c) vendor_name WITH suffix, summary without it."""
    text = "Environmental Chimney Service inspected the fireplace."
    result = _redact_vendor(text, "Environmental Chimney Service, Inc.")
    assert result == "a technician inspected the fireplace."


def test_redact_vendor_short_name_unchanged():
    """(d) 3-character vendor_name: text unchanged."""
    text = "Bob fixed the kitchen sink faucet."
    result = _redact_vendor(text, "Bob")
    assert result == text


def test_redact_vendor_applies_to_title_including_title_only():
    """(e) Redaction removes vendor from title, including when title_only=True."""
    idx = {
        "600": {
            "title": "KW EarthWorx driveway grading",
            "ai_summary": "KW EarthWorx redistributed displaced gravel.",
            "vendor_name": "KW EarthWorx",
            "date_closed": "2026-11-15",
        },
    }
    result = maintenance_fact_text("600", "2026-11-15", "Maintenance", idx,
                                   title_only=True)
    assert "KW EarthWorx" not in result
    assert result == "Driveway grading"


def test_redact_vendor_title_only_vendor_name_falls_back_to_category():
    """Title that is nothing but the vendor name falls through to category."""
    idx = {
        "700": {
            "title": "KW EarthWorx",
            "ai_summary": "KW EarthWorx completed grading.",
            "vendor_name": "KW EarthWorx",
            "date_closed": "2026-11-15",
        },
    }
    result = maintenance_fact_text("700", "2026-11-15", "Maintenance", idx)
    assert "KW EarthWorx" not in result
    assert result == "maintenance work"


# =====================================================================
# 16. Stage 9 commit 2 — unit_id and scheduled_date threading
# =====================================================================

# --- Mason: unit_id on completed, open, deferred ---

def test_mason_completed_carries_unit_id():
    fact = _mason_completed_fact(unit_id=42)
    ev = from_mason_fact(fact, "completed")
    assert ev.unit_id == 42


def test_mason_open_carries_unit_id():
    fact = _mason_open_fact(unit_id=99)
    ev = from_mason_fact(fact, "open")
    assert ev.unit_id == 99


def test_mason_deferred_carries_unit_id():
    fact = _mason_deferred_fact(unit_id=7)
    ev = from_mason_fact(fact, "deferred")
    assert ev.unit_id == 7


# --- Mason: scheduled_date on open ---

def test_mason_open_carries_scheduled_date():
    fact = _mason_open_fact(scheduled_date="2026-12-05")
    ev = from_mason_fact(fact, "open")
    assert ev.scheduled_date == "2026-12-05"


def test_mason_open_scheduled_date_none_when_absent():
    fact = _mason_open_fact(scheduled_date=None)
    ev = from_mason_fact(fact, "open")
    assert ev.scheduled_date is None


# --- Mason: unit_id defaults to None ---

def test_mason_completed_unit_id_none_when_absent():
    fact = _mason_completed_fact()  # no unit_id key
    ev = from_mason_fact(fact, "completed")
    assert ev.unit_id is None


# --- recommendation_event: unit_id ---

def test_recommendation_event_carries_unit_id():
    fact = _mason_completed_fact(
        work_performed_note="We recommend replacing the water heater",
        unit_id=55,
    )
    rec = recommendation_event(fact)
    assert rec is not None
    assert rec.unit_id == 55


# --- from_process_fact: unit_id on open and closed ---

def test_process_fact_open_carries_unit_id():
    fact = _process_fact(unit_id=101)
    ev = from_process_fact(fact)
    assert ev.unit_id == 101


def test_process_fact_closed_carries_unit_id():
    fact = _process_fact(closed_at="2026-11-20T14:00:00-05:00", unit_id=102)
    ev = from_process_fact(fact)
    assert ev.unit_id == 102


def test_process_fact_unit_id_none_when_absent():
    fact = _process_fact()  # no unit_id key
    ev = from_process_fact(fact)
    assert ev.unit_id is None


# --- from_lease_fact: unit_id on dated and standing ---

def test_lease_fact_dated_carries_unit_id():
    fact = {
        "type": "notice_given", "date": "2026-11-15",
        "address": "123 Main St", "unit_number": "", "unit_id": 200,
    }
    ev = from_lease_fact(fact, "dated")
    assert ev.unit_id == 200


def test_lease_fact_standing_carries_unit_id():
    fact = {
        "type": "notice_pending_move_out",
        "notice_date": "2026-10-01", "expected_move_out_date": "2026-12-31",
        "rent_amount": None, "address": "789 Pine Rd", "unit_number": "",
        "unit_id": 201,
    }
    ev = from_lease_fact(fact, "standing")
    assert ev.unit_id == 201


# --- from_leasing_snapshots: unit_id on price_change and status ---

def test_leasing_price_change_carries_unit_id():
    snaps = [{
        "period_start": "2026-11-17", "period_end": "2026-11-23",
        "unit_contexts": [{
            "unit_id": 145,
            "address": "90 Moody Avenue - Unit #2",
            "advertised_rent": "1795.00", "days_on_market": 4,
            "rentengine_status": "Available",
            "price_changes": [
                {"old_rent": "1850.00", "new_rent": "1795.00", "date_display": "Nov 18"},
            ],
            "since_listed": {}, "since_listed_date_display": None,
            "upcoming_tours": [],
        }],
    }]
    events = from_leasing_snapshots(snaps, "2026-11-01", "2026-11-30")
    price = [e for e in events if e.kind == "listing_price_change"]
    assert len(price) == 1
    assert price[0].unit_id == 145


def test_leasing_status_carries_unit_id():
    snaps = [{
        "period_start": "2026-11-24", "period_end": "2026-11-30",
        "unit_contexts": [{
            "unit_id": 300,
            "address": "50 Elm St - Unit B",
            "advertised_rent": "1200.00", "days_on_market": 70,
            "rentengine_status": "Available", "price_changes": [],
            "since_listed": {"leads": 10, "showings_completed": 3, "applications_received": 0},
            "since_listed_date_display": "Sep 20", "upcoming_tours": [],
        }],
    }]
    events = from_leasing_snapshots(snaps, "2026-11-01", "2026-11-30")
    status = [e for e in events if e.kind == "listing_status"]
    assert len(status) == 1
    assert status[0].unit_id == 300


# --- Positional construction backward compat ---

def test_positional_construction_still_works():
    """Existing 8-arg positional construction must still work (unit_id/scheduled_date default)."""
    ev = FeedEvent("2026-11-01", "A St", "", "completed", "stuff", "done", "mason", "k")
    assert ev.unit_id is None
    assert ev.scheduled_date is None


def test_positional_construction_with_since():
    """9-arg positional construction (through since) still works."""
    ev = FeedEvent("2026-11-01", "A St", "", "open", "stuff", "open", "mason", "k", "2026-10-01")
    assert ev.since == "2026-10-01"
    assert ev.unit_id is None
    assert ev.scheduled_date is None


# =====================================================================
# 17. Stage 9 commit 3 — compute_quiet_rollup
# =====================================================================

from comms.feed import compute_quiet_rollup


def _units_list(*specs):
    """Build a units_list from (unit_id, address, unit_number) tuples."""
    return [
        {"unit_id": uid, "address": addr, "unit_number": un}
        for uid, addr, un in specs
    ]


def test_quiet_rollup_case1_resolved_by_unit_id():
    """Case 1: event with unit_id removes that PK from quiet pool."""
    units = _units_list((1, "100 Main", ""), (2, "200 Oak", ""))
    feed = [FeedEvent("2026-11-01", "100 Main", "", "done", "x", "done", "mason", "k1", unit_id=1)]
    result = compute_quiet_rollup(feed, [], units)
    assert result["remaining"] == 1
    assert result["suppress"] is False
    assert result["unresolved_events"] == []


def test_quiet_rollup_case1_resolved_by_string_match():
    """Case 1: event without unit_id but exact string match resolves."""
    units = _units_list((1, "100 Main", "A"), (2, "100 Main", "B"))
    feed = [FeedEvent("2026-11-01", "100 Main", "A", "done", "x", "done", "mason", "k1")]
    result = compute_quiet_rollup(feed, [], units)
    assert result["remaining"] == 1  # only unit B remains
    assert result["suppress"] is False


def test_quiet_rollup_case1_single_unit_fallback():
    """Case 1: single-unit address resolves even without unit_number."""
    units = _units_list((1, "100 Main", ""))
    feed = [FeedEvent("2026-11-01", "100 Main", "", "done", "x", "done", "mason", "k1")]
    result = compute_quiet_rollup(feed, [], units)
    assert result["remaining"] == 0
    assert result["suppress"] is False


def test_quiet_rollup_case2_known_address_multi_unit():
    """Case 2: unresolved event at known multi-unit address removes all units there."""
    units = _units_list((1, "100 Main", "A"), (2, "100 Main", "B"), (3, "200 Oak", ""))
    # Event has the right address but wrong unit_number — no exact match, multi-unit
    feed = [FeedEvent("2026-11-01", "100 Main", "C", "done", "x", "done", "mason", "k1")]
    result = compute_quiet_rollup(feed, [], units)
    assert result["remaining"] == 1  # only 200 Oak remains
    assert result["suppress"] is False


def test_quiet_rollup_case3_unmappable_suppresses():
    """Case 3: unmappable address suppresses quiet sentence entirely."""
    units = _units_list((1, "100 Main", ""), (2, "200 Oak", ""))
    feed = [FeedEvent("2026-11-01", "999 Unknown", "", "done", "x", "done", "mason", "k1")]
    result = compute_quiet_rollup(feed, [], units)
    assert result["remaining"] == 0
    assert result["suppress"] is True
    assert len(result["unresolved_events"]) == 1
    assert result["unresolved_events"][0]["address"] == "999 Unknown"


def test_quiet_rollup_case3_flag_contents():
    """Case 3 flag includes address, unit_number, source, kind."""
    units = _units_list((1, "100 Main", ""))
    feed = [FeedEvent("2026-11-01", "NOWHERE", "X", "done", "stuff", "done", "leadsimple", "k1")]
    result = compute_quiet_rollup(feed, [], units)
    flag = result["unresolved_events"][0]
    assert flag == {"address": "NOWHERE", "unit_number": "X", "source": "leadsimple", "kind": "done"}


def test_quiet_rollup_watching_events_counted():
    """Watching events also remove units from quiet pool."""
    units = _units_list((1, "100 Main", ""), (2, "200 Oak", ""))
    watching = [FeedEvent(None, "200 Oak", "", "open", "x", "open", "mason", "k1", unit_id=2)]
    result = compute_quiet_rollup([], watching, units)
    assert result["remaining"] == 1  # 100 Main remains


def test_quiet_rollup_all_active():
    """All units active -> remaining = 0, no suppression."""
    units = _units_list((1, "100 Main", ""), (2, "200 Oak", ""))
    feed = [
        FeedEvent("2026-11-01", "100 Main", "", "done", "x", "done", "mason", "k1", unit_id=1),
        FeedEvent("2026-11-02", "200 Oak", "", "done", "y", "done", "mason", "k2", unit_id=2),
    ]
    result = compute_quiet_rollup(feed, [], units)
    assert result["remaining"] == 0
    assert result["suppress"] is False


def test_quiet_rollup_empty_events():
    """No events -> all units quiet."""
    units = _units_list((1, "100 Main", ""), (2, "200 Oak", ""))
    result = compute_quiet_rollup([], [], units)
    assert result["remaining"] == 2
    assert result["suppress"] is False


def test_quiet_rollup_mixed_cases():
    """Mix of resolved (case 1) and unmappable (case 3) -> suppress wins."""
    units = _units_list((1, "100 Main", "A"), (2, "100 Main", "B"), (3, "200 Oak", ""))
    feed = [
        FeedEvent("2026-11-01", "100 Main", "A", "done", "x", "done", "mason", "k1", unit_id=1),
        FeedEvent("2026-11-02", "NOWHERE", "", "done", "y", "done", "mason", "k2"),
    ]
    result = compute_quiet_rollup(feed, [], units)
    # Case 3 occurred -> suppress = True, remaining = 0
    assert result["suppress"] is True
    assert result["remaining"] == 0


def test_render_watching_omits_since_when_scheduled_date_set():
    """since tag suppressed when scheduled_date is populated."""
    ev = FeedEvent(
        date=None,
        address="100 Main St",
        unit_number="A",
        kind="open",
        fact_text="Broken window | status: scheduled_vendor",
        state="open",
        source="mason",
        key="mason:100",
        since="2026-10-12",
        scheduled_date="2026-12-08",
    )
    block = render_watching_block([ev])
    assert "| since " not in block
    assert "100 Main St" in block


def test_render_watching_keeps_since_when_no_scheduled_date():
    """since tag retained when scheduled_date is None."""
    ev = FeedEvent(
        date=None,
        address="100 Main St",
        unit_number="A",
        kind="open",
        fact_text="Broken window | status: open",
        state="open",
        source="mason",
        key="mason:100",
        since="2026-10-12",
        scheduled_date=None,
    )
    block = render_watching_block([ev])
    assert "since 2026-10-12" in block


# ── is_portfolio_quiet ────────────────────────────────────────────────


def _quiet_defaults():
    """Return kwargs for a fully-quiet portfolio."""
    return {
        "feed_events": [],
        "watching_events": [],
        "quiet_rollup": {"remaining": 3, "suppress": False, "unresolved_events": []},
        "pipeline_data": {"processes_by_category": {}},
        "mason_maintenance": {"completed": [], "open": [], "deferred": []},
        "mason_available": True,
        "orphaned_blocking_count": 0,
    }


def test_quiet_all_conditions_met():
    assert is_portfolio_quiet(**_quiet_defaults()) is True


def test_quiet_feed_events_breaks():
    kw = _quiet_defaults()
    kw["feed_events"] = [FeedEvent(
        date="2026-11-10", address="1 A St", unit_number="",
        kind="general", fact_text="Fix leak", state="done",
        source="mason", key="m:1",
    )]
    assert is_portfolio_quiet(**kw) is False


def test_quiet_watching_events_breaks():
    kw = _quiet_defaults()
    kw["watching_events"] = [FeedEvent(
        date=None, address="1 A St", unit_number="",
        kind="open", fact_text="Broken door", state="open",
        source="mason", key="m:2", since="2026-10-01",
    )]
    assert is_portfolio_quiet(**kw) is False


def test_quiet_unresolved_events_breaks():
    kw = _quiet_defaults()
    kw["quiet_rollup"] = {
        "remaining": 0, "suppress": True,
        "unresolved_events": [{"address": "X", "unit_number": "", "source": "mason", "kind": ""}],
    }
    assert is_portfolio_quiet(**kw) is False


def test_quiet_eviction_breaks():
    kw = _quiet_defaults()
    kw["pipeline_data"] = {
        "processes_by_category": {
            "late_rent": [{"stage_name": "Eviction", "process_id": "p1"}],
        },
    }
    assert is_portfolio_quiet(**kw) is False


def test_quiet_open_wo_breaks():
    kw = _quiet_defaults()
    kw["mason_maintenance"] = {"completed": [], "open": [{"description": "leak"}], "deferred": []}
    assert is_portfolio_quiet(**kw) is False


def test_quiet_orphaned_blocking_breaks():
    kw = _quiet_defaults()
    kw["orphaned_blocking_count"] = 1
    assert is_portfolio_quiet(**kw) is False


def test_quiet_mason_unavailable_breaks():
    kw = _quiet_defaults()
    kw["mason_available"] = False
    assert is_portfolio_quiet(**kw) is False


# =====================================================================
# 18. Ruling 12.22 — Feed-only exclusion + exclusion gate
# =====================================================================

def test_ruling_1222_open_in_period_feed_only():
    """Ruling 12.22: open WO reported in period → Feed only, not Watching."""
    ev = FeedEvent(
        "2026-11-05", "456 Oak Ave", "B", "open", "stuff | status: open",
        "open", "mason", "mason:7",
    )
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert len(watching) == 0


def test_ruling_1222_deferred_in_period_feed_only():
    """Ruling 12.22: deferred inside period → Feed only, not Watching."""
    ev = FeedEvent(
        "2026-11-10", "100 Elm St", "", "deferred",
        "Replace outlet — Owner declined", "deferred", "mason", "mason:50",
    )
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert len(watching) == 0


def test_ruling_1222_open_before_period_watching_only():
    """Open WO reported before period → Watching only (unchanged)."""
    ev = FeedEvent(
        "2026-10-15", "456 Oak Ave", "B", "open", "stuff", "open",
        "mason", "mason:7",
    )
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 0
    assert len(watching) == 1


def test_ruling_1222_done_and_open_same_key_feed_wins():
    """Same key as done (in period) + open (before period): Feed only."""
    done = FeedEvent(
        "2026-11-15", "A St", "", "completed", "fixed", "done",
        "mason", "mason:42",
    )
    opn = FeedEvent(
        "2026-10-01", "A St", "", "open", "reported", "open",
        "mason", "mason:42",
    )
    feed, watching = build_feed([done, opn], PERIOD_START, PERIOD_END)
    assert len(feed) == 1
    assert len(watching) == 0  # exclusion gate removes it


def test_ruling_1222_standing_still_watching_only():
    """Standing items still go to Watching only (unchanged)."""
    ev = FeedEvent(
        None, "789 Pine Rd", "", "notice", "notice pending", "standing",
        "lease", "lease:x",
    )
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(feed) == 0
    assert len(watching) == 1


def test_deferred_outside_period_watching_rendered_with_reason():
    """render_watching_block includes the deferred reason for outside-period items."""
    fact = _mason_deferred_fact(cancelled_date="2026-10-05")
    ev = from_mason_fact(fact, "deferred")
    feed, watching = build_feed([ev], PERIOD_START, PERIOD_END)
    assert len(watching) == 1
    block = render_watching_block(watching)
    assert "deferred: Owner declined" in block


# =====================================================================
# 19. enrich_structured_note
# =====================================================================

def test_enrich_structured_note_timeline():
    ai_result = {
        "intro": "A quiet month.",
        "timeline": [{"ref": "e1", "line": "Faucet was repaired."}],
        "still_open": [],
    }
    feed_events = [FeedEvent(
        "2026-11-15", "123 Main St", "A", "completed", "fix faucet",
        "done", "mason", "mason:42", unit_id=10,
    )]
    result = enrich_structured_note(ai_result, feed_events, [])
    assert result["intro"] == "A quiet month."
    entry = result["timeline"][0]
    assert entry["ref"] == "e1"
    assert entry["line"] == "Faucet was repaired."
    assert entry["date"] == "2026-11-15"
    assert entry["location"] == "123 Main St - A"
    assert entry["kind"] == "completed"
    assert entry["key"] == "mason:42"
    assert entry["source"] == "mason"
    assert result["still_open"] == []


def test_enrich_structured_note_still_open_since():
    ai_result = {
        "intro": "",
        "timeline": [],
        "still_open": [{"ref": "w1", "line": "Eviction in progress."}],
    }
    watching_events = [FeedEvent(
        None, "456 Oak Ave", "", "late_rent", "eviction",
        "open", "leadsimple", "process:9001",
        since="2026-09-15",
    )]
    result = enrich_structured_note(ai_result, [], watching_events)
    entry = result["still_open"][0]
    assert entry["ref"] == "w1"
    assert entry["line"] == "Eviction in progress."
    assert entry["since"] == "2026-09-15"
    assert entry["scheduled_date"] is None
    assert entry["kind"] == "late_rent"
    assert entry["key"] == "process:9001"
    assert entry["source"] == "leadsimple"


def test_enrich_structured_note_scheduled_nulls_since():
    ai_result = {
        "intro": "",
        "timeline": [],
        "still_open": [{"ref": "w1", "line": "Scheduled repair."}],
    }
    watching_events = [FeedEvent(
        "2026-10-01", "100 Elm St", "", "open", "repair",
        "open", "mason", "mason:88",
        since="2026-10-01", scheduled_date="2026-12-05",
    )]
    result = enrich_structured_note(ai_result, [], watching_events)
    entry = result["still_open"][0]
    assert entry["since"] is None
    assert entry["scheduled_date"] == "2026-12-05"


def test_enrich_structured_note_empty():
    """Quiet portfolio: empty timeline and still_open pass through."""
    ai_result = {"intro": "All quiet.", "timeline": [], "still_open": []}
    result = enrich_structured_note(ai_result, [], [])
    assert result == {"intro": "All quiet.", "timeline": [], "still_open": []}


# ── Past scheduled date annotation ──────────────────────────────────


def test_render_feed_past_scheduled_date_annotated():
    """Feed block appends '(date has passed)' when scheduled_date < as_of_date."""
    ev = FeedEvent(
        date="2026-12-01",
        address="200 Elm St",
        unit_number="B",
        kind="open",
        fact_text="Plumbing repair | status: scheduled | scheduled 2026-12-05",
        state="open",
        source="mason",
        key="mason:200",
        scheduled_date="2026-12-05",
    )
    block = render_feed_block([ev], as_of_date="2026-12-10")
    assert "(date has passed)" in block


def test_render_feed_future_scheduled_date_no_annotation():
    """Feed block does NOT annotate when scheduled_date >= as_of_date."""
    ev = FeedEvent(
        date="2026-12-01",
        address="200 Elm St",
        unit_number="B",
        kind="open",
        fact_text="Plumbing repair | status: scheduled | scheduled 2026-12-15",
        state="open",
        source="mason",
        key="mason:200",
        scheduled_date="2026-12-15",
    )
    block = render_feed_block([ev], as_of_date="2026-12-10")
    assert "(date has passed)" not in block


def test_render_feed_no_scheduled_date_no_annotation():
    """Feed block: no annotation when scheduled_date is None."""
    ev = FeedEvent(
        date="2026-12-01",
        address="200 Elm St",
        unit_number="B",
        kind="done",
        fact_text="Completed plumbing",
        state="done",
        source="mason",
        key="mason:201",
    )
    block = render_feed_block([ev], as_of_date="2026-12-10")
    assert "(date has passed)" not in block


def test_render_feed_no_as_of_date_backward_compat():
    """Feed block: no annotation when as_of_date is omitted."""
    ev = FeedEvent(
        date="2026-12-01",
        address="200 Elm St",
        unit_number="B",
        kind="open",
        fact_text="Plumbing repair | status: scheduled | scheduled 2026-12-05",
        state="open",
        source="mason",
        key="mason:200",
        scheduled_date="2026-12-05",
    )
    block = render_feed_block([ev])
    assert "(date has passed)" not in block


def test_render_watching_past_scheduled_date_annotated():
    """Watching block appends '(date has passed)' when scheduled_date < as_of_date."""
    ev = FeedEvent(
        date=None,
        address="100 Main St",
        unit_number="A",
        kind="open",
        fact_text="Broken window | status: scheduled | scheduled 2026-12-01",
        state="open",
        source="mason",
        key="mason:100",
        since="2026-10-12",
        scheduled_date="2026-12-01",
    )
    block = render_watching_block([ev], as_of_date="2026-12-05")
    assert "(date has passed)" in block
    # since should be suppressed when scheduled_date is set
    assert "| since " not in block


def test_render_watching_future_scheduled_date_no_annotation():
    """Watching block does NOT annotate when scheduled_date >= as_of_date."""
    ev = FeedEvent(
        date=None,
        address="100 Main St",
        unit_number="A",
        kind="open",
        fact_text="Broken window | status: scheduled | scheduled 2026-12-15",
        state="open",
        source="mason",
        key="mason:100",
        since="2026-10-12",
        scheduled_date="2026-12-15",
    )
    block = render_watching_block([ev], as_of_date="2026-12-10")
    assert "(date has passed)" not in block


def test_render_watching_no_as_of_date_backward_compat():
    """Watching block: no annotation when as_of_date is omitted."""
    ev = FeedEvent(
        date=None,
        address="100 Main St",
        unit_number="A",
        kind="open",
        fact_text="Broken window | status: scheduled | scheduled 2026-12-01",
        state="open",
        source="mason",
        key="mason:100",
        since="2026-10-12",
        scheduled_date="2026-12-01",
    )
    block = render_watching_block([ev])
    assert "(date has passed)" not in block


def test_render_feed_same_day_not_flagged():
    """Feed block: same-day scheduled_date == as_of_date is NOT past."""
    ev = FeedEvent(
        date="2026-12-01",
        address="200 Elm St",
        unit_number="B",
        kind="open",
        fact_text="Plumbing | status: scheduled | scheduled 2026-12-10",
        state="open",
        source="mason",
        key="mason:200",
        scheduled_date="2026-12-10",
    )
    block = render_feed_block([ev], as_of_date="2026-12-10")
    assert "(date has passed)" not in block


def test_scheduled_date_has_passed_helper():
    """Direct unit test for the comparison helper."""
    ev_past = FeedEvent(
        date="2026-12-01", address="A", unit_number="", kind="open",
        fact_text="x", state="open", source="mason", key="k",
        scheduled_date="2026-12-05",
    )
    ev_future = FeedEvent(
        date="2026-12-01", address="A", unit_number="", kind="open",
        fact_text="x", state="open", source="mason", key="k",
        scheduled_date="2026-12-15",
    )
    ev_none = FeedEvent(
        date="2026-12-01", address="A", unit_number="", kind="done",
        fact_text="x", state="done", source="mason", key="k",
    )
    assert _scheduled_date_has_passed(ev_past, "2026-12-10") is True
    assert _scheduled_date_has_passed(ev_future, "2026-12-10") is False
    assert _scheduled_date_has_passed(ev_none, "2026-12-10") is False
    assert _scheduled_date_has_passed(ev_past, None) is False
    # Same day: not past
    assert _scheduled_date_has_passed(ev_past, "2026-12-05") is False


# =====================================================================
# Fix 2: listing_price_change kind + directional fact_text
# =====================================================================

def test_listing_price_change_kind_and_lowered():
    """Price drop produces kind=listing_price_change and 'lowered' text."""
    snaps = [{
        "period_start": "2026-11-17", "period_end": "2026-11-23",
        "unit_contexts": [{
            "unit_id": 145,
            "address": "90 Moody Avenue - Unit #2",
            "advertised_rent": "1795.00", "days_on_market": 4,
            "rentengine_status": "Available",
            "price_changes": [
                {"old_rent": "1850.00", "new_rent": "1795.00", "date_display": "Nov 18"},
            ],
            "since_listed": {}, "since_listed_date_display": None,
            "upcoming_tours": [],
        }],
    }]
    events = from_leasing_snapshots(snaps, "2026-11-01", "2026-11-30")
    price = [e for e in events if e.kind == "listing_price_change"]
    assert len(price) == 1
    ev = price[0]
    assert ev.fact_text == "listing price lowered from $1,850 to $1,795"
    assert ev.source == "leasing"
    assert ev.key == "leasing:145:listing_price_change:2026-11-18"


def test_listing_price_change_raised():
    """Price increase produces 'raised' text."""
    snaps = [{
        "period_start": "2026-11-17", "period_end": "2026-11-23",
        "unit_contexts": [{
            "unit_id": 200,
            "address": "50 Elm St - Unit A",
            "advertised_rent": "1900.00", "days_on_market": 2,
            "rentengine_status": "Available",
            "price_changes": [
                {"old_rent": "1800.00", "new_rent": "1900.00", "date_display": "Nov 20"},
            ],
            "since_listed": {}, "since_listed_date_display": None,
            "upcoming_tours": [],
        }],
    }]
    events = from_leasing_snapshots(snaps, "2026-11-01", "2026-11-30")
    price = [e for e in events if e.kind == "listing_price_change"]
    assert len(price) == 1
    assert "raised" in price[0].fact_text


def test_listing_price_no_old_kind():
    """Old kind='price_change' no longer appears."""
    snaps = [{
        "period_start": "2026-11-17", "period_end": "2026-11-23",
        "unit_contexts": [{
            "unit_id": 145,
            "address": "90 Moody Avenue - Unit #2",
            "advertised_rent": "1795.00", "days_on_market": 4,
            "rentengine_status": "Available",
            "price_changes": [
                {"old_rent": "1850.00", "new_rent": "1795.00", "date_display": "Nov 18"},
            ],
            "since_listed": {}, "since_listed_date_display": None,
            "upcoming_tours": [],
        }],
    }]
    events = from_leasing_snapshots(snaps, "2026-11-01", "2026-11-30")
    assert not any(e.kind == "price_change" for e in events)


# =====================================================================
# Fix 3: Mason description fallback in maintenance_fact_text
# =====================================================================

from comms.feed import _sanitize_description


def test_description_fallback_when_no_title_or_category():
    """Description is used when text_index has no entry and category is empty."""
    result = maintenance_fact_text(
        "99999", "2026-11-01", "", {},
        description="Faucet leaking in kitchen. Called plumber.",
    )
    assert result == "Faucet leaking in kitchen"


def test_description_fallback_first_sentence_only():
    """Only the first sentence of the description is used."""
    result = maintenance_fact_text(
        "99999", "2026-11-01", None, {},
        description="Toilet running constantly. Tenant reported last week. Urgent.",
    )
    assert result == "Toilet running constantly"


def test_description_fallback_capped_at_100_chars():
    """Description is capped at ~100 characters (word boundary)."""
    long_desc = "A " * 80  # 160 chars
    result = maintenance_fact_text("99999", "2026-11-01", None, {}, description=long_desc)
    assert len(result) <= 101  # _shorten allows up to limit


def test_description_fallback_banned_words_scrubbed():
    """Banned words in description are sanitized."""
    result = maintenance_fact_text(
        "99999", "2026-11-01", None, {},
        description="Mold found in bathroom. Needs cleaning.",
    )
    assert "mold" not in result.lower()
    assert "organic growth" in result.lower()


def test_description_fallback_phone_scrubbed():
    """Phone numbers in description are scrubbed."""
    result = maintenance_fact_text(
        "99999", "2026-11-01", None, {},
        description="Call 555-123-4567 for access.",
    )
    assert "555" not in result
    assert "[phone]" in result


def test_description_fallback_owner_phrasing_scrubbed():
    """Owner phrasing in description is scrubbed."""
    result = maintenance_fact_text(
        "99999", "2026-11-01", None, {},
        description="Informed the owner about the issue.",
    )
    assert "the owner" not in result.lower()


def test_description_not_used_when_title_exists():
    """Description is ignored when text_index has a title."""
    idx = {
        "100": {
            "title": "Fix roof leak",
            "ai_summary": "",
            "vendor_name": "",
            "date_closed": "2026-11-15",
        },
    }
    result = maintenance_fact_text(
        "100", "2026-11-15", None, idx,
        description="Something completely different",
    )
    assert result == "Fix roof leak"
    assert "Something" not in result


def test_description_not_used_when_category_exists():
    """Category takes precedence when description is provided but category is non-empty."""
    # Description is preferred over category per the new fallback order
    result = maintenance_fact_text(
        "99999", "2026-11-01", "Plumbing", {},
        description="Faucet dripping",
    )
    # Description is now BEFORE category in fallback chain
    assert result == "Faucet dripping"


def test_description_empty_falls_through_to_category():
    """Empty description falls through to category."""
    result = maintenance_fact_text(
        "99999", "2026-11-01", "HVAC", {},
        description="",
    )
    assert result == "HVAC work"


def test_description_blank_falls_through_to_category():
    """Whitespace-only description falls through to category."""
    result = maintenance_fact_text(
        "99999", "2026-11-01", "Plumbing", {},
        description="   ",
    )
    assert result == "plumbing work"


def test_from_mason_fact_uses_description_fallback():
    """from_mason_fact passes description to maintenance_fact_text."""
    fact = _mason_completed_fact(
        description="Garbage disposal jammed",
        work_order_number="99999",
        completed_date="2026-11-15",
        sc_work_done_date="2026-11-15",
    )
    ev = from_mason_fact(fact, "completed", text_index={})
    assert "Garbage disposal jammed" in ev.fact_text


def test_sanitize_description_empty():
    assert _sanitize_description("") == ""
    assert _sanitize_description(None) == ""


def test_sanitize_description_first_sentence():
    assert _sanitize_description("First sentence. Second sentence.") == "First sentence"


def test_sanitize_description_long_truncated():
    long = "Word " * 30  # 150 chars
    result = _sanitize_description(long, limit=100)
    assert len(result) <= 100


# =====================================================================
# _normalize_ref
# =====================================================================

def test_normalize_ref_strips_brackets():
    assert _normalize_ref("[e1]") == "e1"


def test_normalize_ref_lowercases():
    assert _normalize_ref("E3") == "e3"


def test_normalize_ref_strips_whitespace():
    assert _normalize_ref("  e2  ") == "e2"


def test_normalize_ref_combined():
    """Brackets + uppercase + whitespace all normalized together."""
    assert _normalize_ref("  [E5] ") == "e5"


def test_normalize_ref_passthrough():
    """Already-normal ref unchanged."""
    assert _normalize_ref("w3") == "w3"


# =====================================================================
# enrich_structured_note — bracket-ref resolution
# =====================================================================

def test_enrich_structured_note_bracket_ref_resolves():
    """enrich resolves '[e1]' the same as 'e1'."""
    ai_result = {
        "intro": "Quiet month.",
        "timeline": [{"ref": "[e1]", "line": "Repaired."}],
        "still_open": [],
    }
    feed_events = [FeedEvent(
        "2026-11-15", "123 Main St", "A", "completed", "fix faucet",
        "done", "mason", "mason:42", unit_id=10,
    )]
    result = enrich_structured_note(ai_result, feed_events, [])
    entry = result["timeline"][0]
    # Metadata resolved despite bracket ref
    assert entry["kind"] == "completed"
    assert entry["key"] == "mason:42"
    assert entry["source"] == "mason"
    # Raw ref preserved in output
    assert entry["ref"] == "[e1]"


def test_enrich_structured_note_uppercase_ref_resolves():
    """enrich resolves 'E1' the same as 'e1'."""
    ai_result = {
        "intro": "",
        "timeline": [{"ref": "E1", "line": "Done."}],
        "still_open": [{"ref": "W1", "line": "Open."}],
    }
    feed_events = [FeedEvent(
        "2026-11-15", "100 Elm St", "", "completed", "repair",
        "done", "mason", "mason:50",
    )]
    watching_events = [FeedEvent(
        None, "200 Oak Ave", "", "open", "leak",
        "open", "mason", "mason:60",
        since="2026-10-01",
    )]
    result = enrich_structured_note(ai_result, feed_events, watching_events)
    assert result["timeline"][0]["key"] == "mason:50"
    assert result["still_open"][0]["key"] == "mason:60"


# =====================================================================
# _build_listing_line — deterministic listing line
# =====================================================================

def test_build_listing_line_full_counts():
    """All counts present → full deterministic line."""
    ev = FeedEvent(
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
    )
    line = _build_listing_line(ev)
    assert line == (
        "26 Reid St - Unit 8 is listed at $1,200"
        " \u2014 38 days on market, 8 leads, 4 showings, 0 applications."
    )


def test_build_listing_line_missing_counts_omitted():
    """Counts that are None are omitted entirely — no 'None' in output."""
    ev = FeedEvent(
        date=None, address="10 Elm St", unit_number="A",
        kind="listing_status",
        fact_text="asking $950, 5 days on market",
        state="standing", source="leasing", key="leasing:2:status",
        metadata={
            "asking": "$950",
            "days_on_market": 5,
            # leads, showings_completed, applications_received all absent
        },
    )
    line = _build_listing_line(ev)
    assert line == "10 Elm St - A is listed at $950 \u2014 5 days on market."
    assert "None" not in line


def test_build_listing_line_singular_counts():
    """Singular forms for 1 day, 1 lead, 1 showing, 1 application."""
    ev = FeedEvent(
        date=None, address="5 Oak Ave", unit_number="",
        kind="listing_status",
        fact_text="asking $800, 1 day on market; since listing: 1 lead, 1 showing completed, 1 application",
        state="standing", source="leasing", key="leasing:3:status",
        metadata={
            "asking": "$800",
            "days_on_market": 1,
            "leads": 1,
            "showings_completed": 1,
            "applications_received": 1,
        },
    )
    line = _build_listing_line(ev)
    assert line == (
        "5 Oak Ave is listed at $800"
        " \u2014 1 day on market, 1 lead, 1 showing, 1 application."
    )


def test_build_listing_line_no_metadata_returns_none():
    """No metadata → returns None (graceful fallback)."""
    ev = FeedEvent(
        date=None, address="99 Pine", unit_number="",
        kind="listing_status",
        fact_text="listed",
        state="standing", source="leasing", key="leasing:4:status",
        metadata=None,
    )
    assert _build_listing_line(ev) is None


# =====================================================================
# enrich_structured_note — listing_status line replacement
# =====================================================================

def test_enrich_replaces_listing_status_line():
    """Model's line is replaced with deterministic text for listing_status."""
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
    ai_result = {
        "intro": "Quiet month.",
        "timeline": [],
        "still_open": [{"ref": "w1", "line": "Unit 8 is listed at $1,200 with 38 days on market."}],
    }
    result = enrich_structured_note(ai_result, [], watching)
    entry = result["still_open"][0]
    assert entry["line"] == (
        "26 Reid St - Unit 8 is listed at $1,200"
        " \u2014 38 days on market, 8 leads, 4 showings, 0 applications."
    )


def test_enrich_replaces_even_when_model_included_counts():
    """Model's line is replaced even if it already included counts."""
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
    ai_result = {
        "intro": "",
        "timeline": [],
        "still_open": [{
            "ref": "w1",
            "line": "26 Reid St - Unit 8 is listed at $1,200 — 38 days on market, 8 leads, 4 showings, 0 applications.",
        }],
    }
    result = enrich_structured_note(ai_result, [], watching)
    entry = result["still_open"][0]
    # Deterministic line is identical — still replaced, not passed through
    assert entry["line"] == (
        "26 Reid St - Unit 8 is listed at $1,200"
        " \u2014 38 days on market, 8 leads, 4 showings, 0 applications."
    )


def test_enrich_non_listing_watching_untouched():
    """Non-listing_status watching entries keep the model's line."""
    watching = [FeedEvent(
        date=None, address="10 Elm St", unit_number="A",
        kind="open_work_order",
        fact_text="HVAC repair pending",
        state="open", source="mason", key="mason:99",
        since="2026-10-01",
    )]
    ai_result = {
        "intro": "",
        "timeline": [],
        "still_open": [{"ref": "w1", "line": "HVAC repair is pending."}],
    }
    result = enrich_structured_note(ai_result, [], watching)
    assert result["still_open"][0]["line"] == "HVAC repair is pending."
