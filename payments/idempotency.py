"""Shared PaymentIntent idempotency helpers (AUDIT-021 / 025 residual)."""

from __future__ import annotations

from django.db import IntegrityError, transaction
from rest_framework.response import Response

from payments.models import PaymentIntent
from payments.serializers import PaymentIntentSerializer


def resolve_idempotency_key(request, validated_key: str | None = None) -> str:
    return (validated_key or request.headers.get("Idempotency-Key") or "").strip()


def existing_intent_response(
    idem: str,
    *,
    user_id,
    amount_cents: int,
    check_payload: bool = True,
) -> Response | None:
    """Return 200 with existing row, 409 on payload mismatch, or None if absent."""
    existing = PaymentIntent.objects.filter(idempotency_key=idem).first()
    if not existing:
        return None
    if check_payload and (
        existing.user_id != user_id or int(existing.amount_cents) != int(amount_cents)
    ):
        return Response(
            {"detail": "Idempotency key reused with a different payload."},
            status=409,
        )
    return Response(PaymentIntentSerializer(existing).data)


def create_payment_intent(**kwargs) -> tuple[PaymentIntent, bool]:
    """
    Create a PaymentIntent; on unique idempotency race return the winner.
    Returns (intent, already_existed).
    """
    try:
        with transaction.atomic():
            return PaymentIntent.objects.create(**kwargs), False
    except IntegrityError:
        key = kwargs.get("idempotency_key")
        if not key:
            raise
        existing = PaymentIntent.objects.filter(idempotency_key=key).first()
        if existing:
            return existing, True
        raise
