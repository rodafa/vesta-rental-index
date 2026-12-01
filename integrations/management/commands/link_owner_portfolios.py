import logging

from django.core.management.base import BaseCommand

from integrations.rentvine.services import link_owners_from_portfolio_contacts

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Link Owner <-> Portfolio M2M from portfolio raw_data contacts (dry-run by default)"

    def add_arguments(self, parser):
        parser.add_argument(
            "--live",
            action="store_true",
            help="Actually write changes. Without this flag, runs in dry-run mode.",
        )

    def handle(self, *args, **options):
        dry_run = not options["live"]
        result = link_owners_from_portfolio_contacts(dry_run=dry_run)
        mode = "DRY RUN" if dry_run else "LIVE"
        self.stdout.write(f"\n{'='*60}")
        self.stdout.write(f"Owner-portfolio link sync ({mode})")
        self.stdout.write(f"{'='*60}")
        self.stdout.write(f"Portfolios examined: {result['examined']}")
        total_skipped = sum(len(v) for v in result["skipped"].values())
        if total_skipped:
            self.stdout.write(f"\nSkipped ({total_skipped}):")
            for reason, names in result["skipped"].items():
                if names:
                    self.stdout.write(f"  {reason}: {len(names)}")
                    for n in names:
                        self.stdout.write(f"    - {n}")
        self.stdout.write(f"\nUnchanged: {result['unchanged']}")
        verb = "WOULD ADD" if dry_run else "ADDED"
        if result["added"]:
            self.stdout.write(f"\n{verb} links ({len(result['added'])} portfolios):")
            for item in result["added"]:
                self.stdout.write(f"  {item['portfolio']}: {', '.join(item['owners'])}")
        verb = "WOULD REMOVE" if dry_run else "REMOVED"
        if result["removed"]:
            self.stdout.write(self.style.WARNING(
                f"\n{verb} links ({len(result['removed'])} portfolios):"
            ))
            for item in result["removed"]:
                self.stdout.write(self.style.WARNING(
                    f"  {item['portfolio']}: {', '.join(item['owners'])}"
                ))
        elif not result["added"]:
            self.stdout.write("\nNo changes.")
