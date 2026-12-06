# AUDIT-001: refuse negative pool principal after repayment burns.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("pools", "0002_audit_remediation_phase1"),
    ]

    operations = [
        migrations.AddConstraint(
            model_name="poolposition",
            constraint=models.CheckConstraint(
                condition=models.Q(("principal_cents__gte", 0)),
                name="poolposition_principal_nonneg",
            ),
        ),
    ]
