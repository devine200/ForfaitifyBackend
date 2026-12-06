from django.conf import settings
from django.db import models

from common.models import UUIDModel


class PaymentWebhookDelivery(UUIDModel):
    """Durable webhook event dedupe (AUDIT-032 / AUDIT-005 residual)."""

    event_id = models.CharField(max_length=128, unique=True)
    processor_ref = models.CharField(max_length=255, blank=True, default="")
    received_at = models.DateTimeField(auto_now_add=True)
    # Null until the event is applied to a terminal intent state (allows soft-fail retry).
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-received_at"]


class PayoutMethod(UUIDModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="payout_methods",
    )
    label = models.CharField(max_length=128)
    account_ref = models.CharField(max_length=255)
    bank_code = models.CharField(max_length=32, blank=True)
    account_name = models.CharField(max_length=255, blank=True)
    is_default = models.BooleanField(default=False)

    class Meta:
        ordering = ["-is_default", "-created_at"]


class PaymentIntent(UUIDModel):
    class Kind(models.TextChoices):
        DEPOSIT = "deposit", "Deposit"
        WITHDRAWAL = "withdrawal", "Withdrawal"
        INVOICE_PAYOUT = "invoice_payout", "Invoice payout"
        REPAYMENT = "repayment", "Invoice repayment"
        INVOICE_FUND = "invoice_fund", "Invoice fund"
        BUYER_SETTLEMENT = "buyer_settle", "Buyer settlement"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PROCESSING = "processing", "Processing"
        SUCCESSFUL = "successful", "Successful"
        REJECTED = "rejected", "Rejected"
        EXPIRED = "expired", "Expired"

    class AdminDecision(models.TextChoices):
        APPROVE = "approve", "Approve"
        REJECT = "reject", "Reject"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="payment_intents",
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    amount_cents = models.BigIntegerField()
    currency = models.CharField(max_length=3, default="NGN")
    invoice = models.ForeignKey(
        "invoices.Invoice",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="payment_intents",
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    processor = models.CharField(max_length=64, default="dummy")
    processor_ref = models.CharField(max_length=255, blank=True, db_index=True)
    payout_method = models.ForeignKey(
        PayoutMethod,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="intents",
    )
    requires_admin_review = models.BooleanField(default=False)
    admin_decision = models.CharField(
        max_length=16,
        choices=AdminDecision.choices,
        blank=True,
    )
    idempotency_key = models.CharField(max_length=128, unique=True, null=True, blank=True)
    settled_at = models.DateTimeField(null=True, blank=True)
    # AUDIT-016: checkout/hold lifetime; beat expires stale PENDING rows.
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    meta = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # AUDIT-019: non-blank processor refs must be unique.
            models.UniqueConstraint(
                fields=["processor_ref"],
                condition=~models.Q(processor_ref=""),
                name="paymentintent_processor_ref_unique_nonblank",
            ),
            # AUDIT-007/008: at most one open repayment / buyer settlement per invoice.
            models.UniqueConstraint(
                fields=["invoice"],
                condition=models.Q(
                    kind="repayment",
                    status__in=["pending", "processing"],
                )
                & ~models.Q(invoice=None),
                name="one_open_repayment_per_invoice",
            ),
            models.UniqueConstraint(
                fields=["invoice"],
                condition=models.Q(
                    kind="buyer_settle",
                    status__in=["pending", "processing"],
                )
                & ~models.Q(invoice=None),
                name="one_open_buyer_settle_per_invoice",
            ),
        ]
