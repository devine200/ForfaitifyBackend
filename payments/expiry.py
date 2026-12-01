"""PaymentIntent lifetime helpers (AUDIT-016)."""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from payments.models import PaymentIntent

HOLD_KINDS = {
    PaymentIntent.Kind.WITHDRAWAL,
    PaymentIntent.Kind.INVOICE_PAYOUT,
}

CHECKOUT_KINDS = {
    PaymentIntent.Kind.DEPOSIT,
    PaymentIntent.Kind.REPAYMENT,
    PaymentIntent.Kind.BUYER_SETTLEMENT,
    PaymentIntent.Kind.INVOICE_FUND,
}


def intent_expiry_at(kind: str):
    """2h for checkout kinds; 24h for withdrawal / invoice payout holds."""
    hours = 24 if kind in HOLD_KINDS else 2
    return timezone.now() + timedelta(hours=hours)


def warn_lead_timedelta(kind: str) -> timedelta:
    """Warn halfway on 2h checkouts; T−4h on 24h holds."""
    if kind in HOLD_KINDS:
        return timedelta(hours=4)
    return timedelta(hours=1)


def is_expired(intent: PaymentIntent, *, now=None) -> bool:
    now = now or timezone.now()
    if intent.status == PaymentIntent.Status.EXPIRED:
        return True
    if not intent.expires_at:
        return False
    return intent.expires_at <= now and intent.status in (
        PaymentIntent.Status.PENDING,
        PaymentIntent.Status.PROCESSING,
    )
