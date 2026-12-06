import json
import logging
import uuid

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import InvestorProfile, MerchantProfile
from common.permissions import HasAdminCapability, IsAdmin, IsMerchantOrInvestor
from kyc.models import DiditWebhookDelivery, KycRecord, ReviewStatus, VerificationKind
from kyc.workflows import KYB_WORKFLOW_ID as DEFAULT_KYB_WORKFLOW_ID
from kyc.serializers import (
    AccountStatusSerializer,
    AdminInvestorSerializer,
    AdminKycDecisionSerializer,
    AdminMerchantSerializer,
    KycStatusSerializer,
)
from utils import didit

logger = logging.getLogger("forfaitify.kyc")


def _role_to_kind(user, role: str) -> str:
    role = (role or "").lower()
    if role == "merchant":
        return "kyb"
    if role == "investor":
        return "kyc"
    if user.has_merchant and not user.has_investor:
        return "kyb"
    if user.has_investor and not user.has_merchant:
        return "kyc"
    return ""


def _kyc_for_user(user, kind: str):
    if kind:
        return KycRecord.objects.filter(user=user, verification_kind=kind).first()
    return (
        KycRecord.objects.filter(user=user)
        .exclude(verification_kind="")
        .order_by("-updated_at")
        .first()
    )


def _user_settings_href(kyc: KycRecord) -> str:
    if (kyc.verification_kind or "").lower() == "kyb":
        return "/merchant/settings?tab=kyb"
    return "/investor/settings?tab=kyc"


def _admin_review_href(kyc: KycRecord) -> str:
    """Deep-link inside the admin dashboard where an admin can approve/reject."""
    kind = (kyc.verification_kind or "").lower()
    if kind == "kyb":
        merchant_id = (
            MerchantProfile.objects.filter(user_id=kyc.user_id).values_list("id", flat=True).first()
        )
        return f"/admin/merchants/{merchant_id}" if merchant_id else "/admin/merchants?kyc=ready"
    if kind == "kyc":
        investor_id = (
            InvestorProfile.objects.filter(user_id=kyc.user_id).values_list("id", flat=True).first()
        )
        return f"/admin/investors/{investor_id}" if investor_id else "/admin/investors?kyc=ready"
    return "/admin/merchants?kyc=ready"


def _label_for_kind(kyc: KycRecord) -> str:
    return "KYB" if (kyc.verification_kind or "").lower() == "kyb" else "KYC"


