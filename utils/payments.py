"""Payment processor client. Dummy for demos; live Flutterwave when configured."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Literal

import httpx
from django.conf import settings

from common.runtime import allow_payment_dummy, is_prod, payment_dummy_instant_settle

logger = logging.getLogger(__name__)

Kind = Literal["deposit", "withdrawal", "invoice_payout"]

# AUDIT-010: terminal payment statuses only — never event-type names.
_SUCCESS = {
    "successful",
    "success",
    "completed",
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


_KNOWN_PROCESSORS = frozenset({"dummy", "flutterwave"})


def _processor() -> str:
    return (settings.PAYMENT_PROCESSOR or "dummy").strip().lower()


def _deterministic_ref(
    prefix: str,
    *,
    idempotency_key: str | None,
    user_id: str | None = None,
    amount_cents: int | None = None,
    kind: str | None = None,
) -> str:
    """
    AUDIT-021: stable tx_ref from idempotency key + payload material.
    Same key with a different amount/user must not collide at the PSP.
    """
    if idempotency_key:
        material = (
            f"{idempotency_key}|{user_id or ''}|"
            f"{int(amount_cents) if amount_cents is not None else ''}|"
            f"{kind or ''}"
        )
        digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:20]
        return f"{prefix}_{digest}"
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _frontend_return_url(ref: str) -> str:
    base = getattr(settings, "FRONTEND_BASE_URL", "http://localhost:5173").rstrip("/")
    return f"{base}/payments/return?ref={ref}"


def _fw_secret() -> str:
    return (getattr(settings, "FLUTTERWAVE_SECRET_KEY", "") or "").strip()


def _fw_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {_fw_secret()}",
        "Content-Type": "application/json",
    }


def _fw_base() -> str:
    return (getattr(settings, "FLUTTERWAVE_BASE_URL", "https://api.flutterwave.com/v3") or "").rstrip(
        "/"
    )


def verify_flutterwave_transaction(tx_ref: str) -> dict[str, Any]:
    """AUDIT-003: verify-before-credit against Flutterwave by tx_ref."""
    if not _fw_secret():
        raise RuntimeError("FLUTTERWAVE_SECRET_KEY is required to verify transactions.")
    resp = httpx.get(
        f"{_fw_base()}/transactions/verify_by_reference",
        params={"tx_ref": tx_ref},
        headers=_fw_headers(),
        timeout=30.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise RuntimeError("Flutterwave verify returned no data.")
    return data


def verify_flutterwave_transfer(
    reference: str,
    *,
    amount_cents: int | None = None,
    currency: str | None = None,
) -> dict[str, Any]:
    """AUDIT-004: verify transfer by reference; optionally enforce amount/currency match."""
    if not _fw_secret():
        raise RuntimeError("FLUTTERWAVE_SECRET_KEY is required to verify transfers.")
    resp = httpx.get(
        f"{_fw_base()}/transfers",
        params={"reference": reference},
        headers=_fw_headers(),
        timeout=30.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    rows = data if isinstance(data, list) else ([data] if isinstance(data, dict) else [])
    match = next(
        (r for r in rows if isinstance(r, dict) and str(r.get("reference") or "") == reference),
        None,
    )
    if match is None:
        raise RuntimeError("no transfer with that reference")
    if currency is not None:
        got_cur = str(match.get("currency") or "").upper()
        if got_cur and got_cur != str(currency).upper():
            raise RuntimeError("transfer currency mismatch")
    if amount_cents is not None:
        got = _amount_to_cents(match)
        if got is None or int(got) != int(amount_cents):
            raise RuntimeError("transfer amount mismatch")
    return match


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
    ref = _deterministic_ref(
        f"{processor}_dep",
        idempotency_key=idempotency_key,
        user_id=str(user_id),
        amount_cents=amount_cents,
        kind="deposit",
    )

    if processor not in _KNOWN_PROCESSORS:
        return PaymentResult(
            success=False,
            processor=processor,
            processor_ref=ref,
            status="rejected",
            message=f"Unknown PAYMENT_PROCESSOR: {processor}",
        )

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
        secret = _fw_secret()
        if not secret:
            return PaymentResult(
                success=False,
                processor=processor,
                processor_ref=ref,
                status="rejected",
                message="FLUTTERWAVE_SECRET_KEY is required when PAYMENT_PROCESSOR=flutterwave.",
            )
        amount_major = (Decimal(amount_cents) / Decimal("100")).quantize(Decimal("0.01"))
        payload = {
            "tx_ref": ref,
            "amount": str(amount_major),
            "currency": currency,
            "redirect_url": _frontend_return_url(ref),
            "customer": {"email": customer_email or f"user-{user_id}@forfaitify.local"},
            "customizations": {"title": "Forfaitify", "description": "Deposit"},
            "meta": {"idempotency_key": idempotency_key or "", "user_id": user_id},
        }
        try:
            resp = httpx.post(
                f"{_fw_base()}/payments",
                headers=_fw_headers(),
                json=payload,
                timeout=30.0,
            )
            body = resp.json() if resp.content else {}
            if resp.status_code >= 400:
                return PaymentResult(
                    success=False,
                    processor=processor,
                    processor_ref=ref,
                    status="rejected",
                    message=f"Flutterwave payment create failed ({resp.status_code}).",
                    raw=body if isinstance(body, dict) else {"body": body},
                )
            data = body.get("data") if isinstance(body, dict) else {}
            link = (data or {}).get("link") or ""
            tx_ref = (data or {}).get("tx_ref") or ref
            return PaymentResult(
                success=True,
                processor=processor,
                processor_ref=str(tx_ref),
                status="pending",
                message="Flutterwave checkout created.",
                checkout_url=str(link) or _frontend_return_url(str(tx_ref)),
                raw=body if isinstance(body, dict) else {"data": data},
            )
        except httpx.HTTPError as exc:
            logger.exception("Flutterwave deposit create failed")
            return PaymentResult(
                success=False,
                processor=processor,
                processor_ref=ref,
                status="rejected",
                message=f"Flutterwave unreachable: {exc}",
            )

    return PaymentResult(
        success=False,
        processor=processor,
        processor_ref=ref,
        status="rejected",
        message=f"Unknown PAYMENT_PROCESSOR: {processor}",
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
    ref = _deterministic_ref(
        f"{processor}_wdr",
        idempotency_key=idempotency_key,
        user_id=str(user_id),
        amount_cents=amount_cents,
        kind="withdrawal",
    )
    if processor not in _KNOWN_PROCESSORS:
        return PaymentResult(
            success=False,
            processor=processor,
            processor_ref=ref,
            status="rejected",
            message=f"Unknown PAYMENT_PROCESSOR: {processor}",
        )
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

    if processor not in _KNOWN_PROCESSORS:
        return TransferResult(
            success=False,
            processor=processor,
            processor_ref=transfer_ref,
            status="rejected",
            message=f"Unknown PAYMENT_PROCESSOR: {processor}",
        )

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
        secret = _fw_secret()
        if not secret:
            return TransferResult(
                success=False,
                processor=processor,
                processor_ref=transfer_ref,
                status="rejected",
                message="FLUTTERWAVE_SECRET_KEY is required when PAYMENT_PROCESSOR=flutterwave.",
            )
        amount_major = (Decimal(amount_cents) / Decimal("100")).quantize(Decimal("0.01"))
        # payout_account_ref is expected as "bank_code:account_number" or raw account number.
        parts = str(payout_account_ref).split(":", 1)
        account_bank = parts[0] if len(parts) == 2 else ""
        account_number = parts[1] if len(parts) == 2 else str(payout_account_ref)
        payload = {
            "account_bank": account_bank,
            "account_number": account_number,
            # AUDIT-023 residual: keep amount as decimal string, not float.
            "amount": str(amount_major),
            "narration": narration or f"Forfaitify transfer {processor_ref}",
            "currency": currency,
            "reference": transfer_ref,
            "debit_currency": currency,
            "meta": {"user_id": user_id, "source_ref": processor_ref},
        }
        try:
            resp = httpx.post(
                f"{_fw_base()}/transfers",
                headers=_fw_headers(),
                json=payload,
                timeout=30.0,
            )
            body = resp.json() if resp.content else {}
            if resp.status_code >= 400:
                # AUDIT-002: only treat documented business declines as rejected.
                # 409/429/5xx and duplicate-reference errors are ambiguous — keep hold.
                raw_body = body if isinstance(body, dict) else {"body": body}
                msg = str((raw_body or {}).get("message") or "")
                has_transfer_data = isinstance(raw_body.get("data"), dict) and bool(
                    raw_body.get("data")
                )
                definite = (
                    resp.status_code in (400, 403, 422)
                    and not has_transfer_data
                    and "reference" not in msg.lower()
                )
                return TransferResult(
                    success=False,
                    processor=processor,
                    processor_ref=transfer_ref,
                    status="rejected" if definite else "unknown",
                    message=f"Flutterwave transfer failed ({resp.status_code}).",
                    raw={**raw_body, "definite_decline": definite},
                )
            data = body.get("data") if isinstance(body, dict) else {}
            status_raw = str((data or {}).get("status") or "pending").lower()
            mapped = (
                "successful"
                if status_raw in _SUCCESS
                else ("rejected" if status_raw in _REJECTED else "pending")
            )
            ref_out = str((data or {}).get("reference") or transfer_ref)
            return TransferResult(
                success=mapped != "rejected",
                processor=processor,
                processor_ref=ref_out,
                status=mapped,
                message="Flutterwave transfer submitted.",
                raw=body if isinstance(body, dict) else {"data": data},
            )
        except httpx.HTTPError as exc:
            # AUDIT-003 residual: transport unknown — keep hold; reconciler verifies.
            logger.exception("Flutterwave transfer transport failure")
            return TransferResult(
                success=False,
                processor=processor,
                processor_ref=transfer_ref,
                status="unknown",
                message=f"Flutterwave unreachable: {exc}",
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
        # AUDIT-010: event type required for stable webhook_event_id namespacing.
        "event": "charge.completed",
        "event_id": f"dummy:{processor_ref}:{status}",
        "data": {
            "tx_ref": processor_ref,
            "status": status,
            "amount_cents": amount_cents,
            "currency": currency,
        },
    }
    body = json.dumps(payload, separators=(",", ":")).encode()
    secret = settings.PAYMENT_WEBHOOK_SECRET or ""
    headers = {"x-payment-signature": secret}
    return body, headers


def webhook_event_id(payload: dict[str, Any]) -> str:
    """AUDIT-010: namespace by event type + processor id (no bare numeric collisions)."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    kind = str(payload.get("event") or payload.get("event.type") or "").strip().lower()
    ref = ""
    if isinstance(data, dict):
        ref = str(
            data.get("flw_ref")
            or data.get("id")
            or data.get("tx_ref")
            or data.get("reference")
            or ""
        ).strip()
    if payload.get("event_id") is not None and str(payload.get("event_id")).strip():
        # Prefer explicit event_id when present, still namespaced by kind when available.
        eid = str(payload.get("event_id")).strip()
        return (f"flutterwave:{kind}:{eid}" if kind else f"flutterwave:event:{eid}")[:128]
    # AUDIT-010: require event type + processor id — no bare ref-only ids.
    if kind and ref:
        return f"flutterwave:{kind}:{ref}"[:128]
    raise ValueError("webhook id requires event type and processor id")


def parse_webhook(headers: dict[str, str], body: bytes) -> WebhookEvent:
    payload = json.loads(body.decode() or "{}")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    # AUDIT-010: never treat event type names (charge.completed) as a payment status.
    status_raw = data.get("status") if isinstance(data, dict) else None
    if not status_raw:
        status_raw = payload.get("status")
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
