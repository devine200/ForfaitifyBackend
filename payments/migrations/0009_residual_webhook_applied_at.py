from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("payments", "0008_audit_remediation_phase2"),
    ]

    operations = [
        migrations.AddField(
            model_name="paymentwebhookdelivery",
            name="applied_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
