"""Residual audit closures: 021/024/025 idempotency helpers."""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import MerchantProfile
from balances.services import get_or_create_balance
from kyc.models import KycRecord, ReviewStatus, VerificationKind
from payments.idempotency import create_payment_intent, existing_intent_response
from payments.models import PaymentIntent

User = get_user_model()


@override_settings(FORFAITIFY_MODE="test", AUTH_STUB_MODE=True, CELERY_TASK_ALWAYS_EAGER=True)
class DepositIdempotencyResidualTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            email="dep@example.com",
            password="password12",
            is_active=True,
            email_verified=True,
        )
        MerchantProfile.objects.create(user=self.user, business_name="Acme")
        KycRecord.objects.create(
            user=self.user,
            verification_kind=VerificationKind.KYB,
            provider_status=ReviewStatus.APPROVED,
            admin_status=ReviewStatus.APPROVED,
            provider_session_id="sess-test",
            admin_decision_session_id="sess-test",
        )
        bal = get_or_create_balance(self.user)
        bal.available_cents = 0
        bal.save(update_fields=["available_cents", "updated_at"])
        self.client.force_authenticate(self.user)

    def test_missing_idempotency_key_rejected(self):
        res = self.client.post(
            "/api/v1/payments/deposits",
            {"amount_cents": 1000, "role": "merchant"},
            format="json",
        )
        self.assertEqual(res.status_code, 400)

    def test_reuse_different_amount_conflict(self):
        key = "dep-residual-1"
        r1 = self.client.post(
            "/api/v1/payments/deposits",
            {"amount_cents": 1000, "role": "merchant", "idempotency_key": key},
            format="json",
        )
        self.assertIn(r1.status_code, (200, 201))
        r2 = self.client.post(
            "/api/v1/payments/deposits",
            {"amount_cents": 2000, "role": "merchant", "idempotency_key": key},
            format="json",
        )
        self.assertEqual(r2.status_code, 409)

    def test_create_payment_intent_race_returns_existing(self):
        intent, created = create_payment_intent(
            user=self.user,
            kind=PaymentIntent.Kind.DEPOSIT,
            amount_cents=500,
            currency="NGN",
            status=PaymentIntent.Status.PENDING,
            processor="dummy",
            processor_ref="r1",
            idempotency_key="race-key-1",
        )
        self.assertFalse(created)
        again, existed = create_payment_intent(
            user=self.user,
            kind=PaymentIntent.Kind.DEPOSIT,
            amount_cents=500,
            currency="NGN",
            status=PaymentIntent.Status.PENDING,
            processor="dummy",
            processor_ref="r2",
            idempotency_key="race-key-1",
        )
        self.assertTrue(existed)
        self.assertEqual(intent.id, again.id)

    def test_existing_intent_response_rejects_kind_mismatch(self):
        PaymentIntent.objects.create(
            user=self.user,
            kind=PaymentIntent.Kind.DEPOSIT,
            amount_cents=1000,
            currency="NGN",
            status=PaymentIntent.Status.PENDING,
            processor="dummy",
            processor_ref="ref-kind",
            idempotency_key="kind-key-1",
        )
        conflict = existing_intent_response(
            "kind-key-1",
            user_id=self.user.id,
            amount_cents=1000,
            kind=PaymentIntent.Kind.WITHDRAWAL,
        )
        self.assertIsNotNone(conflict)
        self.assertEqual(conflict.status_code, 409)
        ok = existing_intent_response(
            "kind-key-1",
            user_id=self.user.id,
            amount_cents=1000,
            kind=PaymentIntent.Kind.DEPOSIT,
        )
        self.assertIsNotNone(ok)
        self.assertEqual(ok.status_code, 200)
