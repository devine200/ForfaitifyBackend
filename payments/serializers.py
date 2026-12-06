from rest_framework import serializers

from payments.models import PaymentIntent, PayoutMethod


class PayoutMethodSerializer(serializers.ModelSerializer):
    class Meta:
        model = PayoutMethod
        fields = (
            "id",
            "label",
            "account_ref",
            "bank_code",
            "account_name",
            "is_default",
            "created_at",
        )
        read_only_fields = ("id", "created_at")


class PaymentIntentSerializer(serializers.ModelSerializer):
    checkout_url = serializers.SerializerMethodField()
    withdrawal_fee_cents = serializers.SerializerMethodField()
    total_debit_cents = serializers.SerializerMethodField()
    settlement_path = serializers.SerializerMethodField()
    simulate_settle_available = serializers.SerializerMethodField()
    portal = serializers.SerializerMethodField()

    class Meta:
        model = PaymentIntent
        fields = (
            "id",
            "kind",
            "amount_cents",
            "currency",
            "status",
            "processor",
            "processor_ref",
            "payout_method",
            "invoice",
            "requires_admin_review",
            "admin_decision",
            "settled_at",
            "expires_at",
            "created_at",
            "checkout_url",
            "withdrawal_fee_cents",
            "total_debit_cents",
            "settlement_path",
            "simulate_settle_available",
            "portal",
        )

    def _meta(self, obj: PaymentIntent) -> dict:
        return obj.meta if isinstance(obj.meta, dict) else {}

    def get_portal(self, obj: PaymentIntent) -> str:
        """Portal that started the payment ("merchant" or "investor"), if known."""
        value = str(self._meta(obj).get("portal") or "")
        return value if value in ("merchant", "investor") else ""

    def get_checkout_url(self, obj: PaymentIntent) -> str:
        return str(self._meta(obj).get("checkout_url") or "")

    def get_settlement_path(self, obj: PaymentIntent) -> str:
        raw = self._meta(obj).get("settlement_path")
        if raw:
            return str(raw)
        if obj.status == PaymentIntent.Status.SUCCESSFUL and not self.get_checkout_url(obj):
            return "instant"
        return "checkout_webhook"

    def get_simulate_settle_available(self, obj: PaymentIntent) -> bool:
        from common.runtime import allow_simulate_settle

        if not allow_simulate_settle():
            return False
        if obj.processor != "dummy":
            return False
        return obj.status in (
            PaymentIntent.Status.PENDING,
            PaymentIntent.Status.PROCESSING,
        )

    def get_withdrawal_fee_cents(self, obj: PaymentIntent) -> int:
        raw = self._meta(obj).get("withdrawal_fee_cents")
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    def get_total_debit_cents(self, obj: PaymentIntent) -> int:
        meta = self._meta(obj)
        raw = meta.get("total_debit_cents")
        if raw is not None:
            try:
                return int(raw)
            except (TypeError, ValueError):
                pass
        fee = self.get_withdrawal_fee_cents(obj)
        return int(obj.amount_cents or 0) + fee


# NGN kobo amounts. Cap at JS Number.MAX_SAFE_INTEGER so the web client can
# round-trip values safely; the DB column is BigInteger.
_MAX_AMOUNT_CENTS = 9_007_199_254_740_991


class DepositSerializer(serializers.Serializer):
    amount_cents = serializers.IntegerField(min_value=1, max_value=_MAX_AMOUNT_CENTS)
    # AUDIT-021: key may also arrive via Idempotency-Key header; view requires one of them.
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=255)
    role = serializers.ChoiceField(choices=["merchant", "investor"], required=False)


class WithdrawalSerializer(serializers.Serializer):
    amount_cents = serializers.IntegerField(min_value=1, max_value=_MAX_AMOUNT_CENTS)
    payout_method_id = serializers.UUIDField()
    idempotency_key = serializers.CharField(required=False, allow_blank=True, max_length=255)
    role = serializers.ChoiceField(choices=["merchant", "investor"], required=False)


class LedgerDecideSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=["approve", "reject"])
