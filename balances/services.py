from __future__ import annotations

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from balances.models import Balance, BalanceTransaction


def get_or_create_balance(user) -> Balance:
    balance, _ = Balance.objects.get_or_create(
        user=user,
        defaults={"currency": getattr(settings, "DEFAULT_CURRENCY", "NGN")},
    )
    return balance


@transaction.atomic
def credit_available(
    user,
    amount_cents: int,
    *,
    tx_type: str,
    destination_label: str = "",
    invoice=None,
    pool=None,
    payment_intent=None,
    idempotency_key: str | None = None,
    status: str = BalanceTransaction.Status.SUCCESSFUL,
) -> BalanceTransaction:
    if amount_cents <= 0:
        raise ValidationError("amount_cents must be positive.")
    if idempotency_key:
        existing = BalanceTransaction.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            return existing

    # Nested atomic so IntegrityError rolls back the credit without poisoning the outer txn.
    try:
        with transaction.atomic():
            balance = Balance.objects.select_for_update().get(pk=get_or_create_balance(user).pk)
            if status == BalanceTransaction.Status.SUCCESSFUL:
                balance.available_cents += amount_cents
                balance.save(update_fields=["available_cents", "updated_at"])
            return BalanceTransaction.objects.create(
                balance=balance,
                type=tx_type,
                status=status,
                amount_cents=amount_cents,
                destination_label=destination_label,
                invoice=invoice,
                pool=pool,
                payment_intent=payment_intent,
                idempotency_key=idempotency_key,
            )
    except IntegrityError:
        # AUDIT-025: concurrent loser — savepoint rolled back; return the winner's row.
        if idempotency_key:
            existing = BalanceTransaction.objects.filter(idempotency_key=idempotency_key).first()
            if existing:
                return existing
        raise


@transaction.atomic
def debit_available(
    user,
    amount_cents: int,
    *,
    tx_type: str,
    destination_label: str = "",
    invoice=None,
    pool=None,
    payment_intent=None,
    idempotency_key: str | None = None,
    hold: bool = False,
    ceiling_cents: int | None = None,
) -> BalanceTransaction:
    if amount_cents <= 0:
        raise ValidationError("amount_cents must be positive.")
    if idempotency_key:
        existing = BalanceTransaction.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            return existing

    # AUDIT-007 residual: nested savepoint so IntegrityError does not poison outer txn.
    try:
        with transaction.atomic():
            balance = Balance.objects.select_for_update().get(pk=get_or_create_balance(user).pk)
            if balance.available_cents < amount_cents:
                raise ValidationError("Insufficient available balance.")
            # AUDIT-029: optional ceiling from the same locked unrestricted computation.
            if ceiling_cents is not None and amount_cents > ceiling_cents:
                raise ValidationError("Insufficient withdrawable balance.")

            balance.available_cents -= amount_cents
            if hold:
                balance.held_cents += amount_cents
            balance.save(update_fields=["available_cents", "held_cents", "updated_at"])
            return BalanceTransaction.objects.create(
                balance=balance,
                type=tx_type,
                status=BalanceTransaction.Status.SUCCESSFUL
                if not hold
                else BalanceTransaction.Status.PENDING,
                amount_cents=amount_cents,
                destination_label=destination_label,
                invoice=invoice,
                pool=pool,
                payment_intent=payment_intent,
                idempotency_key=idempotency_key,
            )
    except IntegrityError:
        if idempotency_key:
            existing = BalanceTransaction.objects.filter(idempotency_key=idempotency_key).first()
            if existing:
                return existing
        raise


def _pending_hold_tx(*, payment_intent, amount_cents: int) -> BalanceTransaction:
    tx = (
        BalanceTransaction.objects.select_for_update()
        .filter(
            payment_intent=payment_intent,
            status=BalanceTransaction.Status.PENDING,
            amount_cents=amount_cents,
        )
        .order_by("created_at")
        .first()
    )
    if not tx:
        raise ValidationError("No matching held funds for this payment.")
    return tx


