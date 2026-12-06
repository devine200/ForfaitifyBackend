from django.core.management.base import BaseCommand

from invoices.tasks import accrue_lateness_fees_task


class Command(BaseCommand):
    help = "Accrue monthly lateness fees on overdue funded invoices."

    def handle(self, *args, **options):
        result = accrue_lateness_fees_task()
        self.stdout.write(self.style.SUCCESS(str(result)))
