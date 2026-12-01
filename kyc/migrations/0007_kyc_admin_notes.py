from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("kyc", "0006_kyc_liveness_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="kycrecord",
            name="admin_notes",
            field=models.TextField(blank=True, default=""),
        ),
    ]
