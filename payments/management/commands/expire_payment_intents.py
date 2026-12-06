from django.core.management.base import BaseCommand

from payments.tasks import expire_payment_intents


class Command(BaseCommand):
    help = "Warn and expire stale PENDING/PROCESSING payment intents."

    def handle(self, *args, **options):
        result = expire_payment_intents()
        self.stdout.write(self.style.SUCCESS(str(result)))
