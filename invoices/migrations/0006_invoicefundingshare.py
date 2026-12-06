import uuid

from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0003_investor_agreement"),
        ("invoices", "0005_invoice_principal_repaid_cents"),
    ]

    operations = [
        migrations.CreateModel(
            name="InvoiceFundingShare",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("principal_cents", models.BigIntegerField()),
                ("share_bps", models.PositiveIntegerField(default=0)),
                (
                    "invoice",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="funding_shares",
                        to="invoices.invoice",
                    ),
                ),
                (
                    "investor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="invoice_funding_shares",
                        to="accounts.investorprofile",
                    ),
                ),
            ],
            options={
                "ordering": ["id"],
                "unique_together": {("invoice", "investor")},
            },
        ),
    ]
