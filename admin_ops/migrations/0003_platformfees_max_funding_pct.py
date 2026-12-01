from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("admin_ops", "0002_admin_roles"),
    ]

    operations = [
        migrations.AddField(
            model_name="platformfees",
            name="max_funding_pct",
            field=models.PositiveIntegerField(default=80),
        ),
    ]
