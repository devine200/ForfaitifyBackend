from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("payments", "0005_paymentintent_buyer_settle_kind"),
    ]

    operations = [
        migrations.AddField(
            model_name="paymentintent",
            name="expires_at",
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
    ]
