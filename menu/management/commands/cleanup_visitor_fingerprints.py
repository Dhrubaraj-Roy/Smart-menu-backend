from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from menu.models import DailyVisitorFingerprint


class Command(BaseCommand):
    help = "Remove expired daily visitor deduplication hashes older than N days (default: 2)."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=2, help="Retain fingerprints from the last N days.")

    def handle(self, *args, **options):
        retention_days = max(1, options["days"])
        cutoff = timezone.localdate() - timedelta(days=retention_days)
        deleted_count, _ = DailyVisitorFingerprint.objects.filter(date__lt=cutoff).delete()
        self.stdout.write(
            self.style.SUCCESS(
                f"Deleted {deleted_count} visitor fingerprint(s) older than {cutoff.isoformat()}."
            )
        )
