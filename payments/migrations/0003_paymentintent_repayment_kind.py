from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0002_payments_ngn_holds"),
    ]

    operations = [
        migrations.AlterField(
            model_name="paymentintent",
            name="kind",
            field=models.CharField(
                choices=[
                    ("deposit", "Deposit"),
                    ("withdrawal", "Withdrawal"),
                    ("invoice_payout", "Invoice payout"),
                    ("repayment", "Invoice repayment"),
                ],
                max_length=16,
            ),
        ),
    ]
