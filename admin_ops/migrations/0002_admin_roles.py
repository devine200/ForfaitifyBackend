from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import uuid


def seed_roles(apps, schema_editor):
    AdminRole = apps.get_model("admin_ops", "AdminRole")
    ROLE_CAPABILITIES = {
        "super_admin": [
            "dashboard.view",
            "merchants.read",
            "merchants.kyc",
            "merchants.status",
            "investors.read",
            "investors.kyc",
            "investors.status",
            "invoices.read",
            "invoices.review",
            "invoices.fund",
            "pools.read",
            "pools.manage",
            "pools.withdrawals",
            "ledger.read",
            "ledger.decide",
            "fees.manage",
            "gateways.manage",
            "staff.manage",
            "support.manage",
            "notifications.view",
        ],
        "operations": [
            "dashboard.view",
            "merchants.read",
            "investors.read",
            "invoices.read",
            "invoices.review",
            "invoices.fund",
            "pools.read",
            "pools.manage",
            "pools.withdrawals",
            "ledger.read",
            "ledger.decide",
            "notifications.view",
            "support.manage",
        ],
        "compliance": [
            "dashboard.view",
            "merchants.read",
            "merchants.kyc",
            "merchants.status",
            "investors.read",
            "investors.kyc",
            "investors.status",
            "invoices.read",
            "notifications.view",
        ],
        "treasury": [
            "dashboard.view",
            "ledger.read",
            "ledger.decide",
            "gateways.manage",
            "pools.read",
            "pools.withdrawals",
            "notifications.view",
        ],
        "support": [
            "dashboard.view",
            "merchants.read",
            "investors.read",
            "invoices.read",
            "support.manage",
            "notifications.view",
        ],
    }
    ROLE_META = {
        "super_admin": ("Super Admin", "Full platform access including staff and fees."),
        "operations": ("Operations", "Invoice review, funding, pools, and ledger decisions."),
        "compliance": ("Compliance", "Merchant and investor KYC/KYB approval and account status."),
        "treasury": ("Treasury", "Ledger approvals, gateways, and pool withdrawals."),
        "support": ("Support", "Support tickets plus read-only merchant/investor/invoice context."),
    }
    for slug, caps in ROLE_CAPABILITIES.items():
        name, description = ROLE_META[slug]
        AdminRole.objects.update_or_create(
            slug=slug,
            defaults={"name": name, "description": description, "capabilities": caps},
        )


def assign_super_admin(apps, schema_editor):
    User = apps.get_model(settings.AUTH_USER_MODEL)
    AdminRole = apps.get_model("admin_ops", "AdminRole")
    AdminMembership = apps.get_model("admin_ops", "AdminMembership")
    role = AdminRole.objects.filter(slug="super_admin").first()
    if not role:
        return
    for user in User.objects.filter(is_admin=True):
        AdminMembership.objects.get_or_create(user=user, defaults={"role": role})


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("admin_ops", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="AdminRole",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("slug", models.SlugField(max_length=64, unique=True)),
                ("name", models.CharField(max_length=128)),
                ("description", models.TextField(blank=True, default="")),
                ("capabilities", models.JSONField(blank=True, default=list)),
            ],
            options={"ordering": ["name"]},
        ),
        migrations.CreateModel(
            name="AdminMembership",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("disabled_at", models.DateTimeField(blank=True, null=True)),
                (
                    "invited_by",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="admin_memberships_invited",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "role",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="memberships",
                        to="admin_ops.adminrole",
                    ),
                ),
                (
                    "user",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="admin_membership",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={"ordering": ["-created_at"]},
        ),
        migrations.AddField(
            model_name="admininvite",
            name="role",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="invites",
                to="admin_ops.adminrole",
            ),
        ),
        migrations.RunPython(seed_roles, migrations.RunPython.noop),
        migrations.RunPython(assign_super_admin, migrations.RunPython.noop),
    ]
