"""Create / show the platform ledger wallet user (AUDIT-024)."""

from __future__ import annotations

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from balances.services import get_or_create_balance

User = get_user_model()

DEFAULT_EMAIL = "platform@forfaitify.internal"
DEFAULT_NAME = "Forfaitify Platform Ledger"


class Command(BaseCommand):
    help = (
        "Create or show the platform ledger wallet user. "
        "Set PLATFORM_LEDGER_USER_ID to the printed UUID (required in prod)."
    )

    def add_arguments(self, parser):
        sub = parser.add_subparsers(dest="action", required=True)

        create = sub.add_parser("create", help="Get-or-create the platform ledger user + balance")
        create.add_argument("--email", default=DEFAULT_EMAIL)
        create.add_argument("--name", default=DEFAULT_NAME)

        show = sub.add_parser("show", help="Show configured platform ledger user + balance")
        show.add_argument(
            "--id",
            dest="user_id",
            default="",
            help="Override PLATFORM_LEDGER_USER_ID for lookup",
        )
        show.add_argument(
            "--email",
            default="",
            help="Lookup by email instead of PLATFORM_LEDGER_USER_ID",
        )

    def handle(self, *args, **options):
        action = options["action"]
        if action == "create":
            self._create(options["email"], options["name"])
        elif action == "show":
            self._show(options.get("user_id") or "", options.get("email") or "")
        else:
            raise CommandError(f"Unknown action {action}")

    def _create(self, email: str, name: str) -> None:
        email = (email or DEFAULT_EMAIL).strip().lower()
        name = (name or DEFAULT_NAME).strip()
        user, created = User.objects.get_or_create(
            email=email,
            defaults={
                "full_name": name,
                # System wallet: active for ledger posts, not staff/admin login surface.
                "is_active": True,
                "is_staff": False,
                "is_admin": False,
                "email_verified": True,
            },
        )
        if not created:
            changed = False
            if user.full_name != name:
                user.full_name = name
                changed = True
            if not user.is_active:
                user.is_active = True
                changed = True
            if not user.email_verified:
                user.email_verified = True
                changed = True
            if changed:
                user.save(update_fields=["full_name", "is_active", "email_verified", "updated_at"])
        # Unusable password — this account is not for interactive login.
        if user.has_usable_password():
            user.set_unusable_password()
            user.save(update_fields=["password"])

        balance = get_or_create_balance(user)
        action = "Created" if created else "Updated"
        self.stdout.write(self.style.SUCCESS(f"{action} platform ledger user"))
        self._print_user(user, balance)
        configured = (getattr(settings, "PLATFORM_LEDGER_USER_ID", "") or "").strip()
        if configured != str(user.id):
            self.stdout.write("")
            self.stdout.write(
                self.style.WARNING(
                    f"Set PLATFORM_LEDGER_USER_ID={user.id} in the environment "
                    "(and redeploy / restart) so fees and suspense credit this wallet."
                )
            )
        else:
            self.stdout.write(self.style.SUCCESS("PLATFORM_LEDGER_USER_ID already matches this user."))

    def _show(self, user_id: str, email: str) -> None:
        user = None
        if email:
            user = User.objects.filter(email=email.strip().lower()).first()
            if user is None:
                raise CommandError(f"No user with email {email.strip().lower()}")
        else:
            pid = (user_id or getattr(settings, "PLATFORM_LEDGER_USER_ID", "") or "").strip()
            if not pid:
                raise CommandError(
                    "PLATFORM_LEDGER_USER_ID is unset. Pass --id / --email, "
                    "or run: python manage.py platform_ledger create"
                )
            user = User.objects.filter(pk=pid).first()
            if user is None:
                raise CommandError(f"PLATFORM_LEDGER_USER_ID={pid} does not resolve to a user.")

        balance = get_or_create_balance(user)
        self._print_user(user, balance)
        configured = (getattr(settings, "PLATFORM_LEDGER_USER_ID", "") or "").strip()
        if configured == str(user.id):
            self.stdout.write(self.style.SUCCESS("Configured as PLATFORM_LEDGER_USER_ID."))
        elif configured:
            self.stdout.write(
                self.style.WARNING(
                    f"Env PLATFORM_LEDGER_USER_ID={configured} (different from this user)."
                )
            )
        else:
            self.stdout.write(self.style.WARNING("PLATFORM_LEDGER_USER_ID is unset."))

    def _print_user(self, user, balance) -> None:
        self.stdout.write(f"  id:        {user.id}")
        self.stdout.write(f"  email:     {user.email}")
        self.stdout.write(f"  name:      {user.full_name or '-'}")
        self.stdout.write(f"  active:    {user.is_active}")
        self.stdout.write(f"  currency:  {balance.currency}")
        self.stdout.write(f"  available: {balance.available_cents} cents")
        self.stdout.write(f"  held:      {balance.held_cents} cents")
