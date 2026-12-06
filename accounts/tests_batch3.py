"""Batch 3: AUDIT-017/019/020/026/031 (+ related)."""

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from accounts.auth_cookies import CSRF_COOKIE_NAME, REFRESH_COOKIE_NAME
from accounts.models import InvestorProfile, MerchantProfile
from balances.services import get_or_create_balance
from invoices.models import Invoice
from invoices.services import _assert_merchant_pool_exposure, fund_invoice
from kyc.models import DiditWebhookDelivery, KycRecord, ReviewStatus, VerificationKind
from pools.models import Pool, PoolPosition
from utils import didit

User = get_user_model()


@override_settings(FORFAITIFY_MODE="test", AUTH_STUB_MODE=True, DEBUG=True)
class AuthCookieTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="auth@example.com",
            password="password12",
            is_active=True,
            email_verified=True,
        )
        MerchantProfile.objects.create(user=self.user, business_name="Acme")

    def test_login_sets_httponly_refresh_cookie(self):
        res = self.client.post(
            "/api/v1/auth/login",
            {"email": "auth@example.com", "password": "password12", "role": "merchant"},
            format="json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("access", res.data)
        self.assertIn(REFRESH_COOKIE_NAME, res.cookies)
        cookie = res.cookies[REFRESH_COOKIE_NAME]
        self.assertTrue(cookie["httponly"])

    def test_refresh_from_cookie(self):
        login = self.client.post(
            "/api/v1/auth/login",
            {"email": "auth@example.com", "password": "password12", "role": "merchant"},
            format="json",
        )
        self.assertNotIn("refresh", login.data)
        refresh = login.cookies[REFRESH_COOKIE_NAME].value
        csrf = login.cookies[CSRF_COOKIE_NAME].value
        self.client.cookies[REFRESH_COOKIE_NAME] = refresh
        self.client.cookies[CSRF_COOKIE_NAME] = csrf
        # AUDIT-036: double-submit CSRF required when refresh cookie is present.
        res = self.client.post(
            "/api/v1/auth/refresh",
            {},
            format="json",
            HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("access", res.data)
        self.assertNotIn("refresh", res.data)

    def test_refresh_without_csrf_rejected(self):
        login = self.client.post(
            "/api/v1/auth/login",
            {"email": "auth@example.com", "password": "password12", "role": "merchant"},
            format="json",
        )
        refresh = login.cookies[REFRESH_COOKIE_NAME].value
        self.client.cookies[REFRESH_COOKIE_NAME] = refresh
        res = self.client.post("/api/v1/auth/refresh", {}, format="json")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.data.get("code"), "csrf_failed")

    def test_refresh_body_alone_rejected(self):
        login = self.client.post(
            "/api/v1/auth/login",
            {"email": "auth@example.com", "password": "password12", "role": "merchant"},
            format="json",
        )
        refresh = login.cookies[REFRESH_COOKIE_NAME].value
        # Clear cookie jar — body-only must not work (AUDIT-017).
        self.client.cookies.clear()
        res = self.client.post(
            "/api/v1/auth/refresh", {"refresh": refresh}, format="json"
        )
        self.assertEqual(res.status_code, 400)


@override_settings(
    FORFAITIFY_MODE="test",
    AUTH_STUB_MODE=True,
    DIDIT_WEBHOOK_SECRET="didit-secret",
)
class DiditWebhookBatch3Tests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="kyc@example.com", password="password12", is_active=True
        )
        self.kyc = KycRecord.objects.create(
            user=self.user,
            verification_kind=VerificationKind.KYC,
            provider_status=ReviewStatus.PENDING,
        )
        self.kyb = KycRecord.objects.create(
            user=self.user,
            verification_kind=VerificationKind.KYB,
            provider_status=ReviewStatus.PENDING,
        )

    def _signed(self, payload: dict) -> tuple[bytes, dict]:
        body = json.dumps(payload).encode()
        # Reuse didit signing if available; otherwise patch verify.
        return body, {"X-Signature-Simple": "didit-secret"}

    @patch("utils.didit.verify_webhook_signature", return_value=True)
    def test_missing_event_id_rejected(self, _verify):
        body = json.dumps(
            {
                "session_id": "sess-1",
                "vendor_data": str(self.user.id),
                "status": "Approved",
                "session_kind": "kyc",
            }
        ).encode()
        res = self.client.post(
            "/api/v1/webhooks/didit",
            data=body,
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 400)

    @patch("utils.didit.verify_webhook_signature", return_value=True)
    def test_duplicate_event_id_noop(self, _verify):
        payload = {
            "event_id": "evt-dup-1",
            "session_id": "sess-kyc-1",
            "vendor_data": str(self.user.id),
            "status": "Approved",
            "session_kind": "kyc",
        }
        body = json.dumps(payload).encode()
        r1 = self.client.post(
            "/api/v1/webhooks/didit", data=body, content_type="application/json"
        )
        self.assertEqual(r1.status_code, 200)
        self.kyc.refresh_from_db()
        self.assertEqual(self.kyc.provider_status, ReviewStatus.APPROVED)

        payload["status"] = "Declined"
        body2 = json.dumps(payload).encode()
        r2 = self.client.post(
            "/api/v1/webhooks/didit", data=body2, content_type="application/json"
        )
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.data.get("duplicate"))
        self.kyc.refresh_from_db()
        self.assertEqual(self.kyc.provider_status, ReviewStatus.APPROVED)
        self.assertEqual(DiditWebhookDelivery.objects.filter(event_id="evt-dup-1").count(), 1)

    @patch("utils.didit.verify_webhook_signature", return_value=True)
    def test_vendor_fallback_is_kind_scoped(self, _verify):
        payload = {
            "event_id": "evt-kind-1",
            "vendor_data": str(self.user.id),
            "status": "Approved",
            "session_kind": "kyb",
        }
        body = json.dumps(payload).encode()
        res = self.client.post(
            "/api/v1/webhooks/didit", data=body, content_type="application/json"
        )
        self.assertEqual(res.status_code, 200)
        self.kyb.refresh_from_db()
        self.kyc.refresh_from_db()
        self.assertEqual(self.kyb.provider_status, ReviewStatus.APPROVED)
        self.assertEqual(self.kyc.provider_status, ReviewStatus.PENDING)

    def test_parse_webhook_sets_kind(self):
        body = json.dumps(
            {
                "session_id": "s1",
                "vendor_data": "u1",
                "status": "Approved",
                "session_kind": "kyb",
            }
        ).encode()
        event = didit.parse_webhook(body)
        self.assertEqual(event.kind, "kyb")


