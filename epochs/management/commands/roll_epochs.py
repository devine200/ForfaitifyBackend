from django.core.management.base import BaseCommand

from epochs.tasks import roll_epochs_task


class Command(BaseCommand):
    help = "Advance epochs past ends_at and open the next epoch when closed."

    def handle(self, *args, **options):
        result = roll_epochs_task()
        advanced = result.get("advanced", 0) if isinstance(result, dict) else 0
        self.stdout.write(self.style.SUCCESS(f"Advanced {advanced} epoch(s)."))
