from django.db import migrations, models
from django.db.models import Sum


def backfill_principal_repaid(apps, schema_editor):
    Invoice = apps.get_model("invoices", "Invoice")
    BalanceTransaction = apps.get_model("balances", "BalanceTransaction")
    for inv in Invoice.objects.filter(funded_amount_cents__gt=0).iterator():
        if inv.finance_step == "finance_repaid":
            inv.principal_repaid_cents = inv.funded_amount_cents or 0
            inv.save(update_fields=["principal_repaid_cents"])
            continue
        # Best-effort continuity for open loans: prior code treated gross repayments
        # as principal; keep that floor so mid-flight books do not jump.
        repaid = (
            BalanceTransaction.objects.filter(
                invoice_id=inv.id,
                type="repayment",
                status="successful",
            ).aggregate(s=Sum("amount_cents"))["s"]
            or 0
        )
        inv.principal_repaid_cents = min(int(repaid), int(inv.funded_amount_cents or 0))
        inv.save(update_fields=["principal_repaid_cents"])


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("invoices", "0004_funding_lateness_buyer_settlement"),
        ("balances", "0003_balancetransaction_buyer_residual"),
    ]

    operations = [
        migrations.AddField(
            model_name="invoice",
            name="principal_repaid_cents",
            field=models.BigIntegerField(default=0),
        ),
        migrations.RunPython(backfill_principal_repaid, noop_reverse),
    ]
