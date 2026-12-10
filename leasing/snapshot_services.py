"""
Service layer for building weekly UnitLeasingSnapshot rows.

Extracted from the build_leasing_snapshots management command so it can be
called from web views and scheduled jobs as well as the CLI.  Contains only
business logic -- no Django management-command objects, no stdout, no
self.style, no CommandError.

Progress is reported via an optional callback matching the convention in
comms/distribution_services.py:  callable(event: str, payload: dict).
"""

import logging
import time
from datetime import date

from django.db import connection

from core.models import Unit
from integrations.rentengine.client import RentEngineClient
from integrations.rentengine.mappers import (
    build_unit_applications,
    build_unit_marked_available_dates,
    is_group_paid,
)
from integrations.rentvine.client import RentvineClient
from integrations.rentvine.listing_dates import build_unit_advertised_dates
from leasing.selectors import (
    compute_leasing_metrics_bulk,
    compute_segment_benchmarks,
    compute_since_listed_totals,
)
from leasing.snapshots import build_unit_snapshot

logger = logging.getLogger(__name__)


def build_leasing_snapshots(
    period_start,
    period_end,
    unit_id=None,
    dry_run=False,
    progress_cb=None,
):
    """
    Build weekly UnitLeasingSnapshot rows for active units.

    Args:
        period_start: First day of the period (date).
        period_end: Last day of the period (date), inclusive.
        unit_id: Optional single core.Unit ID to process.
        dry_run: If True, compute metrics without writing to the database.
        progress_cb: Optional callable(event: str, payload: dict) for live
            progress reporting.  Events emitted (all payloads include
            "message"; warning/error payloads also include "level"):

                "run_start"                 -- header / blank line
                "rentvine_listings_fetched"
                "rentvine_listings_failed"  -- level=warning
                "advertised_date_match"
                "advertised_date_warning"   -- level=error
                "reporting_units_skipped"   -- level=warning
                "reporting_units_fetched"
                "reporting_units_failed"    -- level=warning
                "dma_match"
                "dma_warning"               -- level=error
                "applications_fetched"
                "application_match"
                "applications_failed"       -- level=error
                "since_listed_computed"
                "benchmarks_computed"

    Returns:
        dict:
            created_count  (int)
            updated_count  (int)
            fetch_failures (int)
            rows           (list[tuple])
            errors         (list[tuple(int, str, str)])
            elapsed        (float)
            dry_run        (bool)

    Raises:
        ValueError: If no units match the filters.
    """

    def _emit(event, payload):
        if progress_cb is not None:
            progress_cb(event, payload)

    # ---- Load units ----
    qs = Unit.objects.filter(rentengine_id__isnull=False).select_related(
        "property"
    )
    if unit_id is not None:
        qs = qs.filter(id=unit_id)

    units = list(qs.order_by("id"))
    if not units:
        raise ValueError("No units matched the filters.")

    _emit("run_start", {
        "message": (
            f"Period: {period_start} to {period_end}  |  "
            f"Units: {len(units)}  |  Dry run: {dry_run}"
        ),
    })
    _emit("run_start", {"message": ""})

    # ---- Pre-compute all local metrics in bulk (three DB queries) ----
    all_metrics = compute_leasing_metrics_bulk(units, period_start, period_end)

    # ---- Close DB connection before API loop ----
    # Railway's Postgres drops idle connections during long API work.
    connection.close()

    client = RentEngineClient()

    # ---- Fetch RentVine listing dates once for all units ----
    rv_advertised_dates = {}
    try:
        rv_client = RentvineClient()
        rv_listings = rv_client.get_all("properties/listings/search")
        rv_advertised_dates = build_unit_advertised_dates(rv_listings)
        _emit("rentvine_listings_fetched", {
            "message": (
                f"RentVine listings: {len(rv_listings)} fetched, "
                f"{len(rv_advertised_dates)} active with advertisedDate"
            ),
        })
    except Exception as exc:
        msg = f"RentVine listing fetch failed: {exc}"
        logger.warning(msg)
        _emit("rentvine_listings_failed", {
            "message": msg,
            "level": "warning",
        })

    # ---- Sanity check: how many units matched an advertised date? ----
    rv_unit_ids = {u.rentvine_id for u in units if u.rentvine_id is not None}
    matched_count = len(rv_unit_ids & set(rv_advertised_dates.keys()))
    unmatched_count = len(rv_unit_ids) - matched_count
    _emit("advertised_date_match", {
        "message": (
            f"Advertised date match: {matched_count}/{len(rv_unit_ids)} "
            f"units matched, {unmatched_count} without"
        ),
    })
    if len(rv_unit_ids) > 0 and unmatched_count > len(rv_unit_ids) / 2:
        msg = (
            "WARNING: More than half of units have no advertised date. "
            "The unitID join may be broken \u2014 days on market will be "
            "missing from most emails. Investigate before sending."
        )
        logger.error(msg)
        _emit("advertised_date_warning", {
            "message": msg,
            "level": "error",
        })

    # ---- Fetch RentEngine /reporting/units once for all units ----
    re_marked_available_dates = {}
    span_days = (period_end - period_start).days
    if span_days > 32:
        msg = (
            f"Period span is {span_days} days (max 32). Skipping "
            f"/reporting/units \u2014 date_marked_available will be null "
            f"and days on market will be omitted from emails."
        )
        logger.warning(msg)
        _emit("reporting_units_skipped", {
            "message": msg,
            "level": "warning",
        })
    else:
        try:
            re_rows = client.get_reporting_units(period_start, period_end)
            re_marked_available_dates = (
                build_unit_marked_available_dates(re_rows)
            )
            _emit("reporting_units_fetched", {
                "message": (
                    f"RentEngine /reporting/units: {len(re_rows)} rows, "
                    f"{len(re_marked_available_dates)} with "
                    f"date_marked_available"
                ),
            })
        except Exception as exc:
            msg = f"RentEngine /reporting/units fetch failed: {exc}"
            logger.warning(msg)
            _emit("reporting_units_failed", {
                "message": msg,
                "level": "warning",
            })

        # Sanity check: how many units matched a date_marked_available?
        re_unit_ids = {
            u.rentengine_id for u in units
            if u.rentengine_id is not None
        }
        re_matched = len(
            re_unit_ids & set(re_marked_available_dates.keys())
        )
        re_unmatched = len(re_unit_ids) - re_matched
        _emit("dma_match", {
            "message": (
                f"date_marked_available match: {re_matched}/"
                f"{len(re_unit_ids)} units matched, "
                f"{re_unmatched} without"
            ),
        })
        if len(re_unit_ids) > 0 and re_unmatched > len(re_unit_ids) / 2:
            msg = (
                "WARNING: More than half of units have no "
                "date_marked_available. The unit_id join may be "
                "broken \u2014 days on market will be missing from most "
                "emails. Investigate before sending."
            )
            logger.error(msg)
            _emit("dma_warning", {
                "message": msg,
                "level": "error",
            })

    # ---- Fetch application data once for all units ----
    app_period_counts = {}   # unit_id (RE) -> int
    unit_applications = {}   # unit_id (RE) -> list of app dicts
    all_group_rows = []      # kept for since-listed counting
    try:
        app_rows = client.get_reporting_applications(
            period_start, period_end,
        )
        all_group_rows = client.get_rental_application_groups()
        app_period_counts, unit_applications = build_unit_applications(
            all_group_rows, period_start, period_end,
            reporting_rows=app_rows,
        )
        total_entries = sum(len(v) for v in unit_applications.values())
        total_period = sum(app_period_counts.values())
        _emit("applications_fetched", {
            "message": (
                f"Applications: {len(app_rows)} reporting rows, "
                f"{len(all_group_rows)} groups, "
                f"{total_period} paid in period, "
                f"{total_entries} entries (incl carried-over) across "
                f"{len(unit_applications)} units"
            ),
        })

        # Sanity check: how many of our units got application data?
        re_unit_ids = {
            u.rentengine_id for u in units
            if u.rentengine_id is not None
        }
        app_matched = len(
            re_unit_ids & set(unit_applications.keys())
        )
        _emit("application_match", {
            "message": (
                f"Application match: {app_matched}/{len(re_unit_ids)} "
                f"units have applications"
            ),
        })
    except Exception as exc:
        msg = (
            f"WARNING: Application data fetch failed: {exc}  "
            f"Applications will be MISSING from every email this run. "
            f"Investigate before sending."
        )
        logger.error(msg)
        _emit("applications_failed", {
            "message": msg,
            "level": "error",
        })

    # ---- Compute since-listed cumulative totals once for all units ----
    dma_by_unit_id = {}
    for u in units:
        dma = (re_marked_available_dates or {}).get(u.rentengine_id)
        if dma:
            dma_by_unit_id[u.id] = dma
    since_listed_map = compute_since_listed_totals(
        units, period_end, marked_available_dates=dma_by_unit_id,
    )

    # Merge group-based application counts into since-listed totals.
    # For each unit with a dma, count paid groups with submitted_at
    # in [dma, end].
    re_to_core = {
        u.rentengine_id: u.id for u in units
        if u.rentengine_id is not None
    }
    dma_by_re_id = {
        u.rentengine_id: dma_by_unit_id[u.id]
        for u in units
        if u.rentengine_id is not None and u.id in dma_by_unit_id
    }
    for group in all_group_rows:
        if not is_group_paid(group):
            continue
        re_uid = group.get("unit_id")
        if re_uid is None:
            continue
        try:
            re_uid = int(re_uid)
        except (ValueError, TypeError):
            continue
        dma = dma_by_re_id.get(re_uid)
        if dma is None:
            continue
        submitted_raw = group.get("submitted_at")
        if not submitted_raw:
            continue
        try:
            submitted_date = date.fromisoformat(str(submitted_raw)[:10])
        except (ValueError, TypeError):
            continue
        if dma <= submitted_date <= period_end:
            core_uid = re_to_core.get(re_uid)
            if core_uid is not None and core_uid in since_listed_map:
                since_listed_map[core_uid].setdefault(
                    "applications_received", 0
                )
                since_listed_map[core_uid]["applications_received"] += 1

    _emit("since_listed_computed", {
        "message": (
            f"Since-listed totals: {len(since_listed_map)}/"
            f"{len(units)} units have date_marked_available"
        ),
    })

    # ---- Compute segment benchmarks once for all units ----
    benchmarks = compute_segment_benchmarks(period_end)

    all_br_counts = {}
    for u in units:
        if u.bedrooms is not None:
            all_br_counts.setdefault(u.bedrooms, set()).add(u.id)

    benchmark_parts = []
    for br in sorted(all_br_counts.keys()):
        count = len(all_br_counts[br])
        if br in benchmarks:
            benchmark_parts.append(f"{br}BR={count} units (qualified)")
        else:
            benchmark_parts.append(f"{br}BR={count} units (suppressed <5)")
    _emit("benchmarks_computed", {
        "message": (
            f"Benchmarks: {', '.join(benchmark_parts) or 'none'}"
        ),
    })

    # ---- Market comps budget ----
    # Metered at $0.50/call, 60/day cap. Budget limits total ATTEMPTS
    # (not successes) across the entire run.
    comps_budget = {"remaining": 30}

    # ---- Per-unit loop ----
    created_count = 0
    updated_count = 0
    fetch_failures = 0
    errors = []
    rows = []

    t0 = time.monotonic()

    for unit in units:
        m = all_metrics[unit.id]
        addr = unit.display_address or f"(unit {unit.id})"

        try:
            if dry_run:
                # Still call reporting endpoint to show what we'd get
                reporting_ok = False
                calls = None
                texts = None
                upcoming = None
                dom = None

                if unit.rentengine_id is not None:
                    try:
                        rpt = client.get_unit_leasing_performance(
                            unit.rentengine_id, period_start, period_end,
                        )
                        if isinstance(rpt, dict) and "unit_id" in rpt:
                            reporting_ok = True
                            calls = rpt.get("total_calls")
                            texts = rpt.get("outbound_texts")
                            upcoming = rpt.get("upcoming_showings")
                            dom = rpt.get("days_on_market")
                    except Exception:
                        pass

                rows.append((
                    unit.id, addr,
                    m["new_leads"], m["showings_scheduled"],
                    m["showings_completed"], m["showings_canceled"],
                    m["showings_missed"],
                    app_period_counts.get(unit.rentengine_id, 0),
                    calls, texts, upcoming, dom, reporting_ok,
                ))
            else:
                snapshot, was_created = build_unit_snapshot(
                    unit, period_start, period_end, client=client,
                    rv_advertised_dates=rv_advertised_dates,
                    re_marked_available_dates=re_marked_available_dates,
                    applications=unit_applications.get(
                        unit.rentengine_id, [],
                    ),
                    applications_received=app_period_counts.get(
                        unit.rentengine_id, 0,
                    ),
                    segment_benchmark=benchmarks.get(
                        unit.bedrooms, {},
                    ) if unit.bedrooms is not None else {},
                    since_listed=since_listed_map.get(unit.id, {}),
                    comps_budget=comps_budget,
                )
                if was_created:
                    created_count += 1
                else:
                    updated_count += 1

                if not snapshot.reporting_fetch_ok:
                    fetch_failures += 1

                rows.append((
                    unit.id, addr,
                    snapshot.new_leads, snapshot.showings_scheduled,
                    snapshot.showings_completed, snapshot.showings_canceled,
                    snapshot.showings_missed, snapshot.applications_received,
                    snapshot.touchpoints_calls, snapshot.touchpoints_texts,
                    snapshot.upcoming_showings, snapshot.days_on_market,
                    snapshot.reporting_fetch_ok,
                ))

        except Exception as exc:
            errors.append((unit.id, addr, str(exc)))
            logger.warning(
                "snapshot_unit_error",
                extra={"unit_id": unit.id, "error": str(exc)},
            )

    elapsed = round(time.monotonic() - t0, 1)

    return {
        "created_count": created_count,
        "updated_count": updated_count,
        "fetch_failures": fetch_failures,
        "rows": rows,
        "errors": errors,
        "elapsed": elapsed,
        "dry_run": dry_run,
    }
