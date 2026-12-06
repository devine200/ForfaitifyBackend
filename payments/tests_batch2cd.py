"""Batch 2C+2D: beat schedules, epoch roll, intent expiry, fees, owner fund, payout holds."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import InvestorProfile, MerchantProfile
from balances.models import BalanceTransaction
from balances.services import get_or_create_balance, record_fee
from epochs.models import Epoch
from epochs.tasks import roll_epochs_task
from invoices.models import Invoice
from payments.expiry import intent_expiry_at
from payments.models import PaymentIntent, PayoutMethod
from payments.tasks import expire_payment_intents
from pools.models import Pool
from pools.services import ensure_current_epoch

User = get_user_model()


@override_settings(FORFAITIFY_MODE="test", CELERY_TASK_ALWAYS_EAGER=True)
class BeatScheduleTests(TestCase):
    def test_schedule_includes_roll_and_expire(self):
        from django.conf import settings

        keys = set(settings.CELERY_BEAT_SCHEDULE.keys())
        self.assertIn("roll-epochs", keys)
        self.assertIn("expire-payment-intents", keys)
        self.assertIn("reconcile-processing-payouts", keys)
        self.assertEqual(
            settings.CELERY_BEAT_SCHEDULE["roll-epochs"]["task"],
            "epochs.tasks.roll_epochs_task",
        )
        self.assertEqual(
            settings.CELERY_BEAT_SCHEDULE["expire-payment-intents"]["task"],
            "payments.tasks.expire_payment_intents",
        )
        self.assertEqual(
            settings.CELERY_BEAT_SCHEDULE["reconcile-processing-payouts"]["task"],
            "payments.tasks.reconcile_processing_payouts",
        )


@override_settings(FORFAITIFY_MODE="test", CELERY_TASK_ALWAYS_EAGER=True)
class EpochRollTests(TestCase):
    def setUp(self):
        self.pool = Pool.objects.create(
            name="EpochPool",
            type=Pool.Type.CENTRALIZED,
            auto_funding=True,
            allow_public=True,
        )

    def test_catch_up_advances_to_closed_and_opens_next(self):
        past = timezone.now() - timedelta(days=1)
        epoch = Epoch.objects.create(
            pool=self.pool,
            index=1,
            starts_at=past - timedelta(days=14),
            ends_at=past,
            state=Epoch.State.FUNDING_OPEN,
        )
        result = roll_epochs_task()
        epoch.refresh_from_db()
        self.assertEqual(epoch.state, Epoch.State.CLOSED)
        self.assertGreaterEqual(result["advanced"], 4)
        open_epoch = self.pool.epochs.exclude(state=Epoch.State.CLOSED).first()
        self.assertIsNotNone(open_epoch)
        self.assertEqual(open_epoch.index, 2)

    def test_ensure_current_epoch_idempotent_under_lock(self):
        a = ensure_current_epoch(self.pool)
        b = ensure_current_epoch(self.pool)
        self.assertEqual(a.id, b.id)
        self.assertEqual(self.pool.epochs.count(), 1)


@override_settings(FORFAITIFY_MODE="test", CELERY_TASK_ALWAYS_EAGER=True)
class IntentExpiryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="exp@example.com", password="password12", is_active=True
        )
        MerchantProfile.objects.create(user=self.user, business_name="ExpCo")
        bal = get_or_create_balance(self.user)
        bal.available_cents = 500_000
        bal.save(update_fields=["available_cents", "updated_at"])

    def test_expire_releases_withdrawal_hold(self):
        from balances.services import debit_available

        intent = PaymentIntent.objects.create(
            user=self.user,
            kind=PaymentIntent.Kind.WITHDRAWAL,
            amount_cents=10_000,
            currency="NGN",
            status=PaymentIntent.Status.PENDING,
            processor="dummy",
            processor_ref="dummy_wdr_exp",
            requires_admin_review=True,
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        debit_available(
            self.user,
            10_000,
            tx_type=BalanceTransaction.Type.WITHDRAWAL,
            destination_label="test",
            payment_intent=intent,
            idempotency_key=f"wdr-hold-{intent.id}",
            hold=True,
        )
        bal = get_or_create_balance(self.user)
        self.assertEqual(bal.held_cents, 10_000)

        result = expire_payment_intents()
        intent.refresh_from_db()
        bal.refresh_from_db()
        self.assertEqual(intent.status, PaymentIntent.Status.EXPIRED)
        self.assertEqual(bal.held_cents, 0)
        self.assertGreaterEqual(result["expired"], 1)

    def test_warn_before_expire(self):
        intent = PaymentIntent.objects.create(
            user=self.user,
            kind=PaymentIntent.Kind.DEPOSIT,
            amount_cents=5_000,
            currency="NGN",
            status=PaymentIntent.Status.PENDING,
            processor="dummy",
            processor_ref="dummy_dep_warn",
            expires_at=timezone.now() + timedelta(minutes=30),  # within 1h warn lead
        )
        result = expire_payment_intents()
        intent.refresh_from_db()
        self.assertEqual(intent.status, PaymentIntent.Status.PENDING)
        self.assertTrue((intent.meta or {}).get("expiry_warned_at"))
        self.assertGreaterEqual(result["warned"], 1)

    def test_checkout_ttl_is_two_hours(self):
        before = timezone.now()
        expires = intent_expiry_at(PaymentIntent.Kind.DEPOSIT)
        delta = expires - before
        self.assertAlmostEqual(delta.total_seconds(), 2 * 3600, delta=5)

    def test_hold_ttl_is_twenty_four_hours(self):
        before = timezone.now()
        expires = intent_expiry_at(PaymentIntent.Kind.WITHDRAWAL)
        delta = expires - before
        self.assertAlmostEqual(delta.total_seconds(), 24 * 3600, delta=5)


@override_settings(FORFAITIFY_MODE="test", CELERY_TASK_ALWAYS_EAGER=True)
class RecordFeeAtomicTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="fee@example.com", password="password12", is_active=True
        )
        bal = get_or_create_balance(self.user)
        bal.available_cents = 100_000
        bal.save(update_fields=["available_cents", "updated_at"])

    def test_idempotent_fee_debit(self):
        record_fee(
            self.user,
            1_000,
            idempotency_key="fee-once",
            debit=True,
        )
        record_fee(
            self.user,
            1_000,
            idempotency_key="fee-once",
            debit=True,
        )
        bal = get_or_create_balance(self.user)
        self.assertEqual(bal.available_cents, 99_000)
        self.assertEqual(
            BalanceTransaction.objects.filter(idempotency_key="fee-once").count(),
            1,
        )


@override_settings(
    FORFAITIFY_MODE="test",
    AUTH_STUB_MODE=True,
    PAYMENT_PROCESSOR="dummy",
    PAYMENT_DUMMY_INSTANT_SETTLE=True,
    CELERY_TASK_ALWAYS_EAGER=True,
)
class OwnerFundStableKeyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="owner@example.com",
            password="password12",
            is_active=True,
            email_verified=True,
        )
        self.investor = InvestorProfile.objects.create(user=self.user)
        from kyc.models import KycRecord, ReviewStatus

        KycRecord.objects.create(
            user=self.user,
            verification_kind="kyc",
            provider_status=ReviewStatus.APPROVED,
            admin_status=ReviewStatus.APPROVED,
            provider_session_id="sess-test",
            admin_decision_session_id="sess-test",
        )
        merchant_user = User.objects.create_user(
            email="mowner@example.com", password="password12", is_active=True
        )
        self.merchant = MerchantProfile.objects.create(
            user=merchant_user, business_name="M"
        )
        self.pool = Pool.objects.create(
            name="Manual",
            type=Pool.Type.CUSTOM,
            auto_funding=False,
            allow_public=False,
            owner_investor=self.investor,
        )
        self.invoice = Invoice.objects.create(
            code="IN-OWN01",
            name="Own",
            merchant=self.merchant,
            pool=self.pool,
            total_amount_cents=100_000,
            loan_amount_cents=80_000,
            repayment_amount_cents=88_000,
            review_status=Invoice.ReviewStatus.APPROVED,
            insurance_status=Invoice.InsuranceStatus.VERIFIED,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    @patch("invoices.services.ensure_parties_verified")
    @patch("invoices.services.ensure_signatures_complete")
    def test_stable_key_and_single_success(self, _sig, _kyc):
        res = self.client.post(
            f"/api/v1/investor/invoices/{self.invoice.id}/owner-fund",
            {},
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"inv-fund-{self.invoice.id}",
        )
        self.assertIn(res.status_code, (200, 201))
        first_id = res.data["id"]
        res2 = self.client.post(
            f"/api/v1/investor/invoices/{self.invoice.id}/owner-fund",
            {},
            format="json",
            HTTP_IDEMPOTENCY_KEY=f"inv-fund-{self.invoice.id}",
        )
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.data["id"], first_id)
        self.assertEqual(
            PaymentIntent.objects.filter(
                invoice=self.invoice, kind=PaymentIntent.Kind.INVOICE_FUND
            ).count(),
            1,
        )


@override_settings(FORFAITIFY_MODE="test", CELERY_TASK_ALWAYS_EAGER=True)
class InvoicePayoutHoldKeyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="payout@example.com", password="password12", is_active=True
        )
        self.merchant = MerchantProfile.objects.create(
            user=self.user, business_name="PayCo"
        )
        bal = get_or_create_balance(self.user)
        bal.available_cents = 200_000
        bal.save(update_fields=["available_cents", "updated_at"])
        self.invoice = Invoice.objects.create(
            code="IN-PAY01",
            name="Pay",
            merchant=self.merchant,
            total_amount_cents=100_000,
            loan_amount_cents=80_000,
            repayment_amount_cents=88_000,
            funded_amount_cents=80_000,
            finance_step=Invoice.FinanceStep.FINANCE_FUNDED,
            payout_status=Invoice.PayoutStatus.READY,
        )
        # Seed funding credit so remaining cents works.
        BalanceTransaction.objects.create(
            balance=get_or_create_balance(self.user),
            type=BalanceTransaction.Type.FUNDING,
            status=BalanceTransaction.Status.SUCCESSFUL,
            amount_cents=80_000,
            invoice=self.invoice,
            idempotency_key=f"fund-{self.invoice.id}",
        )
        self.method = PayoutMethod.objects.create(
            user=self.user, label="Bank", account_ref="1234567890"
        )

    @patch("utils.payments.create_withdrawal")
    def test_hold_key_uses_intent_id(self, mock_wdr):
        from types import SimpleNamespace

        from invoices.services import withdraw_funding

        mock_wdr.return_value = SimpleNamespace(
            success=True,
            processor="dummy",
            processor_ref="dummy_xfer_1",
            status="pending",
            raw={},
            message="",
            checkout_url="",
        )
        withdraw_funding(self.invoice, self.method)
        intent = PaymentIntent.objects.filter(
            invoice=self.invoice, kind=PaymentIntent.Kind.INVOICE_PAYOUT
        ).latest("created_at")
        self.assertTrue(
            BalanceTransaction.objects.filter(
                idempotency_key=f"inv-withdraw-hold-{intent.id}"
            ).exists()
        )
        self.assertFalse(
            BalanceTransaction.objects.filter(
                idempotency_key=f"inv-withdraw-hold-{self.invoice.id}"
            ).exists()
        )
