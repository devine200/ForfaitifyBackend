from rest_framework.permissions import BasePermission

from kyc.models import KycRecord, ReviewStatus


def _kind_approved(user, kind: str) -> bool:
    # AUDIT-012: admin approval must match the current provider session.
    qs = KycRecord.objects.filter(
        user=user,
        verification_kind=kind,
        provider_status=ReviewStatus.APPROVED,
        admin_status=ReviewStatus.APPROVED,
    )
    for rec in qs:
        if rec.is_fully_approved:
            return True
    return False


def _profile_suspended(user, *, merchant: bool = False, investor: bool = False) -> bool:
    if merchant and hasattr(user, "merchant_profile"):
        return user.merchant_profile.account_status == "suspended"
    if investor and hasattr(user, "investor_profile"):
        return user.investor_profile.account_status == "suspended"
    return False


def admin_capabilities_for(user) -> list[str]:
    if not user or not getattr(user, "is_admin", False):
        return []
    membership = getattr(user, "admin_membership", None)
    if membership is None:
        try:
            from admin_ops.models import AdminMembership

            membership = AdminMembership.objects.select_related("role").filter(user=user).first()
        except Exception:
            membership = None
    if membership and membership.is_active:
        return sorted(membership.capability_set())
    # AUDIT-023: membership-less admins get no capabilities (fail closed).
    # Django superusers keep full capability set for break-glass ops.
    if getattr(user, "is_superuser", False):
        from admin_ops.models import ALL_ADMIN_CAPABILITIES

        return list(ALL_ADMIN_CAPABILITIES)
    return []


def user_has_admin_capability(user, *capabilities: str) -> bool:
    if not user or not getattr(user, "is_admin", False):
        return False
    caps = set(admin_capabilities_for(user))
    return all(c in caps for c in capabilities)


class IsAdmin(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated and getattr(user, "is_admin", False)):
            return False
        membership = getattr(user, "admin_membership", None)
        if membership is not None and not membership.is_active:
            return False
        return True


class HasAdminCapability(BasePermission):
    """Attach required_capabilities on the view, or subclass with class attrs."""

    required_capabilities: tuple[str, ...] = ()
    message = "You do not have permission for this admin action."

    def has_permission(self, request, view):
        if not IsAdmin().has_permission(request, view):
            return False
        required = getattr(view, "required_capabilities", None) or self.required_capabilities
        # AUDIT-013/014 residual: mutating views with empty required fail closed.
        if not required:
            method = getattr(request, "method", "GET") or "GET"
            if method.upper() in ("GET", "HEAD", "OPTIONS"):
                return True
            return False
        return user_has_admin_capability(request.user, *required)


class IsMerchant(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and hasattr(user, "merchant_profile")
        )


class IsInvestor(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and hasattr(user, "investor_profile")
        )


class IsMerchantOrInvestor(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        return hasattr(user, "merchant_profile") or hasattr(user, "investor_profile")


class HasApprovedVerification(BasePermission):
    """Didit plus admin approval for one check. Subclasses set required_kind."""

    required_kind = ""
    message = "Verification must be approved by Didit and an admin before this action."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if getattr(user, "is_admin", False):
            return True
        return bool(self.required_kind) and _kind_approved(user, self.required_kind)


class HasApprovedKyc(HasApprovedVerification):
    required_kind = "kyc"
    message = "Investor KYC must be approved by Didit and an admin before this action."

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        if getattr(request.user, "is_admin", False):
            return True
        if _profile_suspended(request.user, investor=True):
            self.message = "Investor account is suspended."
            return False
        return True


class HasApprovedKyb(HasApprovedVerification):
    required_kind = "kyb"
    message = "Merchant KYB must be approved by Didit and an admin before this action."

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False
        if getattr(request.user, "is_admin", False):
            return True
        if _profile_suspended(request.user, merchant=True):
            self.message = "Merchant account is suspended."
            return False
        return True


class HasApprovedActorVerification(BasePermission):
    """Shared money endpoints: KYC for investors, KYB for merchants."""

    message = "Verification must be approved by Didit and an admin before this action."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False
        if getattr(user, "is_admin", False):
            return True
        if user.has_merchant and not user.has_investor:
            if _profile_suspended(user, merchant=True):
                self.message = "Merchant account is suspended."
                return False
            return _kind_approved(user, "kyb")
        if user.has_investor and not user.has_merchant:
            if _profile_suspended(user, investor=True):
                self.message = "Investor account is suspended."
                return False
            return _kind_approved(user, "kyc")
        role = ""
        data = getattr(request, "data", None)
        if isinstance(data, dict):
            role = str(data.get("role") or "").lower()
        if role == "merchant":
            if _profile_suspended(user, merchant=True):
                self.message = "Merchant account is suspended."
                return False
            return _kind_approved(user, "kyb")
        if role == "investor":
            if _profile_suspended(user, investor=True):
                self.message = "Investor account is suspended."
                return False
            return _kind_approved(user, "kyc")
        return False


class IsOwnerOrAdmin(BasePermission):
    """Object-level: object.user == request.user or admin."""

    def has_object_permission(self, request, view, obj):
        if getattr(request.user, "is_admin", False):
            return True
        owner = getattr(obj, "user", None) or getattr(obj, "requester", None)
        return owner == request.user