@override_settings(FORFAITIFY_MODE="test", AUTH_STUB_MODE=True, CELERY_TASK_ALWAYS_EAGER=True)
class ExposureLimitTests(TestCase):
    def setUp(self):
        self.merchant_user = User.objects.create_user(
            email="m@example.com", password="password12", is_active=True
        )
        self.merchant = MerchantProfile.objects.create(
            user=self.merchant_user, business_name="Acme"
        )
        self.inv_user = User.objects.create_user(
            email="funder@example.com", password="password12", is_active=True
        )
        self.investor = InvestorProfile.objects.create(user=self.inv_user)
        self.pool = Pool.objects.create(
            name="Prime",
            type=Pool.Type.CENTRALIZED,
            auto_funding=True,
            allow_public=True,
            exposure_limit_percent=Decimal("15.00"),
        )
        PoolPosition.objects.create(
            pool=self.pool, investor=self.investor, principal_cents=1_000_000
        )

    def test_merchant_exposure_cap_rejects_oversize_loan(self):
        # Cap = 15% of 1_000_000 = 150_000
        with self.assertRaises(ValidationError) as ctx:
            _assert_merchant_pool_exposure(self.pool, self.merchant, 200_000)
        self.assertEqual(ctx.exception.detail.get("code"), "exposure_limit")

    def test_fund_invoice_enforces_exposure(self):
        invoice = Invoice.objects.create(
            merchant=self.merchant,
            code="IN-EXPOSE1",
            buyer_name="Buyer",
            total_amount_cents=300_000,
            loan_amount_cents=200_000,
            review_status=Invoice.ReviewStatus.APPROVED,
            pool=self.pool,
            insurance_status=Invoice.InsuranceStatus.VERIFIED,
        )
        with patch("invoices.services.ensure_signatures_complete"), patch(
            "invoices.services.ensure_parties_verified"
        ):
            with self.assertRaises(ValidationError):
                fund_invoice(invoice, self.pool)


@override_settings(FORFAITIFY_MODE="test", CELERY_TASK_ALWAYS_EAGER=True)
class EmailRetryScopeTests(TestCase):
    def test_render_failure_does_not_retry_as_transport(self):
        from notifications.models import EmailDelivery
        from notifications.tasks import send_email

        delivery = EmailDelivery.objects.create(
            idempotency_key="email-test-1",
            to_email="a@example.com",
            event_type="test",
            status=EmailDelivery.Status.PENDING,
        )
        with patch(
            "notifications.tasks.render_email", side_effect=TypeError("bad template")
        ):
            result = send_email(
                delivery_id=str(delivery.id),
                email_bucket="merchant",
                to_email="a@example.com",
                title="Hi",
                body="Body",
            )
        self.assertEqual(result["status"], "failed")
        delivery.refresh_from_db()
        self.assertEqual(delivery.status, EmailDelivery.Status.FAILED)
