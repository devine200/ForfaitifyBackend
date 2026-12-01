from django.conf import settings
from rest_framework import serializers

from accounts.models import InvestorProfile, MerchantProfile
from kyc.models import KycRecord, ReviewStatus


class KycStatusSerializer(serializers.ModelSerializer):
    is_fully_approved = serializers.BooleanField(read_only=True)
    mode = serializers.SerializerMethodField()
    reviewed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = KycRecord
        fields = (
            "verification_kind",
            "provider_session_id",
            "provider_status",
            "admin_status",
            "admin_notes",
            "is_fully_approved",
            "reviewed_at",
            "reviewed_by_name",
            "liveness_status",
            "liveness_score",
            "mode",
        )

    def get_mode(self, obj):
        return settings.DIDIT_MODE

    def get_reviewed_by_name(self, obj):
        if obj.reviewed_by_id:
            return obj.reviewed_by.full_name or obj.reviewed_by.email
        return ""


class AdminKycDecisionSerializer(serializers.Serializer):
    admin_status = serializers.ChoiceField(
        choices=[ReviewStatus.APPROVED, ReviewStatus.REJECTED]
    )
    reason = serializers.CharField(required=False, allow_blank=True, max_length=2000)


class AccountStatusSerializer(serializers.Serializer):
    account_status = serializers.ChoiceField(choices=["active", "suspended"])
    reason = serializers.CharField(required=False, allow_blank=True, max_length=2000)


class AdminMerchantSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(source="user.email")
    full_name = serializers.CharField(source="user.full_name")
    kyc = serializers.SerializerMethodField()
    registered = serializers.DateTimeField(source="created_at")

    class Meta:
        model = MerchantProfile
        fields = (
            "id",
            "email",
            "full_name",
            "business_name",
            "industry",
            "years_in_operation",
            "account_status",
            "kyc",
            "registered",
        )

    def get_kyc(self, obj):
        kyc = next((row for row in obj.user.kyc_records.all() if row.verification_kind == "kyb"), None)
        if not kyc:
            return {
                "verification_kind": "kyb",
                "provider_status": "pending",
                "admin_status": "pending",
                "is_fully_approved": False,
                "provider_session_id": "",
                "liveness_status": "",
                "liveness_score": None,
                "admin_notes": "",
                "reviewed_at": None,
                "reviewed_by_name": "",
                "mode": settings.DIDIT_MODE,
            }
        return {
            "verification_kind": kyc.verification_kind or "kyb",
            "provider_status": kyc.provider_status,
            "admin_status": kyc.admin_status,
            "is_fully_approved": kyc.is_fully_approved,
            "provider_session_id": kyc.provider_session_id or "",
            "liveness_status": kyc.liveness_status or "",
            "liveness_score": kyc.liveness_score,
            "admin_notes": kyc.admin_notes or "",
            "reviewed_at": kyc.reviewed_at,
            "reviewed_by_name": (
                (kyc.reviewed_by.full_name or kyc.reviewed_by.email) if kyc.reviewed_by_id else ""
            ),
            "mode": settings.DIDIT_MODE,
        }


class AdminInvestorSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(source="user.email")
    full_name = serializers.CharField(source="user.full_name")
    kyc = serializers.SerializerMethodField()
    registered = serializers.DateTimeField(source="created_at")

    class Meta:
        model = InvestorProfile
        fields = (
            "id",
            "email",
            "full_name",
            "account_status",
            "kyc",
            "registered",
        )

    def get_kyc(self, obj):
        kyc = next((row for row in obj.user.kyc_records.all() if row.verification_kind == "kyc"), None)
        if not kyc:
            return {
                "verification_kind": "kyc",
                "provider_status": "pending",
                "admin_status": "pending",
                "is_fully_approved": False,
                "provider_session_id": "",
                "liveness_status": "",
                "liveness_score": None,
                "admin_notes": "",
                "reviewed_at": None,
                "reviewed_by_name": "",
                "mode": settings.DIDIT_MODE,
            }
        return {
            "verification_kind": kyc.verification_kind or "kyc",
            "provider_status": kyc.provider_status,
            "admin_status": kyc.admin_status,
            "is_fully_approved": kyc.is_fully_approved,
            "provider_session_id": kyc.provider_session_id or "",
            "liveness_status": kyc.liveness_status or "",
            "liveness_score": kyc.liveness_score,
            "admin_notes": kyc.admin_notes or "",
            "reviewed_at": kyc.reviewed_at,
            "reviewed_by_name": (
                (kyc.reviewed_by.full_name or kyc.reviewed_by.email) if kyc.reviewed_by_id else ""
            ),
            "mode": settings.DIDIT_MODE,
        }
