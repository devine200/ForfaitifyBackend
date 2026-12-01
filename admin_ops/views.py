import secrets

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from admin_ops.models import AdminInvite, AdminMembership, AdminRole, PaymentGatewayConfig, PlatformFees
from admin_ops.serializers import (
    AcceptInviteSerializer,
    AdminInviteCreateSerializer,
    AdminInviteSerializer,
    AdminRoleSerializer,
    PaymentGatewaySerializer,
    PlatformFeesSerializer,
    StaffDisableSerializer,
    StaffRoleUpdateSerializer,
)
from balances.services import get_or_create_balance
from common.permissions import HasAdminCapability, IsAdmin, user_has_admin_capability
from kyc.models import KycRecord, ReviewStatus

User = get_user_model()


class FeesView(APIView):
    """Admin can GET/PUT; authenticated merchants/investors may GET current fee schedule."""

    def get_permissions(self):
        if self.request.method == "GET":
            return [permissions.IsAuthenticated()]
        return [IsAdmin(), HasAdminCapability()]

    required_capabilities = ("fees.manage",)

    def get(self, request):
        fees = PlatformFees.objects.order_by("-effective_at").first()
        if not fees:
            fees = PlatformFees.objects.create()
        return Response(PlatformFeesSerializer(fees).data)

    def put(self, request):
        if not user_has_admin_capability(request.user, "fees.manage"):
            return Response({"detail": "Missing fees.manage capability."}, status=403)
        max_funding_pct = int(request.data.get("max_funding_pct", 80))
        if max_funding_pct < 1 or max_funding_pct > 100:
            return Response({"detail": "max_funding_pct must be between 1 and 100."}, status=400)
        fees = PlatformFees.objects.create(
            platform_fee_bps=int(request.data.get("platform_fee_bps", 250)),
            withdrawal_fee_bps=int(request.data.get("withdrawal_fee_bps", 350)),
            lateness_fee_bps=int(request.data.get("lateness_fee_bps", 1050)),
            max_funding_pct=max_funding_pct,
        )
        return Response(PlatformFeesSerializer(fees).data)


class FeeLedgerView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("ledger.read",)

    def get(self, request):
        from django.db.models import Sum

        from balances.models import BalanceTransaction

        qs = BalanceTransaction.objects.filter(
            type=BalanceTransaction.Type.FEE,
            status=BalanceTransaction.Status.SUCCESSFUL,
        )
        total = qs.aggregate(s=Sum("amount_cents"))["s"] or 0
        recent = list(
            qs.order_by("-created_at")[:25].values(
                "id",
                "amount_cents",
                "destination_label",
                "created_at",
                "invoice_id",
                "pool_id",
            )
        )
        return Response({"collected_fees_cents": total, "recent": recent})