def _emit_kyc_status_changed(
    kyc: KycRecord,
    review_status: str,
    *,
    previous_provider_status: str | None = None,
) -> None:
    """
    Notify the applicant of provider status changes.
    When Didit newly becomes approved and admin is still pending, also notify admins
    (in-app always; email only when KYC_ADMIN_REVIEW_EMAIL is True).
    Never auto-approves admin_status.
    """
    from django.contrib.auth import get_user_model

    from notifications.emit import emit
    from notifications.keys import key

    User = get_user_model()
    label = _label_for_kind(kyc)
    role_scope = "merchant" if label == "KYB" else "investor"
    invalidate = [
        key("kyc"),
        key("adminMerchants"),
        key("adminInvestors"),
        key("notifications"),
    ]
    merchant_id = MerchantProfile.objects.filter(user_id=kyc.user_id).values_list("id", flat=True).first()
    investor_id = InvestorProfile.objects.filter(user_id=kyc.user_id).values_list("id", flat=True).first()
    if merchant_id:
        invalidate.append(key("adminMerchant", str(merchant_id)))
    if investor_id:
        invalidate.append(key("adminInvestor", str(investor_id)))

    if review_status == ReviewStatus.APPROVED and kyc.admin_status != ReviewStatus.APPROVED:
        user_title = f"{label} approved by Didit"
        user_body = (
            f"Didit approved your {label}. Forfaitify admin review is still required before "
            "deposits and withdrawals unlock."
        )
        user_kind = "warn"
    else:
        user_title = f"{label} status updated"
        user_body = f"Identity review status is now {review_status}."
        user_kind = "warn"

    emit(
        event_type="kyc.status.changed",
        user=kyc.user,
        notify_admins=False,
        role_scope=role_scope,
        notification={
            "category": "securityAlerts",
            "kind": user_kind,
            "title": user_title,
            "body": user_body,
            "href": _user_settings_href(kyc),
            "urgent": review_status == ReviewStatus.APPROVED,
        },
        invalidate=invalidate,
        email=False,
    )

    newly_provider_approved = (
        review_status == ReviewStatus.APPROVED
        and previous_provider_status != ReviewStatus.APPROVED
        and kyc.admin_status != ReviewStatus.APPROVED
    )
    if not newly_provider_approved:
        return

    who = (getattr(kyc.user, "email", None) or getattr(kyc.user, "full_name", None) or "a user")
    admin_href = _admin_review_href(kyc)
    emit(
        event_type="kyc.admin_review_required",
        user=None,
        notify_admins=True,
        notification={
            "category": "securityAlerts",
            "kind": "warn",
            "title": f"{label} ready for admin review",
            "body": f"Didit approved {who}. Open the admin dashboard to approve or reject.",
            "href": admin_href,
            "urgent": True,
        },
        invalidate=invalidate,
        email=False,
        idempotency_key=f"kyc.admin_review_required:{kyc.id}:{kyc.provider_session_id or 'na'}",
    )

    if getattr(settings, "KYC_ADMIN_REVIEW_EMAIL", False):
        from notifications.tasks import enqueue_email

        for admin in User.objects.filter(is_admin=True, is_active=True).exclude(email=""):
            enqueue_email.delay(
                event_type="kyc.admin_review_required",
                email_bucket="security",
                notification_id=None,
                user_id=str(admin.id),
                email_to=admin.email,
                idempotency_key=(
                    f"email:kyc.admin_review_required:{kyc.id}:{admin.id}:"
                    f"{kyc.provider_session_id or 'na'}"
                ),
                context={
                    "subject": f"{label} ready for admin review",
                    "title": f"{label} ready for admin review",
                    "body": f"Didit approved {who}. Review in the admin dashboard: {admin_href}",
                    "cta_label": "Open review",
                    "cta_path": admin_href,
                },
            )


def _apply_provider_sync(kyc: KycRecord, *, force: bool = False) -> bool:
    """
    Pull the latest Didit session status when we are still waiting locally.
    Returns True when the row changed.
    Never auto-approves admin_status — Didit then human admin, in that order.
    """
    if not kyc.provider_session_id:
        return False
    if not force and kyc.provider_status not in didit.OPEN_PROVIDER_STATUSES:
        return False
    synced = didit.sync_provider_fields(kyc.provider_session_id)
    if not synced:
        return False
    next_status, liveness_status, liveness_score = synced
    previous_provider_status = kyc.provider_status
    changed = False
    update_fields = ["updated_at"]
    if next_status != kyc.provider_status:
        kyc.provider_status = next_status
        update_fields.append("provider_status")
        changed = True
    if liveness_status and liveness_status != kyc.liveness_status:
        kyc.liveness_status = liveness_status
        update_fields.append("liveness_status")
        changed = True
    if liveness_score is not None and liveness_score != kyc.liveness_score:
        kyc.liveness_score = liveness_score
        update_fields.append("liveness_score")
        changed = True
    if changed:
        kyc.save(update_fields=list(dict.fromkeys(update_fields)))
        _emit_kyc_status_changed(
            kyc,
            next_status,
            previous_provider_status=previous_provider_status,
        )
    return changed


