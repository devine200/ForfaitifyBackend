from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from admin_ops.models import AdminMembership, AdminRole, ROLE_CAPABILITIES, ROLE_META
from balances.services import get_or_create_balance
from kyc.models import KycRecord, ReviewStatus

User = get_user_model()


class Command(BaseCommand):
    help = "Create or promote an admin user with Super Admin role."

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True)
        parser.add_argument("--password", required=True)
        parser.add_argument("--name", default="Admin")
        parser.add_argument("--role", default="super_admin")

    def handle(self, *args, **options):
        email = options["email"].strip().lower()
        role_slug = options["role"]
        for slug, caps in ROLE_CAPABILITIES.items():
            name, description = ROLE_META[slug]
            AdminRole.objects.update_or_create(
                slug=slug,
                defaults={"name": name, "description": description, "capabilities": caps},
            )
        role = AdminRole.objects.filter(slug=role_slug).first()
        if not role:
            raise SystemExit(f"Unknown role {role_slug}")
        user, created = User.objects.get_or_create(
            email=email,
            defaults={
                "full_name": options["name"],
                "is_active": True,
                "is_staff": True,
                "is_admin": True,
                "email_verified": True,
            },
        )
        user.set_password(options["password"])
        user.is_active = True
        user.is_staff = True
        user.is_admin = True
        user.email_verified = True
        user.full_name = options["name"]
        user.save()
        AdminMembership.objects.update_or_create(
            user=user,
            defaults={"role": role, "disabled_at": None},
        )
        KycRecord.objects.get_or_create(
            user=user,
            verification_kind="",
            defaults={
                "provider_status": ReviewStatus.APPROVED,
                "admin_status": ReviewStatus.APPROVED,
            },
        )
        get_or_create_balance(user)
        action = "Created" if created else "Updated"
        self.stdout.write(self.style.SUCCESS(f"{action} admin {email} ({role.name})"))