class GatewayListView(generics.ListAPIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("gateways.manage",)
    serializer_class = PaymentGatewaySerializer
    queryset = PaymentGatewayConfig.objects.all()


class GatewayPrimaryView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("gateways.manage",)

    def post(self, request, pk):
        PaymentGatewayConfig.objects.update(is_primary=False, status=PaymentGatewayConfig.Status.INACTIVE)
        gw = PaymentGatewayConfig.objects.get(pk=pk)
        gw.is_primary = True
        gw.status = PaymentGatewayConfig.Status.ACTIVE
        gw.detail = "Primary gateway"
        gw.save()
        return Response(PaymentGatewaySerializer(gw).data)


class GatewayDisableView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("gateways.manage",)

    def post(self, request, pk):
        gw = PaymentGatewayConfig.objects.get(pk=pk)
        gw.is_primary = False
        gw.status = PaymentGatewayConfig.Status.INACTIVE
        gw.detail = "Disabled"
        gw.save()
        return Response(PaymentGatewaySerializer(gw).data)


class AdminRoleListView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("staff.manage",)

    def get(self, request):
        roles = AdminRole.objects.all()
        return Response(AdminRoleSerializer(roles, many=True).data)


def _staff_user_row(user: User) -> dict:
    membership = getattr(user, "admin_membership", None)
    role = None
    if membership and membership.role_id:
        role = {
            "slug": membership.role.slug,
            "name": membership.role.name,
        }
    disabled = bool(membership and membership.disabled_at) or not user.is_active
    return {
        "id": str(user.id),
        "email": user.email,
        "full_name": user.full_name,
        "status": "disabled" if disabled else "active",
        "kind": "user",
        "role": role,
        "role_slug": role["slug"] if role else "",
        "created_at": user.created_at,
    }


class StaffListView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("staff.manage",)

    def get(self, request):
        admins = [
            _staff_user_row(user)
            for user in User.objects.filter(is_admin=True)
            .select_related("admin_membership__role")
            .order_by("-created_at")
        ]
        invites = []
        for invite in AdminInvite.objects.exclude(status=AdminInvite.Status.ACCEPTED).select_related("role"):
            invites.append(
                {
                    "id": str(invite.id),
                    "email": invite.email,
                    "full_name": invite.full_name,
                    "status": invite.status,
                    "kind": "invite",
                    "role": (
                        {"slug": invite.role.slug, "name": invite.role.name} if invite.role_id else None
                    ),
                    "role_slug": invite.role.slug if invite.role_id else "",
                    "created_at": invite.created_at,
                }
            )
        return Response({"admins": admins, "invites": invites})


class StaffInviteView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("staff.manage",)

    def post(self, request):
        ser = AdminInviteCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        role = AdminRole.objects.filter(slug=ser.validated_data["role"]).first()
        if not role:
            return Response({"detail": "Unknown role."}, status=400)
        invite = AdminInvite.objects.create(
            email=ser.validated_data["email"].strip().lower(),
            full_name=ser.validated_data.get("full_name", ""),
            role=role,
            invited_by=request.user,
            token=secrets.token_urlsafe(24),
        )
        return Response(AdminInviteSerializer(invite).data, status=201)


class StaffDisableView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("staff.manage",)

    def post(self, request, pk):
        ser = StaffDisableSerializer(data=request.data or {})
        ser.is_valid(raise_exception=True)
        kind = ser.validated_data.get("kind") or "invite"
        if kind == "user":
            user = User.objects.filter(pk=pk, is_admin=True).select_related("admin_membership__role").first()
            if not user:
                return Response({"detail": "Admin user not found."}, status=404)
            membership = getattr(user, "admin_membership", None)
            if membership and membership.role.slug == "super_admin":
                if not user_has_admin_capability(request.user, "staff.manage"):
                    return Response({"detail": "Only Super Admin can disable Super Admin."}, status=403)
                requester_role = getattr(getattr(request.user, "admin_membership", None), "role", None)
                if not requester_role or requester_role.slug != "super_admin":
                    return Response({"detail": "Only Super Admin can disable Super Admin."}, status=403)
            user.is_admin = False
            user.is_active = False
            user.save(update_fields=["is_admin", "is_active", "updated_at"])
            if membership:
                membership.disabled_at = timezone.now()
                membership.save(update_fields=["disabled_at", "updated_at"])
            return Response(_staff_user_row(user))

        invite = AdminInvite.objects.filter(pk=pk).select_related("role").first()
        if not invite:
            return Response({"detail": "Invite not found."}, status=404)
        invite.status = AdminInvite.Status.DISABLED
        invite.save(update_fields=["status", "updated_at"])
        for user in User.objects.filter(email__iexact=invite.email, is_admin=True):
            user.is_admin = False
            user.is_active = False
            user.save(update_fields=["is_admin", "is_active", "updated_at"])
            membership = getattr(user, "admin_membership", None)
            if membership:
                membership.disabled_at = timezone.now()
                membership.save(update_fields=["disabled_at", "updated_at"])
        return Response(AdminInviteSerializer(invite).data)


class StaffRoleUpdateView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("staff.manage",)

    def patch(self, request, pk):
        ser = StaffRoleUpdateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        role = AdminRole.objects.filter(slug=ser.validated_data["role"]).first()
        if not role:
            return Response({"detail": "Unknown role."}, status=400)
        user = User.objects.filter(pk=pk, is_admin=True).first()
        if not user:
            return Response({"detail": "Admin user not found."}, status=404)
        membership, _ = AdminMembership.objects.get_or_create(
            user=user,
            defaults={"role": role, "invited_by": request.user},
        )
        membership.role = role
        membership.disabled_at = None
        membership.save(update_fields=["role", "disabled_at", "updated_at"])
        return Response(_staff_user_row(user))


class AcceptInviteView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        ser = AcceptInviteSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        invite = AdminInvite.objects.filter(
            token=ser.validated_data["token"],
            status=AdminInvite.Status.INVITED,
        ).select_related("role").first()
        if not invite:
            return Response({"detail": "Invalid invite."}, status=400)
        role = invite.role or AdminRole.objects.filter(slug="support").first()
        user, _ = User.objects.get_or_create(
            email=invite.email,
            defaults={
                "full_name": ser.validated_data.get("full_name") or invite.full_name,
                "is_active": True,
                "is_admin": True,
                "is_staff": True,
                "email_verified": True,
            },
        )
        user.set_password(ser.validated_data["password"])
        user.is_admin = True
        user.is_staff = True
        user.is_active = True
        user.email_verified = True
        if ser.validated_data.get("full_name") or invite.full_name:
            user.full_name = ser.validated_data.get("full_name") or invite.full_name
        user.save()
        if role:
            AdminMembership.objects.update_or_create(
                user=user,
                defaults={"role": role, "invited_by": invite.invited_by, "disabled_at": None},
            )
        KycRecord.objects.get_or_create(
            user=user,
            verification_kind="",
            defaults={
                "provider_status": ReviewStatus.APPROVED,
                "admin_status": ReviewStatus.APPROVED,
            },
        )
        get_or_create_balance(user)
        invite.status = AdminInvite.Status.ACCEPTED
        invite.save(update_fields=["status", "updated_at"])
        return Response({"detail": "Admin account ready.", "email": user.email})


class ContactView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        email = request.data.get("email")
        message = request.data.get("message")
        if not email or not message:
            return Response({"detail": "email and message required."}, status=400)
        return Response({"detail": "Message received."}, status=201)
