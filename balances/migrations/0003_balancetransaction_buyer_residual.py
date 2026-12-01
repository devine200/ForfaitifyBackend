from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("balances", "0002_payments_ngn_holds"),
    ]

    operations = [
        migrations.AlterField(
            model_name="balancetransaction",
            name="type",
            field=models.CharField(
                choices=[
                    ("deposit", "Deposit"),
                    ("withdrawal", "Withdrawal"),
                    ("repayment", "Repayment"),
                    ("return", "Return"),
                    ("fee", "Fee"),
                    ("funding", "Funding"),
                    ("pool_allocate", "Pool allocate"),
                    ("pool_withdraw", "Pool withdraw"),
                    ("buyer_residual", "Buyer residual"),
                ],
                max_length=32,
            ),
        ),
    ]
