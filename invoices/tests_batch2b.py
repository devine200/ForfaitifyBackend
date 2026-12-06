"""Batch 2B ledger integrity: AUDIT-009/010/011/012/013/021."""

from __future__ import annotations

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from accounts.models import InvestorProfile, MerchantProfile
from balances.models import BalanceTransaction
from balances.services import get_or_create_balance
from invoices.models import Invoice
from invoices.services import (
    fund_invoice,
    outstanding_principal_cents,
    repay_invoice,
    settle_buyer_payment,
)
from pools.models import Pool, PoolPosition
from pools.services import deposit_into_pool

User = get_user_model()


@override_settings(FORFAITIFY_MODE="test", AUTH_STUB_MODE=True, CELERY_TASK_ALWAYS_EAGER=True)
class PoolDepositIdempotencyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="inv@example.com", password="password12", is_active=True
        )
        self.investor = InvestorProfile.objects.create(user=self.user)
        self.pool = Pool.objects.create(
            name="Prime",
            type=Pool.Type.CENTRALIZED,
            auto_funding=True,
            allow_public=True,
            min_deposit_cents=1000,
        )
        bal = get_or_create_balance(self.user)
        bal.available_cents = 1_000_000
        bal.save(update_fields=["available_cents", "updated_at"])

    def test_replay_does_not_inflate_principal(self):
        key = "pool-dep-test-1"
        p1 = deposit_into_pool(self.pool, self.investor, 50_000, idempotency_key=key)
        p2 = deposit_into_pool(self.pool, self.investor, 50_000, idempotency_key=key)
        self.assertEqual(p1.principal_cents, 50_000)
        self.assertEqual(p2.principal_cents, 50_000)
        self.assertEqual(
            BalanceTransaction.objects.filter(idempotency_key=key).count(),
            1,
        )

    def test_missing_idempotency_rejected(self):
        with self.assertRaises(ValidationError):
            deposit_into_pool(self.pool, self.investor, 50_000, idempotency_key=None)


@override_settings(FORFAITIFY_MODE="test", AUTH_STUB_MODE=True, CELERY_TASK_ALWAYS_EAGER=True)
class RepayPrincipalAndLedgerTests(TestCase):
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
        )
        PoolPosition.objects.create(pool=self.pool, investor=self.investor, principal_cents=500_000)
        self.invoice = Invoice.objects.create(
            code="IN-TEST01",
            name="Test",
            merchant=self.merchant,
            pool=self.pool,
            total_amount_cents=125_000,
            loan_amount_cents=100_000,
            repayment_amount_cents=110_000,
            funded_amount_cents=100_000,
            outstanding_cents=110_000,
            principal_repaid_cents=0,
            review_status=Invoice.ReviewStatus.APPROVED,
            finance_step=Invoice.FinanceStep.FINANCE_FUNDED,
            payout_status=Invoice.PayoutStatus.SETTLED,
        )

    def test_principal_repaid_tracks_principal_only(self):
        repay_invoice(self.invoice, 30_000, idempotency_key="repay-a", from_wallet=False)
        self.invoice.refresh_from_db()
        # First 30k of 110k outstanding with 100k principal left → all 30k is principal.
        self.assertEqual(self.invoice.principal_repaid_cents, 30_000)
        self.assertEqual(outstanding_principal_cents(self.invoice), 70_000)
        self.assertEqual(self.invoice.outstanding_cents, 80_000)

        repay_invoice(self.invoice, 50_000, idempotency_key="repay-b", from_wallet=False)
        self.invoice.refresh_from_db()
        # 50k: 50k still within remaining principal 70k → principal 80k total.
        self.assertEqual(self.invoice.principal_repaid_cents, 80_000)
        self.assertEqual(outstanding_principal_cents(self.invoice), 20_000)

    def test_idempotent_replay_does_not_redistribute(self):
        repay_invoice(self.invoice, 40_000, idempotency_key="repay-once", from_wallet=False)
        self.invoice.refresh_from_db()
        outstanding = self.invoice.outstanding_cents
        returns = BalanceTransaction.objects.filter(
            type=BalanceTransaction.Type.RETURN,
            invoice=self.invoice,
        ).count()
        repay_invoice(self.invoice, 40_000, idempotency_key="repay-once", from_wallet=False)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.outstanding_cents, outstanding)
        self.assertEqual(
            BalanceTransaction.objects.filter(
                type=BalanceTransaction.Type.RETURN,
                invoice=self.invoice,
            ).count(),
            returns,
        )

    def test_repay_burns_pool_principal_so_liquidity_is_not_recreated(self):
        """AUDIT-001: repaid principal must leave PoolPosition, not become re-lendable."""
        from invoices.services import _pool_available_liquidity_cents

        pos = PoolPosition.objects.get(pool=self.pool, investor=self.investor)
        self.assertEqual(pos.principal_cents, 500_000)
        # One funded unrepaid invoice of 100k → free liquidity 400k.
        self.assertEqual(_pool_available_liquidity_cents(self.pool), 400_000)

        repay_invoice(self.invoice, 110_000, idempotency_key="repay-full", from_wallet=False)
        self.invoice.refresh_from_db()
        pos.refresh_from_db()
        self.assertEqual(self.invoice.finance_step, Invoice.FinanceStep.FINANCE_REPAID)
        # Principal leg (100k) burned from pool claims; interest (10k) is wallet yield only.
        self.assertEqual(pos.principal_cents, 400_000)
        # Deployed drops to 0 but principal also dropped by 100k → free still 400k, not 500k.
        self.assertEqual(_pool_available_liquidity_cents(self.pool), 400_000)
        inv_bal = get_or_create_balance(self.inv_user)
        # Investor received principal + investor interest (platform may skim fee).
        self.assertGreaterEqual(inv_bal.available_cents, 100_000)
        self.assertLessEqual(inv_bal.available_cents, 110_000)


