from rest_framework import serializers

from admin_ops.models import AdminInvite, AdminRole, PaymentGatewayConfig, PlatformFees


class PlatformFeesSerializer(serializers.ModelSerializer):
    class Meta:
        model = PlatformFees
        fields = (
            "id",
            "platform_fee_bps",
            "withdrawal_fee_bps",
            "lateness_fee_bps",
            "max_funding_pct",
            "effective_at",
        )


class PaymentGatewaySerializer(serializers.ModelSerializer):
    class Meta:
        model = PaymentGatewayConfig
        fields = ("id", "name", "detail", "status", "is_primary", "created_at")


class AdminRoleSerializer(serializers.ModelSerializer):
    class Meta:
        model = AdminRole
        fields = ("id", "slug", "name", "description", "capabilities")


class AdminInviteSerializer(serializers.ModelSerializer):
    role = AdminRoleSerializer(read_only=True)
    role_slug = serializers.CharField(source="role.slug", read_only=True, default="")

    class Meta:
        model = AdminInvite
        fields = (
            "id",
            "email",
            "full_name",
            "status",
            "token",
            "role",
            "role_slug",
            "created_at",
        )
        read_only_fields = ("id", "token", "status", "created_at", "role", "role_slug")


class AdminInviteCreateSerializer(serializers.Serializer):
    email = serializers.EmailField()
    full_name = serializers.CharField(required=False, allow_blank=True)
    role = serializers.SlugField()


class StaffRoleUpdateSerializer(serializers.Serializer):
    role = serializers.SlugField()


class StaffDisableSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=["user", "invite"], default="invite")
    reason = serializers.CharField(required=False, allow_blank=True, max_length=500)


class AcceptInviteSerializer(serializers.Serializer):
    token = serializers.CharField()
    password = serializers.CharField(min_length=8)
    full_name = serializers.CharField(required=False, allow_blank=True)
