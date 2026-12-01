import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0001_initial"),
        ("invoices", "0002_invoice_draft_and_rejection"),
    ]

    operations = [
        migrations.AddField(
            model_name="invoice",
            name="funded_by_investor",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="funded_invoices",
                to="accounts.investorprofile",
            ),
        ),
    ]
