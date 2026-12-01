from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("invoices", "0003_invoice_funded_by_investor"),
    ]

    operations = [
        migrations.AddField(
            model_name="invoice",
            name="accrued_lateness_cents",
            field=models.BigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="invoice",
            name="lateness_months_accrued",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="invoice",
            name="buyer_settlement_token",
            field=models.CharField(blank=True, max_length=64, null=True, unique=True),
        ),
        migrations.AddField(
            model_name="invoice",
            name="buyer_settled_cents",
            field=models.BigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="invoice",
            name="merchant_residual_cents",
            field=models.BigIntegerField(default=0),
        ),
    ]