class KycSessionView(APIView):
    """Start a Didit hosted session. Documents are collected by Didit, not stored here."""

    permission_classes = [IsMerchantOrInvestor]

    def post(self, request):
        role = str(request.data.get("role") or "").lower()
        if role == "merchant":
            if not request.user.has_merchant:
                return Response({"detail": "Merchant profile required for KYB."}, status=403)
            kind = "kyb"
            workflow_id = settings.DIDIT_KYB_WORKFLOW_ID or DEFAULT_KYB_WORKFLOW_ID
        elif role == "investor":
            if not request.user.has_investor:
                return Response({"detail": "Investor profile required for KYC."}, status=403)
            kind = "kyc"
            workflow_id = settings.DIDIT_KYC_WORKFLOW_ID
        else:
            return Response({"detail": "role must be merchant or investor."}, status=400)
        kyc, _ = KycRecord.objects.get_or_create(user=request.user, verification_kind=kind)
        if kyc.is_fully_approved:
            return Response({"detail": "Verification is already approved."}, status=400)
        callback = f"{settings.FRONTEND_BASE_URL.rstrip('/')}/kyc/return"
        try:
            session = didit.create_session(
                user_id=str(request.user.id),
                workflow_id=workflow_id,
                callback_url=callback,
            )
        except RuntimeError as exc:
            return Response({"detail": str(exc)}, status=502)

        update_fields = [
            "verification_kind",
            "provider_session_id",
            "provider_status",
            "provider_expires_at",
            "updated_at",
        ]
        # AUDIT-012: new session (or kind change) invalidates prior admin approval.
        session_changed = bool(kyc.provider_session_id) and kyc.provider_session_id != session.session_id
        kind_changed = bool(kyc.verification_kind) and kyc.verification_kind != kind
        if kind_changed or session_changed:
            kyc.admin_status = ReviewStatus.PENDING
            kyc.reviewed_by = None
            kyc.reviewed_at = None
            kyc.admin_decision_session_id = ""
            update_fields.extend(
                ["admin_status", "reviewed_by", "reviewed_at", "admin_decision_session_id"]
            )
        kyc.verification_kind = kind
        kyc.provider_session_id = session.session_id
        kyc.provider_status = session.status or ReviewStatus.PROCESSING
        from datetime import timedelta

        kyc.provider_expires_at = timezone.now() + timedelta(hours=48)
        kyc.save(update_fields=update_fields)
        return Response(
            {
                "session_id": session.session_id,
                "url": session.url,
                "status": kyc.provider_status,
                "kind": kind,
                "mode": settings.DIDIT_MODE,
            }
        )


class KycStatusView(APIView):
    permission_classes = [IsMerchantOrInvestor]

    def get(self, request):
        kind = _role_to_kind(request.user, str(request.query_params.get("role") or ""))
        kyc = _kyc_for_user(request.user, kind)
        if not kyc:
            return Response(
                {
                    "verification_kind": kind,
                    "provider_session_id": "",
                    "provider_status": "pending",
                    "admin_status": "pending",
                    "is_fully_approved": False,
                    "reviewed_at": None,
                    "liveness_status": "",
                    "liveness_score": None,
                    "mode": settings.DIDIT_MODE,
                }
            )
        # Unstick cancelled / abandoned / declined sessions when the webhook never arrived.
        _apply_provider_sync(kyc)
        return Response(KycStatusSerializer(kyc).data)


