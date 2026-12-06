"""Phase 2A: Didit → admin order, no auto-admin, admin review hrefs."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import InvestorProfile, MerchantProfile
from kyc.models import KycRecord, ReviewStatus
from kyc.views import _admin_review_href, _emit_kyc_status_changed
from notifications.models import Notification

User = get_user_model()


@override_settings(
    FORFAITIFY_MODE="test",
    DIDIT_MODE="test",
    KYC_ADMIN_REVIEW_EMAIL=False,
    PAYMENT_WEBHOOK_SECRET="test-secret",
    AUTH_STUB_MODE=True,
    COSIGN_MODE="stub",
)
class KycDualGateTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="merchant@example.com",
            password="password12",
            full_name="Mer Chant",
            is_active=True,
        )
        self.merchant = MerchantProfile.objects.create(user=self.user, business_name="Acme")
        self.admin = User.objects.create_user(
            email="admin@example.com",
            password="password12",
            full_name="Admin",
            is_admin=True,
            is_staff=True,
            is_superuser=True,
            is_active=True,
        )
        self.kyc = KycRecord.objects.create(
            user=self.user,
            verification_kind="kyb",
            provider_status=ReviewStatus.PENDING,
            admin_status=ReviewStatus.PENDING,
            provider_session_id="sess-1",
        )
        self.client = APIClient()

    def test_admin_href_points_at_merchant_detail(self):
        href = _admin_review_href(self.kyc)
        self.assertEqual(href, f"/admin/merchants/{self.merchant.id}")

    def test_investor_href(self):
        inv_user = User.objects.create_user(email="inv@example.com", password="password12")
        investor = InvestorProfile.objects.create(user=inv_user)
        kyc = KycRecord.objects.create(
            user=inv_user,
            verification_kind="kyc",
            provider_status=ReviewStatus.APPROVED,
            admin_status=ReviewStatus.PENDING,
        )
        self.assertEqual(_admin_review_href(kyc), f"/admin/investors/{investor.id}")

    def test_emit_ready_for_review_notifies_admins_in_app(self):
        self.kyc.provider_status = ReviewStatus.APPROVED
        self.kyc.admin_status = ReviewStatus.PENDING
        self.kyc.save(update_fields=["provider_status", "admin_status", "updated_at"])
        Notification.objects.all().delete()
        _emit_kyc_status_changed(
            self.kyc,
            ReviewStatus.APPROVED,
            previous_provider_status=ReviewStatus.PENDING,
        )
        admin_notes = Notification.objects.filter(
            user=self.admin,
            role_scope=Notification.RoleScope.ADMIN,
            title__icontains="ready for admin review",
        )
        self.assertTrue(admin_notes.exists())
        note = admin_notes.first()
        self.assertEqual(note.href, f"/admin/merchants/{self.merchant.id}")

    def test_no_second_admin_notify_when_already_provider_approved(self):
        self.kyc.provider_status = ReviewStatus.APPROVED
        self.kyc.admin_status = ReviewStatus.PENDING
        self.kyc.save(update_fields=["provider_status", "admin_status", "updated_at"])
        Notification.objects.all().delete()
        _emit_kyc_status_changed(
            self.kyc,
            ReviewStatus.APPROVED,
            previous_provider_status=ReviewStatus.APPROVED,
        )
        self.assertFalse(
            Notification.objects.filter(
                user=self.admin,
                title__icontains="ready for admin review",
            ).exists()
        )

    def test_admin_cannot_approve_while_didit_pending(self):
        self.client.force_authenticate(self.admin)
        resp = self.client.patch(
            f"/api/v1/admin/merchants/{self.merchant.id}/kyc",
            {"admin_status": "approved"},
            format="json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.data.get("code"), "didit_required")


@override_settings(
    FORFAITIFY_MODE="test",
    AUTH_STUB_MODE=True,
    COSIGN_MODE="stub",
    PAYMENT_WEBHOOK_SECRET="test-secret",
)
class AuthStubGateTests(TestCase):
    def test_stub_allowed_in_test(self):
        from common.runtime import allow_auth_stub
        from utils.supabase_auth import sign_up

        self.assertTrue(allow_auth_stub())
        result = sign_up("stubuser@example.com", "password12")
        self.assertTrue(result.success)
        self.assertEqual(result.raw.get("otp"), "123456")

    @override_settings(AUTH_STUB_MODE=False, SUPABASE_URL="", SUPABASE_ANON_KEY="")
    def test_stub_refused_when_flag_off(self):
        from utils.supabase_auth import sign_up

        result = sign_up("nostub@example.com", "password12")
        self.assertFalse(result.success)