@override_settings(FORFAITIFY_MODE="test", AUTH_STUB_MODE=True, CELERY_TASK_ALWAYS_EAGER=True)
class FundInvoiceLockTests(TestCase):
    def setUp(self):
        self.merchant_user = User.objects.create_user(
            email="m2@example.com", password="password12", is_active=True
        )
        self.merchant = MerchantProfile.objects.create(
            user=self.merchant_user, business_name="Acme2"
        )
        self.inv_user = User.objects.create_user(
            email="inv2@example.com", password="password12", is_active=True
        )
        self.investor = InvestorProfile.objects.create(user=self.inv_user)
        self.pool = Pool.objects.create(
            name="Liq",
            type=Pool.Type.CENTRALIZED,
            auto_funding=True,
            allow_public=True,
        )
        # Principal high enough that 80_000 loan stays within default 15% exposure.
        PoolPosition.objects.create(pool=self.pool, investor=self.investor, principal_cents=1_000_000)
        self.invoice = Invoice.objects.create(
            code="IN-FUND01",
            name="Fund me",
            merchant=self.merchant,
            pool=self.pool,
            total_amount_cents=100_000,
            loan_amount_cents=80_000,
            repayment_amount_cents=88_000,
            review_status=Invoice.ReviewStatus.APPROVED,
            finance_step=Invoice.FinanceStep.CREATED,
            insurance_status=Invoice.InsuranceStatus.VERIFIED,
        )

    @patch("invoices.services.ensure_parties_verified")
    @patch("invoices.services.ensure_signatures_complete")
    def test_already_funded_rejected(self, _sig, _kyc):
        fund_invoice(self.invoice, self.pool)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.funded_amount_cents, 80_000)
        with self.assertRaises(ValidationError):
            fund_invoice(self.invoice, self.pool)

    @patch("invoices.services.ensure_parties_verified")
    @patch("invoices.services.ensure_signatures_complete")
    def test_insufficient_liquidity(self, _sig, _kyc):
        other = Invoice.objects.create(
            code="IN-FUND02",
            name="Other",
            merchant=self.merchant,
            pool=self.pool,
            total_amount_cents=100_000,
            loan_amount_cents=80_000,
            repayment_amount_cents=88_000,
            review_status=Invoice.ReviewStatus.APPROVED,
            finance_step=Invoice.FinanceStep.CREATED,
            insurance_status=Invoice.InsuranceStatus.VERIFIED,
        )
        fund_invoice(self.invoice, self.pool)
        with self.assertRaises(ValidationError):
            fund_invoice(other, self.pool)


@override_settings(FORFAITIFY_MODE="test", AUTH_STUB_MODE=True, CELERY_TASK_ALWAYS_EAGER=True)
class BuyerSettleGateTests(TestCase):
    def setUp(self):
        self.merchant_user = User.objects.create_user(
            email="m3@example.com", password="password12", is_active=True
        )
        self.merchant = MerchantProfile.objects.create(
            user=self.merchant_user, business_name="Acme3"
        )
        self.invoice = Invoice.objects.create(
            code="IN-BUY01",
            name="Buyer",
            merchant=self.merchant,
            total_amount_cents=100_000,
            loan_amount_cents=80_000,
            repayment_amount_cents=88_000,
            funded_amount_cents=80_000,
            outstanding_cents=88_000,
            finance_step=Invoice.FinanceStep.FINANCE_FUNDED,
            payout_status=Invoice.PayoutStatus.READY,
        )

    def test_settle_blocked_before_payout_settled(self):
        with self.assertRaises(ValidationError) as ctx:
            settle_buyer_payment(self.invoice, 100_000)
        detail = ctx.exception.detail
        if isinstance(detail, dict):
            self.assertEqual(detail.get("code"), "debt_not_repayable")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.buyer_settled_cents, 0)
        self.assertFalse(
            BalanceTransaction.objects.filter(
                type=BalanceTransaction.Type.BUYER_RESIDUAL,
                invoice=self.invoice,
            ).exists()
        )


@override_settings(
    FORFAITIFY_MODE="test",
    AUTH_STUB_MODE=True,
    PAYMENT_PROCESSOR="dummy",
    PAYMENT_DUMMY_INSTANT_SETTLE=False,
)
class DepositIdempotencyRequiredTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email="dep@example.com", password="password12", is_active=True, email_verified=True
        )
        MerchantProfile.objects.create(user=self.user, business_name="DepCo")
        from kyc.models import KycRecord, ReviewStatus

        KycRecord.objects.create(
            user=self.user,
            verification_kind="kyb",
            provider_status=ReviewStatus.APPROVED,
            admin_status=ReviewStatus.APPROVED,
            provider_session_id="sess-test",
            admin_decision_session_id="sess-test",
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_deposit_requires_idempotency_key(self):
        res = self.client.post("/api/v1/payments/deposits", {"amount_cents": 5000}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("Idempotency", str(res.data.get("detail", "")))

    def test_deposit_with_key_ok(self):
        res = self.client.post(
            "/api/v1/payments/deposits",
            {"amount_cents": 5000},
            format="json",
            HTTP_IDEMPOTENCY_KEY="dep-test-key-1",
        )
        self.assertIn(res.status_code, (200, 201))
        res2 = self.client.post(
            "/api/v1/payments/deposits",
            {"amount_cents": 5000},
            format="json",
            HTTP_IDEMPOTENCY_KEY="dep-test-key-1",
        )
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res.data["id"], res2.data["id"])
