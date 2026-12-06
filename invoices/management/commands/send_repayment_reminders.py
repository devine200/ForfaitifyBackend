from django.core.management.base import BaseCommand

from invoices.tasks import send_repayment_reminders_task


class Command(BaseCommand):
    help = "Send repayment reminder emails for approaching/overdue invoices."

    def handle(self, *args, **options):
        result = send_repayment_reminders_task()
        self.stdout.write(self.style.SUCCESS(str(result)))
