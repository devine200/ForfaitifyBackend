from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("kyc", "0008_audit_remediation_kyc_ttl"),
    ]

    operations = [
        migrations.AddField(
            model_name="kycrecord",
            name="admin_decision_session_id",
            field=models.CharField(blank=True, default="", max_length=128),
        ),
    ]