@transaction.atomic
def release_hold_for_intent(payment_intent) -> BalanceTransaction:
    """Finalize a hold after a successful payout/transfer (funds leave the platform)."""
    tx = _pending_hold_tx(payment_intent=payment_intent, amount_cents=payment_intent.amount_cents)
    balance = Balance.objects.select_for_update().get(pk=tx.balance_id)
    if balance.held_cents < tx.amount_cents:
        raise ValidationError("Held balance is lower than the pending hold.")
    balance.held_cents -= tx.amount_cents
    balance.save(update_fields=["held_cents", "updated_at"])
    tx.status = BalanceTransaction.Status.SUCCESSFUL
    tx.save(update_fields=["status", "updated_at"])
    return tx


def _fee_idempotency_key_for_intent(payment_intent) -> str | None:
    from payments.models import PaymentIntent

    kind = getattr(payment_intent, "kind", None)
    if kind == PaymentIntent.Kind.WITHDRAWAL:
        return f"wdr-fee-{payment_intent.id}"
    if kind == PaymentIntent.Kind.INVOICE_PAYOUT:
        return f"inv-withdraw-fee-{payment_intent.id}"
    return None


def refund_fee_for_intent(payment_intent) -> BalanceTransaction | None:
    """Return a previously debited payout fee when the hold is rejected/expired."""
    fee_key = _fee_idempotency_key_for_intent(payment_intent)
    if not fee_key:
        return None
    refund_key = f"{fee_key}-refund"
    existing = BalanceTransaction.objects.filter(idempotency_key=refund_key).first()
    if existing:
        return existing
    fee_tx = BalanceTransaction.objects.filter(
        idempotency_key=fee_key,
        type=BalanceTransaction.Type.FEE,
        status=BalanceTransaction.Status.SUCCESSFUL,
    ).first()
    if not fee_tx or fee_tx.amount_cents <= 0:
        return None
    return credit_available(
        payment_intent.user,
        fee_tx.amount_cents,
        tx_type=BalanceTransaction.Type.FEE_REFUND,
        destination_label="Fee refund · cancelled payout",
        invoice=getattr(payment_intent, "invoice", None),
        payment_intent=payment_intent,
        idempotency_key=refund_key,
    )


@transaction.atomic
def reject_hold_for_intent(payment_intent) -> BalanceTransaction:
    """Return held funds to available after a rejected/failed payout."""
    tx = _pending_hold_tx(payment_intent=payment_intent, amount_cents=payment_intent.amount_cents)
    balance = Balance.objects.select_for_update().get(pk=tx.balance_id)
    if balance.held_cents < tx.amount_cents:
        raise ValidationError("Held balance is lower than the pending hold.")
    balance.held_cents -= tx.amount_cents
    balance.available_cents += tx.amount_cents
    balance.save(update_fields=["held_cents", "available_cents", "updated_at"])
    tx.status = BalanceTransaction.Status.REJECTED
    tx.save(update_fields=["status", "updated_at"])
    refund_fee_for_intent(payment_intent)
    return tx


# Back-compat wrappers used by older call sites / seeds.
@transaction.atomic
def release_hold_to_settled(user, amount_cents: int, *, payment_intent=None):
    if payment_intent is not None:
        return release_hold_for_intent(payment_intent)
    balance = Balance.objects.select_for_update().get(pk=get_or_create_balance(user).pk)
    if balance.held_cents < amount_cents:
        raise ValidationError("Held balance is lower than the release amount.")
    balance.held_cents -= amount_cents
    balance.save(update_fields=["held_cents", "updated_at"])
    return balance


@transaction.atomic
def reject_hold(user, amount_cents: int, *, payment_intent=None):
    if payment_intent is not None:
        return reject_hold_for_intent(payment_intent)
    balance = Balance.objects.select_for_update().get(pk=get_or_create_balance(user).pk)
    if balance.held_cents < amount_cents:
        raise ValidationError("Held balance is lower than the reject amount.")
    balance.held_cents -= amount_cents
    balance.available_cents += amount_cents
    balance.save(update_fields=["held_cents", "available_cents", "updated_at"])
    return balance


def try_auto_repay_after_credit(user) -> list:
    """Best-effort: apply available balance to open invoice debts (imported lazily)."""
    from invoices.services import auto_repay_user_invoices

    return auto_repay_user_invoices(user)


