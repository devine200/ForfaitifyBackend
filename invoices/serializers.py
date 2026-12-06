from rest_framework import serializers

from invoices.models import Invoice, InvoiceAcknowledgement, InvoiceDocument


class InvoiceDocumentSerializer(serializers.ModelSerializer):
    """AUDIT-005: never expose raw /media/ paths — authenticated download route only."""

    file = serializers.SerializerMethodField()

    class Meta:
        model = InvoiceDocument
        fields = ("id", "name", "file", "visibility", "created_at")

    def get_file(self, obj):
        if str(obj.visibility or "").lower() == "redacted":
            return ""
        return f"/invoices/documents/{obj.id}/download"


class InvoiceSerializer(serializers.ModelSerializer):
    documents = InvoiceDocumentSerializer(many=True, read_only=True)
    cosigners = serializers.SerializerMethodField()
    risk_tier = serializers.SerializerMethodField()
    risk_tier_id = serializers.SerializerMethodField()
    max_loan_cents = serializers.SerializerMethodField()
    funding_pct_used = serializers.SerializerMethodField()
    unfunded_cushion_cents = serializers.SerializerMethodField()
    months_late = serializers.SerializerMethodField()

    class Meta:
        model = Invoice
        fields = (
            "id",
            "code",
            "name",
            "title",
            "merchant",
            "buyer_name",
            "industry",
            "country",
            "years_in_operation_snapshot",
            "total_amount_cents",
            "loan_amount_cents",
            "duration_days",
            "due_date",
            "apr_bps",
            "risk_tier",
            "risk_tier_id",
            "pool",
            "funded_by_investor",
            "review_status",
            "rejection_reason",
            "insurance_status",
            "finance_step",
            "payout_status",
            "repayment_state",
            "display_status",
            "repayment_amount_cents",
            "outstanding_cents",
            "funded_amount_cents",
            "amount_left_cents",
            "funding_closes_at",
            "funded_at",
            "inactive",
            "accrued_lateness_cents",
            "lateness_months_accrued",
            "months_late",
            "buyer_settled_cents",
            "merchant_residual_cents",
            "max_loan_cents",
            "funding_pct_used",
            "unfunded_cushion_cents",
            "documents",
            "cosigners",
            "created_at",
            "updated_at",
        )

    def get_risk_tier(self, obj):
        tier = obj.risk_tier
        if not tier:
            return None
        return tier.name or f"{tier.duration_days} day"

    def get_risk_tier_id(self, obj):
        return str(obj.risk_tier_id) if obj.risk_tier_id else None

    def get_cosigners(self, obj):
        from invoices.services import _is_owner_cosigner
        from kyc.models import KycRecord, ReviewStatus

        cosigners = list(obj.cosigners.select_related("party_user", "invite").all())
        user_ids = [c.party_user_id for c in cosigners if c.party_user_id]
        kyc_by_user: dict = {}
        if user_ids:
            for record in KycRecord.objects.filter(user_id__in=user_ids).order_by("verification_kind"):
                kyc_by_user.setdefault(record.user_id, []).append(record)

        rows = []
        for c in cosigners:
            records = kyc_by_user.get(c.party_user_id, []) if c.party_user_id else []
            approved_rec = next((r for r in records if r.is_fully_approved), None)
            latest = approved_rec or (records[-1] if records else None)
            verified = bool(approved_rec)
            rows.append(
                {
                    "id": str(c.id),
                    "party_name": c.party_name,
                    "party_email": (
                        (c.party_user.email if c.party_user_id else "")
                        or (c.invite.invitee_email if c.invite_id else "")
                        or ""
                    ),
                    "role": "owner" if _is_owner_cosigner(c, obj) else "cosigner",
                    "status": c.status,
                    "signed_at": c.signed_at,
                    "verification_kind": (
                        approved_rec.verification_kind
                        if approved_rec
                        else (latest.verification_kind if latest else None)
                    ),
                    "verification_approved": verified,
                    "verification_status": (
                        "approved"
                        if verified
                        else (
                            latest.admin_status
                            if latest and latest.admin_status != ReviewStatus.PENDING
                            else (latest.provider_status if latest else "missing")
                        )
                    ),
                }
            )
        return rows

    def get_max_loan_cents(self, obj):
        from invoices.services import max_loan_cents_for_face

        face = obj.total_amount_cents or 0
        return max_loan_cents_for_face(face) if face else 0

    def get_funding_pct_used(self, obj):
        face = obj.total_amount_cents or 0
        if face <= 0:
            return None
        return round(100 * (obj.loan_amount_cents or 0) / face, 2)

    def get_unfunded_cushion_cents(self, obj):
        from invoices.services import unfunded_cushion_cents

        return unfunded_cushion_cents(obj.total_amount_cents or 0, obj.loan_amount_cents or 0)

    def get_months_late(self, obj):
        from invoices.services import months_late_for_invoice

        return months_late_for_invoice(obj)


class InvoiceCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    title = serializers.CharField(required=False, allow_blank=True)
    buyer_name = serializers.CharField(required=False, allow_blank=True)
    industry = serializers.CharField(required=False, allow_blank=True)
    country = serializers.CharField(required=False, allow_blank=True)
    years_in_operation = serializers.IntegerField(required=False, min_value=0)
    loan_amount_cents = serializers.IntegerField(min_value=1)
    total_amount_cents = serializers.IntegerField(min_value=1)
    duration_days = serializers.IntegerField(required=False, min_value=1)
    ack_repayment_terms = serializers.BooleanField()
    ack_late_penalties = serializers.BooleanField()
    ack_contract_enforcement = serializers.BooleanField()


class InvoiceApplySerializer(serializers.Serializer):
    pool_id = serializers.UUIDField()
    loan_tier_id = serializers.UUIDField()
    ack_pool_terms = serializers.BooleanField(required=False, default=True)


class ReviewSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=["approve", "reject"])
    reason = serializers.CharField(required=False, allow_blank=True, max_length=2000)


class InsuranceSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["pending", "verified", "rejected"])


class FundSerializer(serializers.Serializer):
    pool_id = serializers.UUIDField(required=False, allow_null=True)


class OwnerRejectSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=2000)


class OwnerFundSerializer(serializers.Serializer):
    idempotency_key = serializers.CharField(required=False, allow_blank=True)


class RepaySerializer(serializers.Serializer):
    amount_cents = serializers.IntegerField(min_value=1)
    idempotency_key = serializers.CharField(required=False, allow_blank=True)


class WithdrawFundingSerializer(serializers.Serializer):
    payout_method_id = serializers.UUIDField()
