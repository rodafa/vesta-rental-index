"""
Build weekly UnitLeasingSnapshot rows for all active units.

Usage:
    python manage.py build_leasing_snapshots
    python manage.py build_leasing_snapshots --start 2026-08-25 --end 2026-08-31
    python manage.py build_leasing_snapshots --start 2026-08-25 --end 2026-08-31 --unit-id 42
    python manage.py build_leasing_snapshots --start 2026-08-25 --end 2026-08-31 --dry-run
    python manage.py build_leasing_snapshots --start 2026-08-24 --end 2026-08-31 --force
"""

from django.core.management.base import BaseCommand, CommandError

from leasing.periods import resolve_period
from leasing.snapshot_services import build_leasing_snapshots


class Command(BaseCommand):
    help = "Build weekly UnitLeasingSnapshot rows for units with a rentengine_id."

    def add_arguments(self, parser):
        parser.add_argument(
            "--start",
            default=None,
            help="Period start date (YYYY-MM-DD), inclusive. Defaults to last complete Tue\u2013Mon week.",
        )
        parser.add_argument(
            "--end",
            default=None,
            help="Period end date (YYYY-MM-DD), inclusive. Defaults to last complete Tue\u2013Mon week.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Skip period validation (length and weekday checks). For intentional backfills.",
        )
        parser.add_argument(
            "--unit-id",
            type=int,
            default=None,
            help="Process a single core.Unit by ID.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Compute and print metrics without writing to the database.",
        )

    def handle(self, *args, **options):
        start, end = resolve_period(
            options["start"], options["end"], options["force"],
            stdout=self.stdout,
        )

        def _progress(event, payload):
            msg = payload.get("message", "")
            level = payload.get("level")
            if level == "error":
                self.stdout.write(self.style.ERROR(msg))
            elif level == "warning":
                self.stdout.write(self.style.WARNING(msg))
            else:
                self.stdout.write(msg)

        try:
            result = build_leasing_snapshots(
                period_start=start,
                period_end=end,
                unit_id=options["unit_id"],
                dry_run=options["dry_run"],
                progress_cb=_progress,
            )
        except ValueError as exc:
            raise CommandError(str(exc)) from exc

        rows = result["rows"]
        errors = result["errors"]

        # --- Table output ---
        header = (
            f"{'ID':>5}  {'Address':<30}  {'Leads':>5}  {'Sched':>5}  "
            f"{'Compl':>5}  {'Cxl':>5}  {'Miss':>5}  {'Apps':>5}  "
            f"{'Calls':>5}  {'Texts':>5}  {'UpShw':>5}  {'DOM':>5}  "
            f"{'Rpt':>3}"
        )
        self.stdout.write(header)
        self.stdout.write("-" * len(header))

        for r in rows:
            uid, addr = r[0], r[1][:30]
            vals = r[2:]

            def fmt(v):
                if v is None:
                    return "    -"
                if isinstance(v, bool):
                    return "  ok" if v else " ERR"
                return f"{v:>5}"

            line = (
                f"{uid:>5}  {addr:<30}  "
                + "  ".join(fmt(v) for v in vals)
            )
            self.stdout.write(line)

        # --- Summary ---
        self.stdout.write("")
        self.stdout.write("=" * 60)
        if result["dry_run"]:
            self.stdout.write("DRY RUN \u2014 nothing written to the database.")
        else:
            self.stdout.write(
                f"  Snapshots created   : {result['created_count']}"
            )
            self.stdout.write(
                f"  Snapshots updated   : {result['updated_count']}"
            )
            self.stdout.write(
                f"  Reporting failures  : {result['fetch_failures']}"
            )
        self.stdout.write(f"  Units processed     : {len(rows)}")
        self.stdout.write(f"  Errors              : {len(errors)}")
        self.stdout.write(f"  Elapsed             : {result['elapsed']}s")

        if errors:
            self.stdout.write("")
            self.stdout.write("ERRORS:")
            for uid, addr, err in errors:
                self.stdout.write(f"  Unit {uid} ({addr}): {err}")

        self.stdout.write("=" * 60)
