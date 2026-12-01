"""Celery tasks for payment intent lifetime (AUDIT-016)."""

from __future__ import annotations

from celery import shared_task
from django.db import transaction
from django.utils import timezone

from notifications.emit import emit
from notifications.formatting import format_usd
from notifications.keys import key
from payments.expiry import HOLD_KINDS, warn_lead_timedelta
from payments.models import PaymentIntent


def _portal_for_user(user) -> str:
    if getattr(user, "has_investor", False) and not getattr(user, "has_merchant", False):
        return "investor"
    return "merchant"


def _intent_href(intent: PaymentIntent) -> str:
    portal = _portal_for_user(intent.user)
    if intent.invoice_id:
        if intent.kind == PaymentIntent.Kind.INVOICE_FUND:
            return f"/investor/invoices/{intent.invoice_id}"
        return f"/merchant/invoices/{intent.invoice_id}"
    return f"/{portal}/balance"


def _warn_intent(intent: PaymentIntent) -> None:
    meta = dict(intent.meta or {})
    if meta.get("expiry_warned_at"):
        return
    portal = _portal_for_user(intent.user)
    kind_label = intent.get_kind_display()
    emit(
        event_type="payment.intent.expiry_warning",
        user=intent.user,
        notify_admins=intent.kind in HOLD_KINDS,
        role_scope=portal,
        notification={
            "category": "deposits",
            "kind": "warn",
            "title": f"{kind_label} expires soon",
            "body": (
                f"{format_usd(intent.amount_cents)} will expire if not completed. "
                "Finish checkout or cancel and retry."
            ),
            "href": _intent_href(intent),
        },
        invalidate=[key("balance"), key("notifications"), key("adminLedger")],
        email=False,
        idempotency_key=f"payment.intent.expiry_warning:{intent.id}",
    )
    meta["expiry_warned_at"] = timezone.now().isoformat()
    intent.meta = meta
    intent.save(update_fields=["meta", "updated_at"])


def _expire_intent(intent: PaymentIntent) -> None:
    from balances.services import reject_hold_for_intent

    if intent.status not in (
        PaymentIntent.Status.PENDING,
        PaymentIntent.Status.PROCESSING,
    ):
        return

    if intent.kind in HOLD_KINDS:
        try:
            reject_hold_for_intent(intent)
        except Exception:
            # No matching hold — still expire the intent.
            pass
        if intent.kind == PaymentIntent.Kind.INVOICE_PAYOUT and intent.invoice_id:
            from invoices.services import mark_invoice_payout_failed

            mark_invoice_payout_failed(intent.invoice)

    intent.status = PaymentIntent.Status.EXPIRED
    intent.save(update_fields=["status", "updated_at"])

    portal = _portal_for_user(intent.user)
    kind_label = intent.get_kind_display()
    emit(
        event_type="payment.intent.expired",
        user=intent.user,
        notify_admins=intent.kind in HOLD_KINDS,
        role_scope=portal,
        notification={
            "category": "deposits",
            "kind": "alert",
            "title": f"{kind_label} expired",
            "body": (
                f"{format_usd(intent.amount_cents)} was marked expired. "
                + (
                    "Held funds were returned to your balance."
                    if intent.kind in HOLD_KINDS
                    else "Start a new checkout if you still want to pay."
                )
            ),
            "urgent": True,
            "href": _intent_href(intent),
        },
        invalidate=[key("balance"), key("balanceTx"), key("notifications"), key("adminLedger")],
        email="money" if intent.kind in HOLD_KINDS else False,
        idempotency_key=f"payment.intent.expired:{intent.id}",
        email_context={
            "amount_cents": intent.amount_cents,
            "kind": intent.kind,
        },
    )


@shared_task(ignore_result=True)
def expire_payment_intents():
    """Warn approaching expiry, then expire stale PENDING/PROCESSING intents."""
    now = timezone.now()
    warned = 0
    expired = 0

    open_statuses = [PaymentIntent.Status.PENDING, PaymentIntent.Status.PROCESSING]
    candidates = (
        PaymentIntent.objects.filter(status__in=open_statuses, expires_at__isnull=False)
        .select_related("user", "invoice")
        .order_by("expires_at")
    )

    for intent in candidates.iterator():
        with transaction.atomic():
            locked = PaymentIntent.objects.select_for_update().select_related("user", "invoice").get(
                pk=intent.pk
            )
            if locked.status not in open_statuses:
                continue
            if not locked.expires_at:
                continue

            if locked.expires_at <= now:
                _expire_intent(locked)
                expired += 1
                continue

            lead = warn_lead_timedelta(locked.kind)
            if locked.expires_at - lead <= now:
                before = (locked.meta or {}).get("expiry_warned_at")
                _warn_intent(locked)
                if not before:
                    warned += 1

    return {"warned": warned, "expired": expired}
