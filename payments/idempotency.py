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
    kind: str | None = None,
    check_payload: bool = True,
) -> Response | None:
    """Return 200 with existing row, 409 on payload mismatch, or None if absent."""
    existing = PaymentIntent.objects.filter(idempotency_key=idem).first()
    if not existing:
        return None
    if check_payload and (
        existing.user_id != user_id
        or int(existing.amount_cents) != int(amount_cents)
        or (kind is not None and existing.kind != kind)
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
        if not existing:
            raise
        # AUDIT-021: IntegrityError loser must re-validate payload.
        from rest_framework.exceptions import ValidationError

        user = kwargs.get("user")
        user_id = getattr(user, "id", None) if user is not None else kwargs.get("user_id")
        if user_id is not None and existing.user_id != user_id:
            raise ValidationError({"detail": "Idempotency key reused with a different payload."})
        if int(existing.amount_cents) != int(kwargs.get("amount_cents") or -1):
            raise ValidationError({"detail": "Idempotency key reused with a different payload."})
        if kwargs.get("kind") is not None and existing.kind != kwargs.get("kind"):
            raise ValidationError({"detail": "Idempotency key reused with a different payload."})
        return existing, True