@transaction.atomic
def record_fee(
    user,
    amount_cents: int,
    *,
    destination_label: str = "Platform fee",
    invoice=None,
    pool=None,
    payment_intent=None,
    idempotency_key: str | None = None,
    debit: bool = False,
    ceiling_cents: int | None = None,
) -> BalanceTransaction | None:
    """
    Record a successful FEE ledger entry.
    When debit=True, also remove funds from available (e.g. withdrawal fee).
    When debit=False, ledger-only (e.g. protocol share already withheld from a split).
    """
    if amount_cents <= 0:
        return None
    if idempotency_key:
        existing = (
            BalanceTransaction.objects.select_for_update()
            .filter(idempotency_key=idempotency_key)
            .first()
        )
        if existing:
            return existing
    # AUDIT-007 residual: nested savepoint mirrors credit_available.
    try:
        with transaction.atomic():
            balance = Balance.objects.select_for_update().get(pk=get_or_create_balance(user).pk)
            if debit:
                if balance.available_cents < amount_cents:
                    raise ValidationError("Insufficient available balance for fee.")
                if ceiling_cents is not None and amount_cents > ceiling_cents:
                    raise ValidationError("Insufficient withdrawable balance for fee.")
                balance.available_cents -= amount_cents
                balance.save(update_fields=["available_cents", "updated_at"])
            return BalanceTransaction.objects.create(
                balance=balance,
                type=BalanceTransaction.Type.FEE,
                status=BalanceTransaction.Status.SUCCESSFUL,
                amount_cents=amount_cents,
                destination_label=destination_label,
                invoice=invoice,
                pool=pool,
                payment_intent=payment_intent,
                idempotency_key=idempotency_key,
            )
    except IntegrityError:
        if not idempotency_key:
            raise
        return BalanceTransaction.objects.filter(idempotency_key=idempotency_key).first()


def invoice_funding_remaining_cents(invoice) -> int:
    """Funded credits for an invoice minus successful/pending withdrawals tagged to it."""
    from django.db.models import Sum

    funded = (
        BalanceTransaction.objects.filter(
            invoice_id=invoice.id,
            type=BalanceTransaction.Type.FUNDING,
            status=BalanceTransaction.Status.SUCCESSFUL,
        ).aggregate(s=Sum("amount_cents"))["s"]
        or 0
    )
    withdrawn = (
        BalanceTransaction.objects.filter(
            invoice_id=invoice.id,
            type=BalanceTransaction.Type.WITHDRAWAL,
            status__in=[
                BalanceTransaction.Status.SUCCESSFUL,
                BalanceTransaction.Status.PENDING,
                BalanceTransaction.Status.PROCESSING,
            ],
        ).aggregate(s=Sum("amount_cents"))["s"]
        or 0
    )
    return max(0, funded - withdrawn)


@transaction.atomic
def merchant_unrestricted_available_cents(user) -> int:
    """Available balance excluding unretracted invoice funding credits.

    AUDIT-029: lock the balance row so this figure can be paired with debit_available
    in the same transaction. Only invoices still awaiting bank payout lock funding.
    """
    from django.db.models import Sum

    from invoices.models import Invoice

    balance = Balance.objects.select_for_update().get(pk=get_or_create_balance(user).pk)
    locked = 0
    invoice_ids = Invoice.objects.filter(
        merchant__user=user,
        payout_status__in=[
            Invoice.PayoutStatus.READY,
            Invoice.PayoutStatus.PENDING,
        ],
    ).values_list("id", flat=True)
    for inv_id in invoice_ids:
        funded = (
            BalanceTransaction.objects.filter(
                invoice_id=inv_id,
                type=BalanceTransaction.Type.FUNDING,
                status=BalanceTransaction.Status.SUCCESSFUL,
            ).aggregate(s=Sum("amount_cents"))["s"]
            or 0
        )
        withdrawn = (
            BalanceTransaction.objects.filter(
                invoice_id=inv_id,
                type=BalanceTransaction.Type.WITHDRAWAL,
                status__in=[
                    BalanceTransaction.Status.SUCCESSFUL,
                    BalanceTransaction.Status.PENDING,
                    BalanceTransaction.Status.PROCESSING,
                ],
            ).aggregate(s=Sum("amount_cents"))["s"]
            or 0
        )
        locked += max(0, funded - withdrawn)
    return max(0, balance.available_cents - locked)
