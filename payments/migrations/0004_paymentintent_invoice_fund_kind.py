from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0003_paymentintent_repayment_kind"),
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
                    ("invoice_fund", "Invoice fund"),
                ],
                max_length=16,
            ),
        ),
    ]
