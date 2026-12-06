# AUDIT-007/008: one open repayment / buyer_settle per invoice.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0009_residual_webhook_applied_at"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="paymentintent",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("kind", "repayment"),
                    ("status__in", ["pending", "processing"]),
                )
                & ~models.Q(("invoice", None)),
                fields=("invoice",),
                name="one_open_repayment_per_invoice",
            ),
        ),
        migrations.AddConstraint(
            model_name="paymentintent",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("kind", "buyer_settle"),
                    ("status__in", ["pending", "processing"]),
                )
                & ~models.Q(("invoice", None)),
                fields=("invoice",),
                name="one_open_buyer_settle_per_invoice",
            ),
        ),
    ]
