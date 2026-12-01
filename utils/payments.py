"""Payment processor client. Dummy for demos; Flutterwave stub ready for live keys."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Literal

from django.conf import settings

from common.runtime import allow_payment_dummy, is_prod, payment_dummy_instant_settle

Kind = Literal["deposit", "withdrawal", "invoice_payout"]

_SUCCESS = {
    "successful",
    "success",
    "completed",
    "charge.completed",
    "transfer.completed",
}
_REJECTED = {
    "failed",
    "failure",
    "declined",
    "rejected",
    "cancelled",
    "canceled",
}


@dataclass
class PaymentResult:
    success: bool
    processor: str
    processor_ref: str
    status: str  # pending | processing | successful | rejected
    message: str = ""
    checkout_url: str = ""
    raw: dict[str, Any] | None = None


@dataclass
class TransferResult:
    success: bool
    processor: str
    processor_ref: str
    status: str
    message: str = ""
    raw: dict[str, Any] | None = None


@dataclass
class WebhookEvent:
    processor_ref: str
    status: str
    kind: Kind | None
    amount_cents: int | None
    currency: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


def _processor() -> str:
    return (settings.PAYMENT_PROCESSOR or "dummy").strip().lower()


def _frontend_return_url(ref: str) -> str:
    base = getattr(settings, "FRONTEND_BASE_URL", "http://localhost:5173").rstrip("/")
    return f"{base}/payments/return?ref={ref}"


def _header(headers: dict[str, str], name: str) -> str:
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted and value:
            return str(value)
    return ""


def _amount_to_cents(data: dict) -> int:
    if data.get("amount_cents") is not None:
        try:
            cents = int(data["amount_cents"])
        except (TypeError, ValueError) as exc:
            raise ValueError("amount_cents is not an integer.") from exc
        if cents <= 0:
            raise ValueError("amount_cents must be positive.")
        return cents
    if data.get("amount") is None:
        raise ValueError("Webhook amount is required.")
    try:
        major = Decimal(str(data["amount"]))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("amount is not a decimal quantity.") from exc
    cents = (major * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if cents <= 0:
        raise ValueError("amount must be positive.")
    return int(cents)


def create_deposit(
    user_id: str,
    amount_cents: int,
    *,
    currency: str | None = None,
    idempotency_key: str | None = None,
    customer_email: str | None = None,
) -> PaymentResult:
    processor = _processor()
    currency = (currency or settings.DEFAULT_CURRENCY or "NGN").upper()
    ref = f"{processor}_dep_{uuid.uuid4().hex[:16]}"

    if processor == "dummy":
        if is_prod() or not allow_payment_dummy():
            return PaymentResult(
                success=False,
                processor=processor,
                processor_ref=ref,
                status="rejected",
                message="Dummy processor is not allowed in this runtime mode.",
            )
        raw: dict[str, Any] = {
            "user_id": user_id,
            "amount_cents": amount_cents,
            "currency": currency,
            "idempotency_key": idempotency_key,
            "customer_email": customer_email,
            "settlement_path": (
                "instant" if payment_dummy_instant_settle() else "checkout_webhook"
            ),
            "simulate_settle_available": not payment_dummy_instant_settle(),
        }
        if payment_dummy_instant_settle():
            return PaymentResult(
                success=True,
                processor=processor,
                processor_ref=ref,
                status="successful",
                message="Dummy deposit succeeded (instant test settle).",
                raw=raw,
            )
        checkout = _frontend_return_url(ref)
        return PaymentResult(
            success=True,
            processor=processor,
            processor_ref=ref,
            status="pending",
            message="Dummy deposit pending signed webhook confirmation.",
            checkout_url=checkout,
            raw=raw,
        )

    if processor == "flutterwave":
        secret = getattr(settings, "FLUTTERWAVE_SECRET_KEY", "") or ""
        checkout = _frontend_return_url(ref)
        raw = {
            "user_id": user_id,
            "amount_cents": amount_cents,
            "currency": currency,
            "idempotency_key": idempotency_key,
            "customer_email": customer_email,
            "stub": not bool(secret),
            "settlement_path": "checkout_webhook",
        }
        if secret:
            raw["note"] = "Use Flutterwave standard payment API with this tx_ref."
        return PaymentResult(
            success=True,
            processor=processor,
            processor_ref=ref,
            status="pending",
            message="Flutterwave deposit intent created.",
            checkout_url=checkout,
            raw=raw,
        )

    return PaymentResult(
        success=True,
        processor=processor,
        processor_ref=ref,
        status="pending",
        message="Deposit intent created.",
        checkout_url=_frontend_return_url(ref),
        raw={"settlement_path": "checkout_webhook"},
    )


def create_withdrawal(
    user_id: str,
    amount_cents: int,
    payout_account_ref: str,
    *,
    currency: str | None = None,
    idempotency_key: str | None = None,
) -> PaymentResult:
    """Create a withdrawal *intent* only. Transfer runs after admin approval."""
    processor = _processor()
    currency = (currency or settings.DEFAULT_CURRENCY or "NGN").upper()
    ref = f"{processor}_wdr_{uuid.uuid4().hex[:16]}"
    return PaymentResult(
        success=True,
        processor=processor,
        processor_ref=ref,
        status="pending",
        message="Withdrawal pending admin approval.",
        raw={
            "user_id": user_id,
            "amount_cents": amount_cents,
            "currency": currency,
            "payout_account_ref": payout_account_ref,
            "idempotency_key": idempotency_key,
        },
    )


def initiate_transfer(
    *,
    processor_ref: str,
    user_id: str,
    amount_cents: int,
    payout_account_ref: str,
    currency: str | None = None,
    narration: str = "",
) -> TransferResult:
    """Send money after admin approval. Dummy settles in test; Flutterwave stays pending without keys."""
    processor = _processor()
    currency = (currency or settings.DEFAULT_CURRENCY or "NGN").upper()
    transfer_ref = f"{processor_ref}_xfer"

    if processor == "dummy":
        if is_prod() or not allow_payment_dummy():
            return TransferResult(
                success=False,
                processor=processor,
                processor_ref=transfer_ref,
                status="rejected",
                message="Dummy processor is not allowed in this runtime mode.",
            )
        return TransferResult(
            success=True,
            processor=processor,
            processor_ref=transfer_ref,
            status="successful",
            message="Dummy transfer settled.",
            raw={
                "user_id": user_id,
                "amount_cents": amount_cents,
                "currency": currency,
                "payout_account_ref": payout_account_ref,
                "narration": narration,
            },
        )

    if processor == "flutterwave":
        secret = getattr(settings, "FLUTTERWAVE_SECRET_KEY", "") or ""
        # Never invent success without a live key — stay pending for webhook/ack.
        return TransferResult(
            success=True,
            processor=processor,
            processor_ref=transfer_ref,
            status="pending",
            message=(
                "Flutterwave transfer submitted."
                if secret
                else "Flutterwave transfer pending (no API key; await webhook or configure keys)."
            ),
            raw={
                "user_id": user_id,
                "amount_cents": amount_cents,
                "currency": currency,
                "payout_account_ref": payout_account_ref,
                "narration": narration,
                "stub": not bool(secret),
            },
        )

    return TransferResult(
        success=False,
        processor=processor,
        processor_ref=transfer_ref,
        status="rejected",
        message=f"Unknown processor: {processor}",
    )


def build_signed_dummy_webhook_body(
    *,
    processor_ref: str,
    amount_cents: int,
    currency: str,
    status: str = "successful",
) -> tuple[bytes, dict[str, str]]:
    """Build a body + headers that pass verify_webhook_signature for the dummy processor."""
    payload = {
        "data": {
            "tx_ref": processor_ref,
            "status": status,
            "amount_cents": amount_cents,
            "currency": currency,
        }
    }
    body = json.dumps(payload, separators=(",", ":")).encode()
    secret = settings.PAYMENT_WEBHOOK_SECRET or ""
    headers = {"x-payment-signature": secret}
    return body, headers


def parse_webhook(headers: dict[str, str], body: bytes) -> WebhookEvent:
    payload = json.loads(body.decode() or "{}")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    status_raw = data.get("status") or payload.get("status") or payload.get("event")
    if not status_raw or not str(status_raw).strip():
        raise ValueError("Webhook status is required.")
    status_norm = str(status_raw).strip().lower()
    if status_norm in _SUCCESS:
        status = "successful"
    elif status_norm in _REJECTED:
        status = "rejected"
    else:
        status = "pending"

    amount_cents: int | None = None
    if status == "successful":
        amount_cents = _amount_to_cents(data)
    elif data.get("amount_cents") is not None or data.get("amount") is not None:
        try:
            amount_cents = _amount_to_cents(data)
        except ValueError:
            amount_cents = None

    ref = (
        data.get("tx_ref")
        or data.get("processor_ref")
        or data.get("reference")
        or data.get("id")
        or payload.get("processor_ref")
        or ""
    )
    if not str(ref).strip():
        raise ValueError("Webhook processor reference is required.")
    kind = data.get("kind") or payload.get("kind")
    currency = data.get("currency") or payload.get("currency")
    if status == "successful" and not currency:
        raise ValueError("Webhook currency is required for successful events.")
    return WebhookEvent(
        processor_ref=str(ref),
        status=status,
        kind=kind,
        amount_cents=amount_cents,
        currency=str(currency).upper() if currency else None,
        raw=payload,
    )


def verify_webhook_signature(headers: dict[str, str], body: bytes) -> bool:
    processor = _processor()
    if processor == "dummy":
        if is_prod() or not allow_payment_dummy():
            return False
        secret = settings.PAYMENT_WEBHOOK_SECRET or ""
        provided = _header(headers, "x-payment-signature")
        if not secret or not provided:
            return False
        return hmac.compare_digest(provided, secret)

    expected = (
        getattr(settings, "FLUTTERWAVE_WEBHOOK_HASH", "")
        or settings.PAYMENT_WEBHOOK_SECRET
        or ""
    )
    if not expected:
        return False
    provided = (
        _header(headers, "verif-hash") or _header(headers, "x-payment-signature")
    )
    if not provided:
        return False
    if hmac.compare_digest(provided, expected):
        return True
    digest = hmac.new(expected.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, provided)
