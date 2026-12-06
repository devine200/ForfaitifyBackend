"""Celery tasks for payment intent lifetime (AUDIT-016 / residual AUDIT-002/003/009/017/029)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

import httpx
from celery import shared_task
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from common.beat import run_with_beat_lock
from notifications.emit import emit
from notifications.formatting import format_usd
from notifications.keys import key
from payments.expiry import HOLD_KINDS, warn_lead_timedelta
from payments.models import PaymentIntent

logger = logging.getLogger(__name__)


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


def _is_approved_processing_payout(intent: PaymentIntent) -> bool:
    return (
        intent.status == PaymentIntent.Status.PROCESSING
        and intent.admin_decision == PaymentIntent.AdminDecision.APPROVE
        and intent.kind
        in (PaymentIntent.Kind.WITHDRAWAL, PaymentIntent.Kind.INVOICE_PAYOUT)
    )


def _expire_intent(intent: PaymentIntent) -> None:
    from balances.services import reject_hold_for_intent

    if intent.status not in (
        PaymentIntent.Status.PENDING,
        PaymentIntent.Status.PROCESSING,
    ):
        return
    if _is_approved_processing_payout(intent):
        return

    if intent.kind in HOLD_KINDS:
        try:
            reject_hold_for_intent(intent)
        except Exception as exc:
            # AUDIT-020: do not mark EXPIRED while hold may still be active.
            logger.exception("expire unhold failed for %s: %s", intent.id, exc)
            meta = dict(intent.meta or {})
            meta["expire_unhold_error"] = str(exc)[:500]
            intent.meta = meta
            intent.save(update_fields=["meta", "updated_at"])
            return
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


def _settle_approved_payout(intent: PaymentIntent) -> None:
    from balances.services import release_hold_for_intent
    from invoices.services import mark_invoice_payout_settled
    from payments.views import _emit_withdrawal_decided

    if intent.status == PaymentIntent.Status.SUCCESSFUL:
        return
    intent.status = PaymentIntent.Status.SUCCESSFUL
    intent.settled_at = timezone.now()
    intent.save(update_fields=["status", "settled_at", "updated_at"])
    release_hold_for_intent(intent)
    if intent.kind == PaymentIntent.Kind.INVOICE_PAYOUT and intent.invoice_id:
        mark_invoice_payout_settled(intent.invoice)
    _emit_withdrawal_decided(intent.user, intent, approved=True)


def _reject_approved_payout(intent: PaymentIntent) -> None:
    from balances.services import reject_hold_for_intent
    from invoices.services import mark_invoice_payout_failed
    from payments.views import _emit_withdrawal_decided

    if intent.status == PaymentIntent.Status.REJECTED:
        return
    intent.status = PaymentIntent.Status.REJECTED
    intent.admin_decision = PaymentIntent.AdminDecision.REJECT
    intent.save(update_fields=["status", "admin_decision", "updated_at"])
    reject_hold_for_intent(intent)
    if intent.kind == PaymentIntent.Kind.INVOICE_PAYOUT and intent.invoice_id:
        mark_invoice_payout_failed(intent.invoice)
    _emit_withdrawal_decided(intent.user, intent, approved=False)


def _map_transfer_status(raw: str) -> str:
    from utils.payments import _REJECTED, _SUCCESS

    status = (raw or "").lower()
    if status in _SUCCESS:
        return "successful"
    if status in _REJECTED:
        return "rejected"
    return "pending"


def _stuck_since(meta: dict, now) -> datetime:
    """AUDIT-009: stable age clock — do not use updated_at (refreshed on every reconcile)."""
    raw = meta.get("reconcile_first_stuck_at")
    if raw:
        parsed = parse_datetime(str(raw))
        if parsed is not None:
            if timezone.is_naive(parsed):
                parsed = timezone.make_aware(parsed, dt_timezone.utc)
            return parsed
    return now


def _save_reconcile_meta(locked: PaymentIntent, meta: dict) -> None:
    """Persist reconcile meta without resetting the dead-letter age clock via updated_at."""
    locked.meta = meta
    # Keep updated_at untouched so stale selection / age are stable.
    PaymentIntent.objects.filter(pk=locked.pk).update(meta=meta)


@shared_task(ignore_result=False, soft_time_limit=240, time_limit=300)
def expire_payment_intents():
    """Warn approaching expiry, then expire stale PENDING/PROCESSING intents."""

    def _run():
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
                locked = (
                    PaymentIntent.objects.select_for_update(of=("self",))
                    .select_related("user", "invoice")
                    .get(pk=intent.pk)
                )
                if locked.status not in open_statuses:
                    continue
                if not locked.expires_at:
                    continue
                if _is_approved_processing_payout(locked):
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

    return run_with_beat_lock("expire_payment_intents", _run, timeout=300)


@shared_task(
    bind=True,
    ignore_result=False,
    soft_time_limit=240,
    time_limit=300,
    autoretry_for=(
        httpx.TransportError,
        httpx.TimeoutException,
        ConnectionError,
        TimeoutError,
        OSError,
    ),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=10,
)
def reconcile_processing_payouts(self=None):
    """
    AUDIT-002/003/009/017: verify stale admin-approved PROCESSING payouts.
    Never auto-unholds without confirmed failure. Transport errors retry via Celery.
    """

    def _run():
        from utils import payments as payment_util

        now = timezone.now()
        stale_before = now - timedelta(minutes=5)
        qs = (
            PaymentIntent.objects.filter(
                status=PaymentIntent.Status.PROCESSING,
                admin_decision=PaymentIntent.AdminDecision.APPROVE,
                kind__in=[PaymentIntent.Kind.WITHDRAWAL, PaymentIntent.Kind.INVOICE_PAYOUT],
            )
            .filter(updated_at__lte=stale_before)
            .select_related("user", "invoice")
            .order_by("updated_at")
        )

        settled = 0
        rejected = 0
        unknown = 0
        transport_error: Exception | None = None

        for intent in qs.iterator():
            with transaction.atomic():
                locked = (
                    PaymentIntent.objects.select_for_update(of=("self",))
                    .select_related("user", "invoice")
                    .get(pk=intent.pk)
                )
                if not _is_approved_processing_payout(locked):
                    continue

                transfer_ref = str((locked.meta or {}).get("transfer_ref") or "").strip()
                if not transfer_ref:
                    meta = dict(locked.meta or {})
                    meta["reconcile_alert"] = "missing_transfer_ref"
                    meta["reconcile_alert_at"] = now.isoformat()
                    if not meta.get("reconcile_first_stuck_at"):
                        meta["reconcile_first_stuck_at"] = now.isoformat()
                    _save_reconcile_meta(locked, meta)
                    unknown += 1
                    logger.warning("Payout %s missing transfer_ref during reconcile", locked.id)
                    continue

                if locked.processor == "dummy":
                    continue

                if locked.processor != "flutterwave":
                    continue

                try:
                    verified = payment_util.verify_flutterwave_transfer(
                        transfer_ref,
                        amount_cents=locked.amount_cents,
                        currency=locked.currency,
                    )
                except (httpx.TransportError, httpx.TimeoutException, ConnectionError, TimeoutError, OSError) as exc:
                    meta = dict(locked.meta or {})
                    meta["reconcile_last_error"] = str(exc)[:500]
                    meta["reconcile_alert_at"] = now.isoformat()
                    if not meta.get("reconcile_first_stuck_at"):
                        meta["reconcile_first_stuck_at"] = now.isoformat()
                    _save_reconcile_meta(locked, meta)
                    transport_error = exc
                    unknown += 1
                    logger.warning("Transfer verify transport failed for %s: %s", locked.id, exc)
                    continue
                except Exception as exc:  # noqa: BLE001 — business/parse errors stay local
                    meta = dict(locked.meta or {})
                    meta["reconcile_last_error"] = str(exc)[:500]
                    meta["reconcile_alert_at"] = now.isoformat()
                    if not meta.get("reconcile_first_stuck_at"):
                        meta["reconcile_first_stuck_at"] = now.isoformat()
                    _save_reconcile_meta(locked, meta)
                    unknown += 1
                    logger.warning("Transfer verify failed for %s: %s", locked.id, exc)
                    continue

                mapped = _map_transfer_status(str(verified.get("status") or ""))
                meta = dict(locked.meta or {})
                meta["reconcile_verify"] = verified
                if not meta.get("reconcile_first_stuck_at"):
                    meta["reconcile_first_stuck_at"] = now.isoformat()

                if meta.get("dead_letter") or meta.get("needs_manual"):
                    _save_reconcile_meta(locked, meta)
                    unknown += 1
                    continue

                if mapped == "successful":
                    locked.meta = meta
                    locked.save(update_fields=["meta", "updated_at"])
                    _settle_approved_payout(locked)
                    settled += 1
                elif mapped == "rejected":
                    locked.meta = meta
                    locked.save(update_fields=["meta", "updated_at"])
                    _reject_approved_payout(locked)
                    rejected += 1
                else:
                    unknown_count = int(meta.get("reconcile_unknown_count") or 0) + 1
                    meta["reconcile_unknown_count"] = unknown_count
                    stuck_since = _stuck_since(meta, now)
                    age = now - stuck_since
                    dead = (
                        bool(meta.get("dead_letter"))
                        or unknown_count >= 20
                        or age >= timedelta(days=7)
                    )
                    if dead:
                        meta["dead_letter"] = True
                        meta["needs_manual"] = True
                        emit(
                            event_type="payment.payout.deadletter",
                            user=locked.user,
                            notify_admins=True,
                            role_scope="admin",
                            notification={
                                "category": "deposits",
                                "kind": "alert",
                                "title": "Payout dead-letter — manual reconcile required",
                                "body": (
                                    f"{format_usd(locked.amount_cents)} still PROCESSING "
                                    f"({transfer_ref}). Hold intact."
                                ),
                                "urgent": True,
                                "href": "/admin/balance",
                            },
                            invalidate=[key("adminLedger"), key("notifications")],
                            email=False,
                            idempotency_key=(
                                f"payment.payout.deadletter:{locked.id}:{now.date().isoformat()}"
                            ),
                        )
                    elif locked.expires_at and locked.expires_at <= now:
                        emit(
                            event_type="payment.payout.stale",
                            user=locked.user,
                            notify_admins=True,
                            role_scope="admin",
                            notification={
                                "category": "deposits",
                                "kind": "warn",
                                "title": "Stale payout needs review",
                                "body": (
                                    f"{format_usd(locked.amount_cents)} transfer still pending "
                                    f"at processor ({transfer_ref})."
                                ),
                                "urgent": True,
                                "href": "/admin/balance",
                            },
                            invalidate=[key("adminLedger"), key("notifications")],
                            email=False,
                            idempotency_key=(
                                f"payment.payout.stale:{locked.id}:{now.date().isoformat()}"
                            ),
                        )
                    _save_reconcile_meta(locked, meta)
                    unknown += 1

        result = {"settled": settled, "rejected": rejected, "unknown": unknown}
        if transport_error is not None:
            # AUDIT-017: re-raise so Celery autoretry kicks in after persisting meta.
            raise transport_error
        return result

    outcome = run_with_beat_lock("reconcile_processing_payouts", _run, timeout=300)
    if isinstance(outcome, dict) and outcome.get("skipped"):
        return outcome
    return outcome
