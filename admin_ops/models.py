from django.conf import settings
from django.db import models

from common.models import UUIDModel


# Capability keys used by HasAdminCapability and Settings UI.
ALL_ADMIN_CAPABILITIES = (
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
)

ROLE_CAPABILITIES = {
    "super_admin": list(ALL_ADMIN_CAPABILITIES),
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


class AdminRole(UUIDModel):
    slug = models.SlugField(max_length=64, unique=True)
    name = models.CharField(max_length=128)
    description = models.TextField(blank=True, default="")
    capabilities = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class AdminMembership(UUIDModel):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="admin_membership",
    )
    role = models.ForeignKey(AdminRole, on_delete=models.PROTECT, related_name="memberships")
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="admin_memberships_invited",
    )
    disabled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def is_active(self) -> bool:
        return self.disabled_at is None

    def capability_set(self) -> set[str]:
        if not self.is_active:
            return set()
        caps = self.role.capabilities or []
        if self.role.slug == "super_admin":
            return set(ALL_ADMIN_CAPABILITIES)
        return set(caps)


class PlatformFees(UUIDModel):
    platform_fee_bps = models.PositiveIntegerField(default=250)
    withdrawal_fee_bps = models.PositiveIntegerField(default=350)
    lateness_fee_bps = models.PositiveIntegerField(default=1050)
    # Max share of invoice face (total_amount) that may be financed.
    max_funding_pct = models.PositiveIntegerField(default=80)
    effective_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-effective_at"]
        verbose_name_plural = "platform fees"


class PaymentGatewayConfig(UUIDModel):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        INACTIVE = "inactive", "Inactive"

    name = models.CharField(max_length=128)
    detail = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.INACTIVE)
    is_primary = models.BooleanField(default=False)

    class Meta:
        ordering = ["-is_primary", "name"]


class AdminInvite(UUIDModel):
    class Status(models.TextChoices):
        INVITED = "invited", "Invited"
        ACCEPTED = "accepted", "Accepted"
        DISABLED = "disabled", "Disabled"

    email = models.EmailField()
    full_name = models.CharField(max_length=255, blank=True)
    role = models.ForeignKey(
        AdminRole,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="invites",
    )
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="admin_invites_sent",
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.INVITED)
    token = models.CharField(max_length=64, unique=True)

    class Meta:
        ordering = ["-created_at"]