class KycCancelView(APIView):
    """Mark an open Didit session as cancelled so the user can restart immediately."""

    permission_classes = [IsMerchantOrInvestor]

    def post(self, request):
        kind = _role_to_kind(request.user, str(request.data.get("role") or ""))
        if not kind:
            return Response({"detail": "role must be merchant or investor."}, status=400)
        if kind == "kyb" and not request.user.has_merchant:
            return Response({"detail": "Merchant profile required for KYB."}, status=403)
        if kind == "kyc" and not request.user.has_investor:
            return Response({"detail": "Investor profile required for KYC."}, status=403)

        kyc = _kyc_for_user(request.user, kind)
        if not kyc:
            return Response(
                {
                    "verification_kind": kind,
                    "provider_session_id": "",
                    "provider_status": "pending",
                    "admin_status": "pending",
                    "is_fully_approved": False,
                    "reviewed_at": None,
                    "liveness_status": "",
                    "liveness_score": None,
                    "mode": settings.DIDIT_MODE,
                }
            )
        if kyc.is_fully_approved:
            return Response({"detail": "Verification is already approved."}, status=400)
        if kyc.provider_status == ReviewStatus.APPROVED:
            return Response(
                {"detail": "Didit already approved this check. Waiting on Forfaitify review."},
                status=400,
            )

        # Prefer live Didit status (Abandoned / Declined / Expired) when available.
        synced = _apply_provider_sync(kyc, force=True)
        if synced and kyc.provider_status not in didit.OPEN_PROVIDER_STATUSES:
            return Response(KycStatusSerializer(kyc).data)

        if kyc.provider_status in didit.OPEN_PROVIDER_STATUSES:
            kyc.provider_status = ReviewStatus.PENDING
            kyc.save(update_fields=["provider_status", "updated_at"])
            _emit_kyc_status_changed(kyc, ReviewStatus.PENDING)
        return Response(KycStatusSerializer(kyc).data)


class DiditWebhookView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        body = request.body
        headers = {k: v for k, v in request.headers.items()}
        if not didit.verify_webhook_signature(headers, body):
            return Response({"detail": "Invalid signature."}, status=401)
        try:
            payload = json.loads(body.decode() or "{}")
        except json.JSONDecodeError:
            return Response({"detail": "Invalid JSON."}, status=400)
        # AUDIT-019 / AUDIT-004: event_id required; delivery + KYC mutate in ONE atomic.
        event_id = str(payload.get("event_id") or "").strip()
        if not event_id:
            return Response({"detail": "event_id is required."}, status=400)
        try:
            event = didit.parse_webhook(body)
        except Exception as exc:  # noqa: BLE001
            return Response({"detail": f"Unusable webhook: {exc}"}, status=400)

        # AUDIT-015 residual: verify-before-apply via Didit retrieve_session when live.
        verified_status = None
        verified_liveness = None
        verified_score = None
        if event.session_id and not str(event.session_id).startswith("stub-"):
            synced = None
            try:
                synced = didit.sync_provider_fields(event.session_id)
            except Exception as exc:  # noqa: BLE001 — transport / parse failures
                logger.warning(
                    "Didit retrieve_session failed session_id=%s err=%s",
                    event.session_id,
                    exc,
                )
                synced = None
            if synced is None and getattr(settings, "DIDIT_MODE", "test") == "live":
                return Response(
                    {"detail": "Didit session verify failed."},
                    status=502,
                )
            if synced is not None:
                verified_status, verified_liveness, verified_score = synced

        try:
            with transaction.atomic():
                # AUDIT-012: resolve KYC first; only consume event_id after a match.
                kyc = None
                if event.session_id:
                    kyc = (
                        KycRecord.objects.select_for_update()
                        .filter(provider_session_id=event.session_id)
                        .first()
                    )
                if kyc is None and event.vendor_data and event.kind in (
                    VerificationKind.KYC,
                    VerificationKind.KYB,
                ):
                    try:
                        user_id = uuid.UUID(str(event.vendor_data))
                    except ValueError:
                        logger.warning(
                            "Didit webhook ignored: vendor_data is not a UUID session_id=%s vendor_data=%s status=%s",
                            event.session_id or "-",
                            event.vendor_data,
                            event.review_status,
                        )
                        user_id = None
                    if user_id is not None:
                        kyc = (
                            KycRecord.objects.select_for_update()
                            .filter(
                                user_id=user_id,
                                verification_kind=event.kind,
                            )
                            .first()
                        )
                if kyc is None:
                    logger.info(
                        "Didit webhook acknowledged with no matching KYC record session_id=%s vendor_data=%s kind=%s status=%s",
                        event.session_id or "-",
                        event.vendor_data or "-",
                        event.kind or "-",
                        event.review_status,
                    )
                    # Do not insert delivery — allow retry when KYC row appears.
                    return Response({"ok": True, "detail": "unmatched"})
                if (
                    kyc.provider_session_id
                    and event.session_id
                    and kyc.provider_session_id != event.session_id
                ):
                    logger.warning(
                        "Didit session mismatch user=%s existing=%s event=%s",
                        kyc.user_id,
                        kyc.provider_session_id,
                        event.session_id,
                    )
                    return Response({"ok": True, "detail": "session_mismatch"})
                DiditWebhookDelivery.objects.create(event_id=event_id[:64])
                previous_provider_status = kyc.provider_status
                update_fields = [
                    "provider_status",
                    "raw_webhook_payload",
                    "updated_at",
                ]
                # Prefer verified retrieve_session status over untrusted webhook body.
                kyc.provider_status = verified_status or event.review_status
                if event.session_id and not kyc.provider_session_id:
                    kyc.provider_session_id = event.session_id
                    update_fields.append("provider_session_id")
                kyc.raw_webhook_payload = event.raw
                liveness_status = verified_liveness or event.liveness_status
                if liveness_status:
                    kyc.liveness_status = liveness_status
                    update_fields.append("liveness_status")
                liveness_score = (
                    verified_score if verified_score is not None else event.liveness_score
                )
                if liveness_score is not None:
                    kyc.liveness_score = liveness_score
                    update_fields.append("liveness_score")
                # Never auto-approve admin_status (Didit → then admin, in that order).
                kyc.save(update_fields=update_fields)
        except IntegrityError:
            return Response({"ok": True, "duplicate": True})

        _emit_kyc_status_changed(
            kyc,
            event.review_status,
            previous_provider_status=previous_provider_status,
        )
        return Response({"ok": True})


class AdminMerchantListView(generics.ListAPIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("merchants.read",)
    serializer_class = AdminMerchantSerializer

    def get_queryset(self):
        qs = MerchantProfile.objects.select_related("user").prefetch_related("user__kyc_records")
        status_q = self.request.query_params.get("account_status")
        if status_q:
            qs = qs.filter(account_status=status_q)
        return qs


class AdminMerchantDetailView(generics.RetrieveAPIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("merchants.read",)
    serializer_class = AdminMerchantSerializer
    queryset = MerchantProfile.objects.select_related("user").prefetch_related("user__kyc_records")


class AdminMerchantKycView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("merchants.kyc",)

    def patch(self, request, pk):
        from common.permissions import HasAdminCapability, user_has_admin_capability

        if not user_has_admin_capability(request.user, "merchants.kyc"):
            return Response({"detail": HasAdminCapability.message}, status=403)
        ser = AdminKycDecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        merchant = MerchantProfile.objects.select_related("user").get(pk=pk)
        kyc, _ = KycRecord.objects.get_or_create(user=merchant.user, verification_kind="kyb")
        next_status = ser.validated_data["admin_status"]
        if next_status == ReviewStatus.APPROVED and kyc.provider_status != ReviewStatus.APPROVED:
            return Response(
                {
                    "detail": "Didit KYB must be approved before an admin can approve this merchant.",
                    "code": "didit_required",
                    "provider_status": kyc.provider_status,
                },
                status=400,
            )
        if next_status == ReviewStatus.REJECTED and not (ser.validated_data.get("reason") or "").strip():
            return Response({"detail": "A rejection reason is required.", "code": "reason_required"}, status=400)
        kyc.admin_status = next_status
        kyc.admin_notes = (ser.validated_data.get("reason") or "").strip()
        kyc.reviewed_by = request.user
        kyc.reviewed_at = timezone.now()
        # AUDIT-012: bind admin decision to the Didit session under review.
        if next_status == ReviewStatus.APPROVED:
            kyc.admin_decision_session_id = kyc.provider_session_id or ""
        elif next_status == ReviewStatus.REJECTED:
            kyc.admin_decision_session_id = ""
        kyc.save()
        from notifications.emit import emit
        from notifications.keys import key

        emit(
            event_type="kyc.status.changed",
            user=merchant.user,
            notify_admins=True,
            role_scope="merchant",
            notification={
                "category": "securityAlerts",
                "kind": "send",
                "title": "KYC decision updated",
                "body": f"Admin status is now {kyc.admin_status}.",
                "href": "/merchant/settings",
            },
            invalidate=[
                key("kyc"),
                key("adminMerchant", str(merchant.id)),
                key("adminMerchants"),
                key("notifications"),
            ],
            email=False,
        )
        return Response(KycStatusSerializer(kyc).data)


class AdminMerchantStatusView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("merchants.status",)

    def patch(self, request, pk):
        ser = AccountStatusSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        merchant = MerchantProfile.objects.get(pk=pk)
        merchant.account_status = ser.validated_data["account_status"]
        merchant.save(update_fields=["account_status", "updated_at"])
        return Response(AdminMerchantSerializer(merchant).data)


class AdminInvestorListView(generics.ListAPIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("investors.read",)
    serializer_class = AdminInvestorSerializer

    def get_queryset(self):
        return InvestorProfile.objects.select_related("user").prefetch_related("user__kyc_records")


class AdminInvestorDetailView(generics.RetrieveAPIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("investors.read",)
    serializer_class = AdminInvestorSerializer
    queryset = InvestorProfile.objects.select_related("user").prefetch_related("user__kyc_records")


class AdminInvestorKycView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("investors.kyc",)

    def patch(self, request, pk):
        from common.permissions import HasAdminCapability, user_has_admin_capability

        if not user_has_admin_capability(request.user, "investors.kyc"):
            return Response({"detail": HasAdminCapability.message}, status=403)
        ser = AdminKycDecisionSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        investor = InvestorProfile.objects.select_related("user").get(pk=pk)
        kyc, _ = KycRecord.objects.get_or_create(user=investor.user, verification_kind="kyc")
        next_status = ser.validated_data["admin_status"]
        if next_status == ReviewStatus.APPROVED and kyc.provider_status != ReviewStatus.APPROVED:
            return Response(
                {
                    "detail": "Didit KYC must be approved before an admin can approve this investor.",
                    "code": "didit_required",
                    "provider_status": kyc.provider_status,
                },
                status=400,
            )
        if next_status == ReviewStatus.REJECTED and not (ser.validated_data.get("reason") or "").strip():
            return Response({"detail": "A rejection reason is required.", "code": "reason_required"}, status=400)
        kyc.admin_status = next_status
        kyc.admin_notes = (ser.validated_data.get("reason") or "").strip()
        kyc.reviewed_by = request.user
        kyc.reviewed_at = timezone.now()
        if next_status == ReviewStatus.APPROVED:
            kyc.admin_decision_session_id = kyc.provider_session_id or ""
        elif next_status == ReviewStatus.REJECTED:
            kyc.admin_decision_session_id = ""
        kyc.save()
        from notifications.emit import emit
        from notifications.keys import key

        emit(
            event_type="kyc.status.changed",
            user=investor.user,
            notify_admins=True,
            role_scope="investor",
            notification={
                "category": "securityAlerts",
                "kind": "send",
                "title": "KYC decision updated",
                "body": f"Admin status is now {kyc.admin_status}.",
                "href": "/investor/settings",
            },
            invalidate=[
                key("kyc"),
                key("adminInvestor", str(investor.id)),
                key("adminInvestors"),
                key("notifications"),
            ],
            email=False,
        )
        return Response(KycStatusSerializer(kyc).data)


class AdminInvestorStatusView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("investors.status",)

    def patch(self, request, pk):
        ser = AccountStatusSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        investor = InvestorProfile.objects.get(pk=pk)
        investor.account_status = ser.validated_data["account_status"]
        investor.save(update_fields=["account_status", "updated_at"])
        return Response(AdminInvestorSerializer(investor).data)
