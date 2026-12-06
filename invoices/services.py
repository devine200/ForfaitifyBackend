import secrets
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from django.db.models import Sum

from admin_ops.fees import bps_of, current_fees
from balances.models import BalanceTransaction
from balances.services import (
    credit_available,
    debit_available,
    invoice_funding_remaining_cents,
    merchant_unrestricted_available_cents,
    record_fee,
)
from cosign.models import CoSigner
from invoices.models import Invoice
from kyc.models import KycRecord, ReviewStatus, VerificationKind
from notifications.emit import emit, invoice_room
from notifications.formatting import format_usd
from notifications.keys import key
from pools.links import investor_pool_href
from pools.models import Pool, PoolLoanTier, PoolPosition


def _pool_available_liquidity_cents(pool) -> int:
    from pools.models import PoolWithdrawalRequest

    principal = (
        PoolPosition.objects.filter(pool=pool).aggregate(s=Sum("principal_cents"))["s"] or 0
    )
    deployed = (
        Invoice.objects.filter(pool=pool, funded_amount_cents__gt=0)
        .exclude(finance_step=Invoice.FinanceStep.FINANCE_REPAID)
        .aggregate(s=Sum("funded_amount_cents"))["s"]
        or 0
    )
    reserved = (
        PoolWithdrawalRequest.objects.filter(
            pool=pool,
            status__in=[
                PoolWithdrawalRequest.Status.PENDING,
                PoolWithdrawalRequest.Status.ACCEPTED,
            ],
        ).aggregate(s=Sum("amount_cents"))["s"]
        or 0
    )
    return max(0, int(principal) - int(deployed) - int(reserved))


def _assert_fundable(invoice: Invoice) -> None:
    """AUDIT-018: insurance verified + optional funding window before any fund path."""
    if invoice.insurance_status != Invoice.InsuranceStatus.VERIFIED:
        raise ValidationError(
            {
                "detail": "Invoice insurance must be verified before funding.",
                "code": "insurance_required",
            }
        )
    if invoice.funding_closes_at and timezone.now() > invoice.funding_closes_at:
        raise ValidationError(
            {
                "detail": "Funding window has closed for this invoice.",
                "code": "funding_window_closed",
            }
        )


def _assert_merchant_pool_exposure(pool, merchant, additional_loan_cents: int, *, exclude_invoice_id=None) -> None:
    """AUDIT-031: sum of this merchant's active loans in the pool must stay ≤ exposure% of principal."""
    # Manual (owner-funded) pools hold no capital, so a share-of-principal limit has no meaning.
    if not pool.auto_funding:
        return
    principal = (
        PoolPosition.objects.filter(pool=pool).aggregate(s=Sum("principal_cents"))["s"] or 0
    )
    if principal <= 0:
        raise ValidationError(
            {"detail": "This pool has no money yet. Choose another pool.", "code": "exposure_limit"}
        )
    limit = Decimal(pool.exposure_limit_percent)
    cap = (Decimal(principal) * limit / Decimal("100")).quantize(
        Decimal("1"), rounding=ROUND_DOWN
    )
    qs = Invoice.objects.filter(
        pool=pool,
        merchant=merchant,
        funded_amount_cents__gt=0,
    ).exclude(finance_step=Invoice.FinanceStep.FINANCE_REPAID)
    if exclude_invoice_id:
        qs = qs.exclude(pk=exclude_invoice_id)
    active = qs.aggregate(s=Sum("loan_amount_cents"))["s"] or 0
    projected = int(active) + int(additional_loan_cents)
    if Decimal(projected) > cap:
        raise ValidationError(
            {
                "detail": f"This pool lets one merchant borrow up to {limit}% of its money. Ask for a smaller amount or choose another pool.",
                "code": "exposure_limit",
                "exposure_limit_percent": str(limit),
                "cap_cents": int(cap),
                "active_loan_cents": int(active),
                "loan_amount_cents": int(additional_loan_cents),
            }
        )


def generate_invoice_code() -> str:
    return f"IN-{secrets.token_hex(4).upper()}"


def max_loan_cents_for_face(total_amount_cents: int, max_funding_pct: int | None = None) -> int:
    pct = max_funding_pct if max_funding_pct is not None else int(current_fees().max_funding_pct or 80)
    pct = max(1, min(100, pct))
    return (int(total_amount_cents) * pct) // 100


def unfunded_cushion_cents(total_amount_cents: int, loan_amount_cents: int) -> int:
    return max(0, int(total_amount_cents) - int(loan_amount_cents))


def validate_funding_amounts(total_amount_cents: int, loan_amount_cents: int) -> None:
    fees = current_fees()
    total = int(total_amount_cents)
    loan = int(loan_amount_cents)
    if total <= 0:
        raise ValidationError({"detail": "Invoice face amount is required.", "code": "face_required"})
    if loan <= 0:
        raise ValidationError({"detail": "Financing amount must be positive.", "code": "loan_required"})
    if loan >= total and int(fees.max_funding_pct or 80) < 100:
        raise ValidationError(
            {
                "detail": "Financing must be less than the invoice face so interest can come from the unfunded cushion.",
                "code": "loan_ge_face",
            }
        )
    max_loan = max_loan_cents_for_face(total, fees.max_funding_pct)
    if loan > max_loan:
        raise ValidationError(
            {
                "detail": f"Financing cannot exceed {fees.max_funding_pct}% of the invoice face.",
                "code": "max_funding_pct",
                "max_loan_cents": max_loan,
                "max_funding_pct": fees.max_funding_pct,
            }
        )


def user_can_access_invoice_merchant(user, invoice: Invoice) -> bool:
    """Owner or any linked co-signer (by user or invite email)."""
    merchant = getattr(user, "merchant_profile", None)
    if merchant is not None and invoice.merchant_id == merchant.id:
        return True
    if invoice.cosigners.filter(party_user=user).exists():
        return True
    email = (getattr(user, "email", "") or "").strip()
    if email and invoice.cosigners.filter(invite__invitee_email__iexact=email).exists():
        return True
    return False


def user_can_access_invoice_investor(user, invoice: Invoice) -> bool:
    """Investor may see own manual-pool invoices or auto-pool member invoices."""
    if invoice.inactive:
        return False
    investor = getattr(user, "investor_profile", None)
    if investor is None or invoice.pool_id is None:
        return False
    pool = invoice.pool
    if not pool.auto_funding and pool.owner_investor_id == investor.id:
        return True
    if pool.auto_funding and pool.positions.filter(investor=investor).exists():
        return True
    return False


def user_can_subscribe_invoice(user, invoice: Invoice) -> bool:
    """Admin, merchant/cosigner, or visible investor may join an invoice live room."""
    if getattr(user, "is_admin", False):
        return True
    return user_can_access_invoice_merchant(user, invoice) or user_can_access_invoice_investor(
        user, invoice
    )


def user_can_repay_invoice(user, invoice: Invoice) -> bool:
    """Owner or signed co-signer may start repayment checkout."""
    merchant = getattr(user, "merchant_profile", None)
    if merchant is not None and invoice.merchant_id == merchant.id:
        return True
    return invoice.cosigners.filter(party_user=user, status=CoSigner.Status.SIGNED).exists()


def calendar_months_between(start_date, end_date) -> int:
    """Full calendar months from start_date to end_date (0 if end <= start)."""
    if end_date is None or start_date is None or end_date <= start_date:
        return 0
    return (end_date.year - start_date.year) * 12 + (end_date.month - start_date.month)


def outstanding_principal_cents(invoice: Invoice) -> int:
    return max(0, (invoice.funded_amount_cents or 0) - _principal_already_repaid_cents(invoice))


def months_late_for_invoice(invoice: Invoice, today=None) -> int:
    today = today or timezone.now().date()
    if not invoice.due_date or invoice.outstanding_cents <= 0:
        return 0
    if today <= invoice.due_date:
        return 0
    return calendar_months_between(invoice.due_date, today)


def ensure_buyer_settlement_token(invoice: Invoice) -> str:
    if invoice.buyer_settlement_token:
        return invoice.buyer_settlement_token
    token = secrets.token_urlsafe(24)
    Invoice.objects.filter(pk=invoice.pk, buyer_settlement_token__isnull=True).update(
        buyer_settlement_token=token
    )
    invoice.refresh_from_db(fields=["buyer_settlement_token"])
    if not invoice.buyer_settlement_token:
        # Race: another writer set it
        invoice.refresh_from_db()
    if not invoice.buyer_settlement_token:
        invoice.buyer_settlement_token = token
        invoice.save(update_fields=["buyer_settlement_token", "updated_at"])
    return invoice.buyer_settlement_token


def _is_owner_cosigner(cosigner: CoSigner, invoice: Invoice) -> bool:
    return bool(cosigner.party_user_id and cosigner.party_user_id == invoice.merchant.user_id)


def _invitee_signed_before_expiry(cosigner) -> bool:
    """AUDIT-011: invitee must have a truthy expires_at and signed before it."""
    invite = getattr(cosigner, "invite", None)
    if invite is None:
        return False
    expires_at = getattr(invite, "expires_at", None)
    if expires_at is None:
        return False
    signed_at = getattr(cosigner, "signed_at", None) or timezone.now()
    return signed_at <= expires_at


def signatures_complete(invoice: Invoice) -> bool:
    """AUDIT-011: owner + distinct linked invitee party_user must all be signed."""
    cosigners = list(invoice.cosigners.select_related("party_user", "invite").all())
    if len(cosigners) < 2:
        return False
    if not all(c.status == CoSigner.Status.SIGNED for c in cosigners):
        return False
    owners = [
        c for c in cosigners
        if c.party_user_id and c.party_user_id == invoice.merchant.user_id
    ]
    merchant_email = (invoice.merchant.user.email or "").lower()
    others = [
        c for c in cosigners
        if c.party_user_id
        and c.party_user_id != invoice.merchant.user_id
        and c.invite_id
        and (getattr(c.invite, "invitee_email", "") or "").lower() != merchant_email
        and _invitee_signed_before_expiry(c)
    ]
    return len(owners) >= 1 and len(others) >= 1


def ensure_signatures_complete(invoice: Invoice) -> None:
    cosigners = list(invoice.cosigners.all())
    if len(cosigners) < 2 or not any(not _is_owner_cosigner(c, invoice) for c in cosigners):
        raise ValidationError(
            {
                "detail": "Invite a cosigner and complete DocuSign for every party before financing.",
                "code": "cosigner_required",
            }
        )
    if not signatures_complete(invoice):
        raise ValidationError(
            {
                "detail": "All parties must complete DocuSign before this action.",
                "code": "signatures_incomplete",
            }
        )


def user_identity_fully_approved(user) -> bool:
    """True when the user has a fully approved KYB or KYC record."""
    if not user:
        return False
    return KycRecord.objects.filter(
        user=user,
        verification_kind__in=[VerificationKind.KYB, VerificationKind.KYC],
        provider_status=ReviewStatus.APPROVED,
        admin_status=ReviewStatus.APPROVED,
    ).exists()


def ensure_merchant_kyb(invoice: Invoice) -> None:
    kyc = KycRecord.objects.filter(
        user=invoice.merchant.user,
        verification_kind=VerificationKind.KYB,
    ).first()
    if not kyc or not kyc.is_fully_approved:
        raise ValidationError(
            {"detail": "Merchant KYB must be fully approved.", "code": "kyb_required"}
        )


def ensure_parties_verified(invoice: Invoice) -> None:
    """Merchant KYB + every cosigner party must be fully identity-verified."""
    ensure_merchant_kyb(invoice)
    cosigners = list(invoice.cosigners.select_related("party_user").all())
    for cosigner in cosigners:
        if not cosigner.party_user_id:
            raise ValidationError(
                {
                    "detail": f"{cosigner.party_name} must create an account and complete verification.",
                    "code": "cosigner_unlinked",
                }
            )
        if not user_identity_fully_approved(cosigner.party_user):
            raise ValidationError(
                {
                    "detail": (
                        f"{cosigner.party_name} must complete identity verification "
                        "before this invoice can be financed."
                    ),
                    "code": "party_verification_required",
                }
            )


def _merchant_invoice_keys(invoice: Invoice) -> list:
    return [
        key("merchantInvoices"),
        key("merchantInvoice", str(invoice.id)),
        key("merchantDashboard"),
        key("adminInvoices"),
        key("adminInvoice", str(invoice.id)),
        key("adminDashboard"),
        key("notifications"),
    ]


@transaction.atomic
def apply_invoice_to_pool(invoice: Invoice, pool: Pool, tier: PoolLoanTier, *, ack_pool_terms: bool = True) -> Invoice:
    if not ack_pool_terms:
        raise ValidationError({"detail": "Pool terms must be acknowledged.", "code": "acks_required"})
    if invoice.review_status not in (
        Invoice.ReviewStatus.DRAFT,
        Invoice.ReviewStatus.REJECTED,
    ):
        raise ValidationError(
            {"detail": "Invoice cannot be applied in its current state.", "code": "invalid_state"}
        )
    if invoice.funded_amount_cents > 0:
        raise ValidationError({"detail": "Invoice is already financed.", "code": "already_funded"})
    if invoice.pool_id and invoice.review_status != Invoice.ReviewStatus.REJECTED:
        raise ValidationError(
            {"detail": "Invoice is already connected to a pool funding request.", "code": "already_applied"}
        )
    if invoice.finance_step in (
        Invoice.FinanceStep.FUNDING,
        Invoice.FinanceStep.FINANCE_FUNDED,
        Invoice.FinanceStep.FUNDING_WITHDRAWN,
        Invoice.FinanceStep.FINANCE_MATURED,
        Invoice.FinanceStep.FINANCE_REPAID,
    ):
        raise ValidationError(
            {"detail": "Invoice is already in a financing lifecycle.", "code": "already_financed"}
        )
    ensure_signatures_complete(invoice)
    ensure_parties_verified(invoice)
    if not invoice.documents.exists():
        raise ValidationError({"detail": "Upload at least one supporting document.", "code": "documents_missing"})
    if tier.pool_id != pool.id:
        raise ValidationError({"detail": "Loan tier does not belong to this pool.", "code": "tier_mismatch"})
    amount = invoice.loan_amount_cents
    face = invoice.total_amount_cents or amount
    validate_funding_amounts(face, amount)
    _assert_merchant_pool_exposure(pool, invoice.merchant, amount, exclude_invoice_id=invoice.pk)
    if amount < tier.invoice_min_cents or amount > tier.invoice_max_cents:
        raise ValidationError(
            {
                "detail": "Loan amount is outside this tier's invoice range.",
                "code": "amount_out_of_range",
            }
        )
    tier_interest = (amount * tier.interest_bps) // 10_000
    cushion = unfunded_cushion_cents(face, amount)
    if tier_interest > 0 and cushion <= 0:
        raise ValidationError(
            {
                "detail": "Interest requires an unfunded cushion (face minus financing).",
                "code": "no_cushion",
            }
        )
    interest = min(tier_interest, cushion)
    invoice.total_amount_cents = face
    invoice.pool = pool
    invoice.risk_tier = tier
    invoice.duration_days = tier.duration_days
    invoice.apr_bps = tier.interest_bps
    invoice.repayment_amount_cents = amount + interest
    invoice.outstanding_cents = 0
    invoice.review_status = Invoice.ReviewStatus.PENDING_REVIEW
    invoice.display_status = Invoice.DisplayStatus.PENDING
    invoice.finance_step = Invoice.FinanceStep.CREATED
    invoice.inactive = False
    invoice.rejection_reason = ""
    invoice.save()
    emit(
        event_type="invoice.applied",
        user=invoice.merchant.user,
        notify_admins=True,
        role_scope="merchant",
        notification={
            "category": "invoiceUpdates",
            "kind": "send",
            "title": f"Invoice {invoice.code} applied to {pool.name}",
            "body": "Your financing request is pending admin review.",
            "href": f"/merchant/invoices/{invoice.id}",
        },
        admin_notification={
            "category": "operations",
            "kind": "warn",
            "title": f"Invoice {invoice.code} needs review",
            "body": f"{invoice.merchant.user.email} applied to {pool.name}. Check the documents, verify insurance, then approve or reject.",
            "href": f"/admin/invoices/{invoice.id}",
        },
        invalidate=_merchant_invoice_keys(invoice) + [key("pools"), key("pool", str(pool.id))],
        room=invoice_room(invoice.id),
        email=False,
    )
    return invoice


@transaction.atomic
def review_invoice(invoice: Invoice, decision: str, *, reason: str = "") -> Invoice:
    if invoice.review_status != Invoice.ReviewStatus.PENDING_REVIEW:
        raise ValidationError("Invoice is not pending review.")
    if decision == "approve":
        ensure_signatures_complete(invoice)
        ensure_parties_verified(invoice)
        # Insurance is frozen after approval, so it must be verified first.
        if invoice.insurance_status != Invoice.InsuranceStatus.VERIFIED:
            raise ValidationError(
                {
                    "detail": "Verify the invoice insurance before approving.",
                    "code": "insurance_required",
                }
            )
        if not invoice.documents.exists():
            raise ValidationError({"detail": "Supporting documents are required.", "code": "documents_missing"})
        if not invoice.pool_id or not invoice.risk_tier_id:
            raise ValidationError({"detail": "Invoice must be applied to a pool and tier.", "code": "pool_required"})
        invoice.review_status = Invoice.ReviewStatus.APPROVED
        invoice.display_status = Invoice.DisplayStatus.PROCESSING
        invoice.finance_step = Invoice.FinanceStep.FUNDING
        invoice.inactive = False
        invoice.rejection_reason = ""
        # Default funding window so closes_at is not seed-only (null still means open).
        if not invoice.funding_closes_at:
            invoice.funding_closes_at = timezone.now() + timedelta(days=14)
    elif decision == "reject":
        if not (reason or "").strip():
            raise ValidationError({"detail": "A rejection reason is required.", "code": "reason_required"})
        invoice.review_status = Invoice.ReviewStatus.REJECTED
        invoice.display_status = Invoice.DisplayStatus.REJECTED
        invoice.inactive = True
        invoice.rejection_reason = reason.strip()
        # Drop the prior pool application so a fixed invoice can be chosen again.
        invoice.pool = None
        invoice.risk_tier = None
        invoice.finance_step = Invoice.FinanceStep.CREATED
    else:
        raise ValidationError("decision must be approve or reject.")
    invoice.save()
    approved = decision == "approve"
    emit(
        event_type="invoice.reviewed",
        user=invoice.merchant.user,
        notify_admins=True,
        role_scope="merchant",
        notification={
            "category": "invoiceUpdates",
            "kind": "send" if approved else "alert",
            "title": f"Invoice {invoice.code} was {'approved' if approved else 'rejected'}",
            "body": (
                "Your invoice is moving into funding."
                if approved
                else (invoice.rejection_reason or "Review the rejection and update your submission if needed.")
            ),
            "urgent": not approved,
            "href": f"/merchant/invoices/{invoice.id}",
        },
        invalidate=_merchant_invoice_keys(invoice),
        room=invoice_room(invoice.id),
        email=False,
    )
    return invoice


@transaction.atomic
def set_insurance(invoice: Invoice, status: str) -> Invoice:
    if status not in Invoice.InsuranceStatus.values:
        raise ValidationError("Invalid insurance status.")
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    # AUDIT-013: freeze insurance once financing leaves created.
    if invoice.finance_step != Invoice.FinanceStep.CREATED and status != invoice.insurance_status:
        raise ValidationError("Insurance cannot change after financing has progressed.")
    invoice.insurance_status = status
    invoice.save(update_fields=["insurance_status", "updated_at"])
    return invoice


def _mark_invoice_funded(invoice: Invoice, pool: Pool, *, funded_by_investor=None) -> Invoice:
    amount = invoice.loan_amount_cents
    if amount <= 0:
        raise ValidationError("Invoice has no loan amount to fund.")
    fund_key = f"fund-{invoice.id}"
    if BalanceTransaction.objects.filter(idempotency_key=fund_key).exists():
        # Already credited — do not reopen outstanding / rewrite funded state.
        return invoice
    if (invoice.funded_amount_cents or 0) > 0:
        raise ValidationError("Invoice is already funded.")

    invoice.pool = pool
    invoice.funded_amount_cents = amount
    invoice.amount_left_cents = 0
    invoice.outstanding_cents = invoice.repayment_amount_cents or amount
    invoice.principal_repaid_cents = 0
    invoice.finance_step = Invoice.FinanceStep.FINANCE_FUNDED
    invoice.payout_status = Invoice.PayoutStatus.READY
    invoice.display_status = Invoice.DisplayStatus.SUCCESSFUL
    invoice.funded_at = timezone.now()
    invoice.funded_by_investor = funded_by_investor
    invoice.save()

    credit_available(
        invoice.merchant.user,
        invoice.funded_amount_cents,
        tx_type=BalanceTransaction.Type.FUNDING,
        destination_label=f"Invoice funding {invoice.code}",
        invoice=invoice,
        pool=pool,
        idempotency_key=fund_key,
    )
    _snapshot_funding_shares(invoice, pool, funded_by_investor=funded_by_investor)
    return invoice


def _snapshot_funding_shares(invoice: Invoice, pool: Pool, *, funded_by_investor=None) -> None:
    """AUDIT-010: freeze investor shares at fund time for repayment distribution."""
    from invoices.models import InvoiceFundingShare

    if InvoiceFundingShare.objects.filter(invoice=invoice).exists():
        return
    if funded_by_investor is not None:
        InvoiceFundingShare.objects.create(
            invoice=invoice,
            investor=funded_by_investor,
            principal_cents=int(invoice.funded_amount_cents or 0),
            share_bps=10_000,
        )
        return
    positions = list(
        PoolPosition.objects.filter(pool=pool, principal_cents__gt=0).select_related("investor")
    )
    total = sum(p.principal_cents for p in positions)
    if total <= 0:
        return
    for position in positions:
        bps = (position.principal_cents * 10_000) // total
        InvoiceFundingShare.objects.create(
            invoice=invoice,
            investor=position.investor,
            principal_cents=position.principal_cents,
            share_bps=bps,
        )


def _emit_invoice_funded(invoice: Invoice, pool: Pool, *, investor_users: list) -> None:
    emit(
        event_type="invoice.funded",
        user=invoice.merchant.user,
        users=investor_users,
        notify_admins=True,
        role_scope="merchant",
        notification={
            "category": "invoiceUpdates",
            "kind": "send",
            "title": f"Invoice {invoice.code} was financed",
            "body": (
                f"Your invoice was matched to a pool and "
                f"{format_usd(invoice.funded_amount_cents)} is ready in your balance."
            ),
            "href": f"/merchant/invoices/{invoice.id}",
        },
        invalidate=_merchant_invoice_keys(invoice)
        + [
            key("balance"),
            key("balanceTx"),
            key("pools"),
            key("pool", str(pool.id)),
            key("investorDashboard"),
            key("investorInvoices"),
        ],
        room=invoice_room(invoice.id),
        email="money",
        idempotency_key=f"email:invoice.funded:{invoice.id}",
        email_context={
            "amount_cents": invoice.funded_amount_cents,
            "invoice_code": invoice.code,
            "pool_name": getattr(pool, "name", ""),
        },
    )
    for iu in investor_users:
        emit(
            event_type="invoice.funded.investor",
            user=iu,
            role_scope="investor",
            notification={
                "category": "poolMatching",
                "kind": "send",
                "title": f"Invoice {invoice.code} financed",
                "body": f"{format_usd(invoice.funded_amount_cents)} was funded for {invoice.code}.",
                "href": investor_pool_href(pool),
            },
            invalidate=[
                key("investorDashboard"),
                key("investorInvoices"),
                key("pools"),
                key("pool", str(pool.id)),
                key("notifications"),
            ],
            email="investment",
            idempotency_key=f"email:invoice.funded.investor:{invoice.id}:{iu.id}",
            email_context={
                "amount_cents": invoice.funded_amount_cents,
                "invoice_code": invoice.code,
                "pool_name": getattr(pool, "name", ""),
            },
        )


@transaction.atomic
def fund_invoice(invoice: Invoice, pool=None) -> Invoice:
    """Admin/auto-pool funding from pool liquidity."""
    # AUDIT-011: lock invoice then pool (+ sibling funded rows) before liquidity check.
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.review_status != Invoice.ReviewStatus.APPROVED:
        raise ValidationError("Invoice must be approved before funding.")
    _assert_fundable(invoice)
    ensure_signatures_complete(invoice)
    ensure_parties_verified(invoice)
    if (invoice.funded_amount_cents or 0) > 0:
        raise ValidationError("Invoice is already funded.")
    target = pool or invoice.pool
    if not target:
        raise ValidationError({"detail": "A pool is required to fund this invoice.", "code": "pool_required"})
    pool = Pool.objects.select_for_update().get(pk=target.pk)
    if not pool.auto_funding:
        raise ValidationError(
            {
                "detail": "Manual pools are funded directly by the pool owner, not from pool liquidity.",
                "code": "manual_pool_direct_fund",
            }
        )
    # Serialize against concurrent funds on the same pool (sibling invoice rows).
    list(
        Invoice.objects.select_for_update()
        .filter(pool=pool, funded_amount_cents__gt=0)
        .exclude(finance_step=Invoice.FinanceStep.FINANCE_REPAID)
        .order_by("id")
    )
    list(PoolPosition.objects.select_for_update().filter(pool=pool).order_by("id"))
    amount = invoice.loan_amount_cents
    liquidity = _pool_available_liquidity_cents(pool)
    if liquidity < amount:
        raise ValidationError(
            f"Pool does not have enough liquidity ({liquidity} available, {amount} required)."
        )
    _assert_merchant_pool_exposure(pool, invoice.merchant, amount, exclude_invoice_id=invoice.pk)
    _mark_invoice_funded(invoice, pool)
    investor_users = [
        p.investor.user
        for p in PoolPosition.objects.filter(pool=pool).select_related("investor__user")
    ]
    _emit_invoice_funded(invoice, pool, investor_users=investor_users)
    return invoice


@transaction.atomic
def fund_invoice_direct(invoice: Invoice, investor) -> Invoice:
    """Settle owner-paid checkout: mark funded without holding capital in the pool."""
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.review_status != Invoice.ReviewStatus.APPROVED:
        raise ValidationError("Invoice must be approved before funding.")
    _assert_fundable(invoice)
    ensure_signatures_complete(invoice)
    ensure_parties_verified(invoice)
    if (invoice.funded_amount_cents or 0) > 0:
        return invoice
    if not invoice.pool_id:
        raise ValidationError({"detail": "A pool is required to fund this invoice.", "code": "pool_required"})
    pool = Pool.objects.select_for_update().get(pk=invoice.pool_id)
    if pool.auto_funding:
        raise ValidationError(
            {"detail": "Direct funding is only for manual pools.", "code": "auto_pool_use_liquidity"}
        )
    if pool.owner_investor_id != investor.id:
        raise ValidationError({"detail": "Only the pool owner can fund this invoice.", "code": "not_owner"})
    # Sibling lock: keep direct funds serialized with liquidity-path funds on same pool.
    list(
        Invoice.objects.select_for_update()
        .filter(pool=pool, funded_amount_cents__gt=0)
        .exclude(pk=invoice.pk)
        .order_by("id")
    )
    _mark_invoice_funded(invoice, pool, funded_by_investor=investor)
    _emit_invoice_funded(invoice, pool, investor_users=[investor.user])
    return invoice


@transaction.atomic
def owner_reject_invoice(invoice: Invoice, investor, *, reason: str) -> Invoice:
    """Pool owner rejects a financing request on their manual pool."""
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if not invoice.pool_id:
        raise ValidationError({"detail": "Invoice is not attached to a pool.", "code": "no_pool"})
    pool = invoice.pool
    if pool.auto_funding:
        raise ValidationError(
            {"detail": "Owner reject is only available on manual pools.", "code": "auto_pool"}
        )
    if pool.owner_investor_id != investor.id:
        raise ValidationError({"detail": "Only the pool owner can reject this invoice.", "code": "not_owner"})
    if invoice.funded_amount_cents > 0:
        raise ValidationError({"detail": "Invoice is already funded.", "code": "already_funded"})
    if invoice.review_status not in (
        Invoice.ReviewStatus.PENDING_REVIEW,
        Invoice.ReviewStatus.APPROVED,
    ):
        raise ValidationError(
            {"detail": "Invoice cannot be rejected in its current state.", "code": "invalid_state"}
        )
    if not (reason or "").strip():
        raise ValidationError({"detail": "A rejection reason is required.", "code": "reason_required"})
    invoice.review_status = Invoice.ReviewStatus.REJECTED
    invoice.display_status = Invoice.DisplayStatus.REJECTED
    invoice.inactive = True
    invoice.rejection_reason = reason.strip()
    invoice.pool = None
    invoice.risk_tier = None
    invoice.finance_step = Invoice.FinanceStep.CREATED
    invoice.save()
    emit(
        event_type="invoice.owner_rejected",
        user=invoice.merchant.user,
        notify_admins=True,
        role_scope="merchant",
        notification={
            "category": "invoiceUpdates",
            "kind": "alert",
            "title": f"Invoice {invoice.code} was rejected by the pool owner",
            "body": invoice.rejection_reason,
            "urgent": True,
            "href": f"/merchant/invoices/{invoice.id}",
        },
        invalidate=_merchant_invoice_keys(invoice)
        + [key("pools"), key("pool", str(pool.id)), key("investorInvoices")],
        room=invoice_room(invoice.id),
        email=False,
    )
    return invoice


@transaction.atomic
def withdraw_funding(invoice: Invoice, payout_method) -> Invoice:
    """Hold funding and queue an invoice payout for admin approval → transfer."""
    from django.conf import settings

    from payments.models import PaymentIntent
    from utils import payments as payment_util

    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.payout_status != Invoice.PayoutStatus.READY:
        raise ValidationError("Funding is not ready to withdraw.")
    if invoice.finance_step != Invoice.FinanceStep.FINANCE_FUNDED:
        raise ValidationError("Invoice is not in a withdrawable state.")
    remaining = invoice_funding_remaining_cents(invoice)
    if remaining <= 0:
        raise ValidationError("No remaining funded amount available to withdraw for this invoice.")
    payout_amount = remaining

    existing_pending = PaymentIntent.objects.filter(
        invoice=invoice,
        kind=PaymentIntent.Kind.INVOICE_PAYOUT,
        status__in=[PaymentIntent.Status.PENDING, PaymentIntent.Status.PROCESSING],
    ).first()
    if existing_pending:
        raise ValidationError("A payout for this invoice is already pending.")

    fee_cents = bps_of(payout_amount, current_fees().withdrawal_fee_bps)
    total_debit = payout_amount + fee_cents
    remaining_balance = invoice_funding_remaining_cents(invoice)
    # Fee is taken from unrestricted merchant balance when funding remainder equals payout;
    # otherwise require funding bucket cover payout and fee from available tagged+unrestricted.
    from balances.services import merchant_unrestricted_available_cents

    unrestricted = merchant_unrestricted_available_cents(invoice.merchant.user)
    if remaining_balance < payout_amount:
        raise ValidationError("No remaining funded amount available to withdraw for this invoice.")
    if unrestricted < fee_cents:
        raise ValidationError(
            {
                "detail": (
                    f"To withdraw this loan you need {format_usd(fee_cents)} in your balance for the withdrawal fee. "
                    "Add money to your balance, then try again."
                ),
                "code": "withdrawal_fee_balance",
                "withdrawal_fee_cents": fee_cents,
                "required_fee_cents": fee_cents,
                "available_cents": unrestricted,
            }
        )

    # AUDIT-024 residual: stable intent key (bump only after terminal attempts).
    from payments.idempotency import create_payment_intent

    base_idem = f"inv-payout-{invoice.id}"
    prior = PaymentIntent.objects.filter(
        invoice=invoice, kind=PaymentIntent.Kind.INVOICE_PAYOUT
    ).count()
    idem = base_idem if prior == 0 else f"{base_idem}-{prior + 1}"
    existing_key = PaymentIntent.objects.filter(idempotency_key=idem).first()
    if existing_key and existing_key.status in (
        PaymentIntent.Status.EXPIRED,
        PaymentIntent.Status.REJECTED,
    ):
        idem = f"{base_idem}-{prior + 1}"

    result = payment_util.create_withdrawal(
        str(invoice.merchant.user_id),
        payout_amount,
        payout_method.account_ref,
        currency=settings.DEFAULT_CURRENCY,
        idempotency_key=idem,
    )
    from payments.expiry import intent_expiry_at

    intent, existed = create_payment_intent(
        user=invoice.merchant.user,
        kind=PaymentIntent.Kind.INVOICE_PAYOUT,
        amount_cents=payout_amount,
        currency=settings.DEFAULT_CURRENCY,
        status=PaymentIntent.Status.PENDING,
        processor=result.processor,
        processor_ref=result.processor_ref,
        payout_method=payout_method,
        invoice=invoice,
        requires_admin_review=True,
        idempotency_key=idem,
        expires_at=intent_expiry_at(PaymentIntent.Kind.INVOICE_PAYOUT),
        meta={
            **(result.raw or {}),
            "pool_id": str(invoice.pool_id) if invoice.pool_id else None,
            "withdrawal_fee_cents": fee_cents,
            "total_debit_cents": total_debit,
            "payout_snapshot": {
                "account_ref": payout_method.account_ref,
                "payout_method_id": str(payout_method.id),
            },
        },
    )
    if existed and intent.status in (
        PaymentIntent.Status.PENDING,
        PaymentIntent.Status.PROCESSING,
    ):
        raise ValidationError("A payout for this invoice is already pending.")
    # AUDIT-024: hold/fee keys are per intent so reject/expire can retry cleanly.
    # AUDIT-029 residual: fee cannot exceed locked unrestricted cash.
    debit_available(
        invoice.merchant.user,
        payout_amount,
        tx_type=BalanceTransaction.Type.WITHDRAWAL,
        destination_label=f"{payout_method.label} — {payout_method.account_ref[-4:]}",
        invoice=invoice,
        pool=invoice.pool,
        payment_intent=intent,
        idempotency_key=f"inv-withdraw-hold-{intent.id}",
        hold=True,
    )
    if fee_cents:
        record_fee(
            invoice.merchant.user,
            fee_cents,
            destination_label=f"Withdrawal fee · {invoice.code}",
            invoice=invoice,
            pool=invoice.pool,
            payment_intent=intent,
            idempotency_key=f"inv-withdraw-fee-{intent.id}",
            debit=True,
            ceiling_cents=unrestricted,
        )
    invoice.payout_status = Invoice.PayoutStatus.PENDING
    if invoice.due_date is None:
        invoice.due_date = (timezone.now() + timedelta(days=invoice.duration_days)).date()
    invoice.save(update_fields=["payout_status", "due_date", "updated_at"])
    emit(
        event_type="invoice.payout.submitted",
        user=invoice.merchant.user,
        notify_admins=True,
        role_scope="merchant",
        notification={
            "category": "deposits",
            "kind": "warn",
            "title": f"Payout requested for {invoice.code}",
            "body": f"{format_usd(payout_amount)} is pending admin approval before transfer.",
            "href": f"/merchant/invoices/{invoice.id}",
        },
        admin_notification={
            "category": "operations",
            "kind": "warn",
            "title": f"Payout for {invoice.code} needs approval",
            "body": f"{format_usd(payout_amount)} is waiting for your decision.",
            "href": "/admin/balance",
        },
        invalidate=_merchant_invoice_keys(invoice)
        + [key("balance"), key("balanceTx"), key("adminLedger")],
        room=invoice_room(invoice.id),
        email="money",
        idempotency_key=f"email:invoice.payout.submitted:{invoice.id}",
        email_context={
            "amount_cents": payout_amount,
            "invoice_code": invoice.code,
        },
    )
    return invoice


@transaction.atomic
def mark_invoice_payout_settled(invoice: Invoice) -> Invoice:
    """AUDIT-014: only transition from pending payout + funded; never overwrite repaid."""
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.finance_step == Invoice.FinanceStep.FINANCE_REPAID:
        return invoice
    if invoice.payout_status != Invoice.PayoutStatus.PENDING:
        return invoice
    if invoice.finance_step != Invoice.FinanceStep.FINANCE_FUNDED:
        return invoice
    invoice.payout_status = Invoice.PayoutStatus.SETTLED
    invoice.finance_step = Invoice.FinanceStep.FUNDING_WITHDRAWN
    invoice.repayment_state = Invoice.RepaymentState.CURRENT
    if invoice.due_date is None:
        invoice.due_date = (timezone.now() + timedelta(days=invoice.duration_days)).date()
    invoice.save(
        update_fields=[
            "payout_status",
            "finance_step",
            "repayment_state",
            "due_date",
            "updated_at",
        ]
    )
    emit(
        event_type="invoice.payout.withdrawn",
        user=invoice.merchant.user,
        role_scope="merchant",
        notification={
            "category": "deposits",
            "kind": "send",
            "title": f"Funding withdrawn for {invoice.code}",
            "body": f"{format_usd(invoice.funded_amount_cents)} was sent to your payout method.",
            "href": f"/merchant/invoices/{invoice.id}",
        },
        invalidate=_merchant_invoice_keys(invoice) + [key("balance"), key("balanceTx")],
        room=invoice_room(invoice.id),
        email="money",
        idempotency_key=f"email:invoice.payout.withdrawn:{invoice.id}",
        email_context={
            "amount_cents": invoice.funded_amount_cents,
            "invoice_code": invoice.code,
        },
    )
    return invoice


@transaction.atomic
def mark_invoice_payout_failed(invoice: Invoice) -> Invoice:
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.payout_status == Invoice.PayoutStatus.PENDING:
        invoice.payout_status = Invoice.PayoutStatus.READY
        invoice.save(update_fields=["payout_status", "updated_at"])
        emit(
            event_type="invoice.payout.failed",
            user=invoice.merchant.user,
            notify_admins=True,
            role_scope="merchant",
            notification={
                "category": "deposits",
                "kind": "alert",
                "title": f"Payout failed for {invoice.code}",
                "body": "Held funds were returned. You can request withdrawal again.",
                "urgent": True,
                "href": f"/merchant/invoices/{invoice.id}",
            },
            admin_notification={
                "category": "operations",
                "kind": "alert",
                "title": f"Payout for {invoice.code} failed",
                "body": "The transfer failed and the held funds were returned to the merchant.",
                "urgent": True,
                "href": f"/admin/invoices/{invoice.id}",
            },
            invalidate=_merchant_invoice_keys(invoice) + [key("balance"), key("balanceTx")],
            room=invoice_room(invoice.id),
            email=False,
        )
    return invoice


def _principal_already_repaid_cents(invoice: Invoice) -> int:
    # AUDIT-013: principal recovered lives on the invoice, not gross REPAYMENT sums.
    return min(int(invoice.principal_repaid_cents or 0), int(invoice.funded_amount_cents or 0))


def _burn_pool_principal_share(
    *,
    pool,
    investor,
    principal_share: int,
) -> None:
    """AUDIT-001: remove repaid principal from pool claims so it cannot be re-lent."""
    if principal_share <= 0 or pool is None or investor is None:
        return
    pos = (
        PoolPosition.objects.select_for_update()
        .filter(pool=pool, investor=investor)
        .first()
    )
    if pos is None:
        raise ValidationError("Pool principal position missing for repayment share.")
    if pos.principal_cents < principal_share:
        raise ValidationError("Pool principal lower than repayment share.")
    pos.principal_cents -= principal_share
    pos.save(update_fields=["principal_cents", "updated_at"])


def _should_burn_pool_principal(invoice: Invoice) -> bool:
    """Auto-pool funds consume pool principal; owner direct-fund does not."""
    if not invoice.pool_id or invoice.funded_by_investor_id:
        return False
    return bool(getattr(invoice.pool, "auto_funding", False))


def _distribute_repayment_to_pool(
    invoice: Invoice,
    amount_cents: int,
    *,
    principal_cents: int,
    interest_to_investors_cents: int,
    ledger_key: str,
) -> None:
    if amount_cents <= 0:
        return
    investor_amount = principal_cents + interest_to_investors_cents
    if investor_amount <= 0:
        return

    from invoices.models import InvoiceFundingShare

    burn_principal = _should_burn_pool_principal(invoice)
    pool = None
    if invoice.pool_id:
        pool = Pool.objects.select_for_update().get(pk=invoice.pool_id)

    # Prefer fund-time snapshots (AUDIT-010); fall back for legacy invoices.
    shares = list(
        InvoiceFundingShare.objects.select_for_update()
        .filter(invoice=invoice)
        .select_related("investor__user")
        .order_by("id")
    )
    if shares:
        total = sum(s.principal_cents for s in shares)
        if total <= 0:
            return
        remaining = investor_amount
        principal_left = int(principal_cents)
        for idx, snap in enumerate(shares):
            if idx == len(shares) - 1:
                share = remaining
                prin = principal_left
            else:
                share = (investor_amount * snap.principal_cents) // total
                remaining -= share
                prin = (int(principal_cents) * snap.principal_cents) // total
                principal_left -= prin
            if share > 0:
                credit_available(
                    snap.investor.user,
                    share,
                    tx_type=BalanceTransaction.Type.RETURN,
                    destination_label=f"Repayment return · {invoice.code}",
                    invoice=invoice,
                    pool=invoice.pool,
                    idempotency_key=f"repay-return-{ledger_key}-share-{snap.id}",
                )
            if burn_principal and prin > 0:
                _burn_pool_principal_share(
                    pool=pool, investor=snap.investor, principal_share=prin
                )
        return

    # Manual direct fund: return 100% of investor share to the funding owner.
    if invoice.funded_by_investor_id:
        funder = invoice.funded_by_investor
        credit_available(
            funder.user,
            investor_amount,
            tx_type=BalanceTransaction.Type.RETURN,
            destination_label=f"Repayment return · {invoice.code}",
            invoice=invoice,
            pool=invoice.pool,
            idempotency_key=f"repay-return-{ledger_key}-funder-{funder.id}",
        )
        return

    if not invoice.pool_id or pool is None:
        return
    positions = list(
        PoolPosition.objects.select_for_update()
        .filter(pool_id=invoice.pool_id, principal_cents__gt=0)
        .select_related("investor__user")
    )
    total = sum(p.principal_cents for p in positions)
    if total <= 0 or not positions:
        return
    remaining = investor_amount
    principal_left = int(principal_cents)
    for idx, position in enumerate(positions):
        if idx == len(positions) - 1:
            share = remaining
            prin = principal_left
        else:
            share = (investor_amount * position.principal_cents) // total
            remaining -= share
            prin = (int(principal_cents) * position.principal_cents) // total
            principal_left -= prin
        if share > 0:
            credit_available(
                position.investor.user,
                share,
                tx_type=BalanceTransaction.Type.RETURN,
                destination_label=f"Repayment return · {invoice.code}",
                invoice=invoice,
                pool=invoice.pool,
                idempotency_key=f"repay-return-{ledger_key}-{position.id}",
            )
        if burn_principal and prin > 0:
            _burn_pool_principal_share(
                pool=pool, investor=position.investor, principal_share=prin
            )


def _debit_repayment_from_wallet(
    user,
    amount_cents: int,
    *,
    invoice: Invoice,
    payment_intent=None,
    idempotency_key: str | None = None,
) -> tuple[BalanceTransaction, bool]:
    """Wallet debit for repayment. Returns (tx, created); created=False → do not redistribute."""
    from balances.models import Balance
    from balances.services import get_or_create_balance

    if idempotency_key:
        existing = BalanceTransaction.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            return existing, False

    # AUDIT-007 residual: nested savepoint so IntegrityError does not poison outer txn.
    try:
        with transaction.atomic():
            balance = Balance.objects.select_for_update().get(pk=get_or_create_balance(user).pk)
            if balance.available_cents < amount_cents:
                raise ValidationError("Insufficient available balance.")
            balance.available_cents -= amount_cents
            balance.save(update_fields=["available_cents", "updated_at"])
            tx = BalanceTransaction.objects.create(
                balance=balance,
                type=BalanceTransaction.Type.REPAYMENT,
                status=BalanceTransaction.Status.SUCCESSFUL,
                amount_cents=amount_cents,
                destination_label=f"Repayment {invoice.code}",
                invoice=invoice,
                pool=invoice.pool,
                payment_intent=payment_intent,
                idempotency_key=idempotency_key,
            )
            return tx, True
    except IntegrityError:
        if idempotency_key:
            existing = BalanceTransaction.objects.filter(idempotency_key=idempotency_key).first()
            if existing:
                return existing, False
        raise


def _record_repayment_ledger(
    user,
    amount_cents: int,
    *,
    invoice: Invoice,
    payment_intent=None,
    idempotency_key: str | None = None,
) -> tuple[BalanceTransaction, bool]:
    """Ledger-only repayment row when funds arrive via processor (no wallet debit).

    Returns (tx, created). created=False means idempotent replay — caller must not redistribute.
    """
    from balances.services import get_or_create_balance

    if idempotency_key:
        existing = BalanceTransaction.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            return existing, False
    balance = get_or_create_balance(user)
    try:
        tx = BalanceTransaction.objects.create(
            balance=balance,
            type=BalanceTransaction.Type.REPAYMENT,
            status=BalanceTransaction.Status.SUCCESSFUL,
            amount_cents=amount_cents,
            destination_label=f"Repayment {invoice.code}",
            invoice=invoice,
            pool=invoice.pool,
            payment_intent=payment_intent,
            idempotency_key=idempotency_key,
        )
        return tx, True
    except IntegrityError:
        existing = BalanceTransaction.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            return existing, False
        raise


@transaction.atomic
def repay_invoice(
    invoice: Invoice,
    amount_cents: int,
    *,
    idempotency_key: str | None = None,
    from_wallet: bool = False,
    payment_intent=None,
) -> Invoice:
    """
    Apply a repayment to an invoice and distribute investor returns.

    Direct merchant repayments use the payment processor (`from_wallet=False`).
    Auto-repay from surplus available balance uses `from_wallet=True`.
    """
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if invoice.payout_status != Invoice.PayoutStatus.SETTLED:
        raise ValidationError("Repayment unlocks after funding withdrawal settles.")
    if invoice.finance_step == Invoice.FinanceStep.FINANCE_REPAID or invoice.outstanding_cents <= 0:
        raise ValidationError("Invoice already repaid.")
    if amount_cents <= 0:
        raise ValidationError("amount_cents must be positive.")
    amount_cents = min(amount_cents, invoice.outstanding_cents)

    ledger_key = idempotency_key or (
        f"repay-pi-{payment_intent.id}"
        if payment_intent is not None
        else f"repay-{invoice.id}-{invoice.outstanding_cents}-{amount_cents}"
    )
    # Idempotent replay (webhook retries): do not re-distribute or re-reduce outstanding.
    if BalanceTransaction.objects.filter(idempotency_key=ledger_key).exists():
        return invoice

    fees = current_fees()
    principal_left = outstanding_principal_cents(invoice)
    accrued_late = int(invoice.accrued_lateness_cents or 0)
    # Contractual interest still sitting in outstanding (exclude accrued lateness + principal).
    interest_bucket = max(0, int(invoice.outstanding_cents) - accrued_late - principal_left)
    principal_share = min(amount_cents, principal_left)
    after_principal = amount_cents - principal_share
    interest_share = min(after_principal, interest_bucket)
    lateness_share = after_principal - interest_share

    platform_fee = min(interest_share, bps_of(interest_share, fees.platform_fee_bps))
    # AUDIT-024: lateness portion of this repayment is platform cash (already accrued onto outstanding).
    lateness_fee = lateness_share
    interest_to_investors = interest_share - platform_fee

    if from_wallet:
        unrestricted = merchant_unrestricted_available_cents(invoice.merchant.user)
        if unrestricted < amount_cents:
            raise ValidationError(
                "Insufficient available balance for repayment "
                "(undrawn invoice funding cannot be used to repay)."
            )
        _tx, created = _debit_repayment_from_wallet(
            invoice.merchant.user,
            amount_cents,
            invoice=invoice,
            payment_intent=payment_intent,
            idempotency_key=ledger_key,
        )
        if not created:
            return invoice
    else:
        _tx, created = _record_repayment_ledger(
            invoice.merchant.user,
            amount_cents,
            invoice=invoice,
            payment_intent=payment_intent,
            idempotency_key=ledger_key,
        )
        if not created:
            return invoice

    def _platform_credit(amount: int, *, fee_key: str, label: str) -> None:
        from django.conf import settings
        from django.contrib.auth import get_user_model

        # AUDIT-024: cash skims land on platform ledger (required in prod via settings).
        pid = getattr(settings, "PLATFORM_LEDGER_USER_ID", "") or ""
        if pid:
            platform_user = get_user_model().objects.filter(pk=pid).first()
            if platform_user is None:
                raise ValidationError("PLATFORM_LEDGER_USER_ID does not resolve to a user.")
            credit_available(
                platform_user,
                amount,
                tx_type=BalanceTransaction.Type.FEE,
                destination_label=label,
                invoice=invoice,
                pool=invoice.pool,
                payment_intent=payment_intent,
                idempotency_key=fee_key,
            )
            return
        if getattr(settings, "FORFAITIFY_MODE", "") == "prod":
            raise ValidationError(
                "PLATFORM_LEDGER_USER_ID is required to collect platform fees."
            )
        # Non-prod only: memo trail when platform wallet is not provisioned yet.
        record_fee(
            invoice.merchant.user,
            amount,
            destination_label=label,
            invoice=invoice,
            pool=invoice.pool,
            payment_intent=payment_intent,
            idempotency_key=fee_key,
            debit=False,
        )

    if platform_fee:
        _platform_credit(
            platform_fee,
            fee_key=f"repay-fee-{ledger_key}",
            label=f"Platform fee · {invoice.code}",
        )
    if lateness_fee:
        _platform_credit(
            lateness_fee,
            fee_key=f"repay-late-{ledger_key}",
            label=f"Lateness fee · {invoice.code}",
        )
    investor_amount = principal_share + interest_to_investors
    if investor_amount > 0:
        _distribute_repayment_to_pool(
            invoice,
            investor_amount,
            principal_cents=principal_share,
            interest_to_investors_cents=interest_to_investors,
            ledger_key=ledger_key,
        )
    invoice.outstanding_cents = max(0, invoice.outstanding_cents - amount_cents)
    if principal_share > 0:
        invoice.principal_repaid_cents = min(
            int(invoice.funded_amount_cents or 0),
            int(invoice.principal_repaid_cents or 0) + principal_share,
        )
    if lateness_share > 0:
        invoice.accrued_lateness_cents = max(0, accrued_late - lateness_share)
    if invoice.outstanding_cents == 0:
        invoice.finance_step = Invoice.FinanceStep.FINANCE_REPAID
        invoice.repayment_state = Invoice.RepaymentState.REPAID
        invoice.accrued_lateness_cents = 0
        invoice.principal_repaid_cents = int(invoice.funded_amount_cents or 0)
    elif invoice.due_date and invoice.due_date < timezone.now().date():
        invoice.finance_step = Invoice.FinanceStep.FINANCE_MATURED
        invoice.repayment_state = Invoice.RepaymentState.OVERDUE
    else:
        # AUDIT-014: on-time partial stays in withdrawal/repayment current — not matured.
        if invoice.finance_step != Invoice.FinanceStep.FUNDING_WITHDRAWN:
            invoice.finance_step = Invoice.FinanceStep.FUNDING_WITHDRAWN
        invoice.repayment_state = Invoice.RepaymentState.CURRENT
    invoice.save()
    emit(
        event_type="invoice.repaid",
        user=invoice.merchant.user,
        notify_admins=True,
        role_scope="merchant",
        notification={
            "category": "invoiceUpdates",
            "kind": "send",
            "title": f"Repayment posted for {invoice.code}",
            "body": f"{format_usd(amount_cents)} applied. Outstanding {format_usd(invoice.outstanding_cents)}.",
            "href": f"/merchant/invoices/{invoice.id}",
        },
        invalidate=_merchant_invoice_keys(invoice) + [key("balance"), key("balanceTx")],
        room=invoice_room(invoice.id),
        email="money",
        idempotency_key=f"email:invoice.repaid:{invoice.id}:{amount_cents}:{invoice.outstanding_cents}",
        email_context={
            "amount_cents": amount_cents,
            "invoice_code": invoice.code,
            "outstanding_cents": invoice.outstanding_cents,
        },
    )
    return invoice


@transaction.atomic
def auto_repay_user_invoices(user) -> list[Invoice]:
    """Debit available balance against settled invoices with outstanding (oldest due first)."""
    from balances.services import get_or_create_balance

    if not getattr(user, "has_merchant", False):
        return []
    balance = get_or_create_balance(user)
    available = balance.available_cents
    if available <= 0:
        return []

    qs = (
        Invoice.objects.select_for_update()
        .filter(
            merchant__user=user,
            payout_status=Invoice.PayoutStatus.SETTLED,
            outstanding_cents__gt=0,
        )
        .exclude(finance_step=Invoice.FinanceStep.FINANCE_REPAID)
        .order_by("due_date", "created_at")
    )
    repaid: list[Invoice] = []
    for invoice in qs:
        if available <= 0:
            break
        # Refresh available inside loop via balance lock in debit.
        from balances.models import Balance

        bal = Balance.objects.select_for_update().filter(user=user).first()
        available = bal.available_cents if bal else 0
        if available <= 0:
            break
        take = min(available, invoice.outstanding_cents)
        if take <= 0:
            continue
        try:
            repay_invoice(
                invoice,
                take,
                idempotency_key=f"auto-repay-{invoice.id}-{invoice.outstanding_cents}-{take}",
                from_wallet=True,
            )
            repaid.append(invoice)
        except ValidationError:
            continue
    return repaid


@transaction.atomic
def mark_overdue_invoices() -> int:
    """AUDIT-014: conditional update so concurrent repay cannot be overwritten to overdue."""
    today = timezone.now().date()
    return Invoice.objects.filter(
        payout_status=Invoice.PayoutStatus.SETTLED,
        outstanding_cents__gt=0,
        due_date__lt=today,
    ).exclude(
        finance_step=Invoice.FinanceStep.FINANCE_REPAID,
    ).exclude(
        repayment_state__in=[Invoice.RepaymentState.REPAID, Invoice.RepaymentState.OVERDUE]
    ).update(
        repayment_state=Invoice.RepaymentState.OVERDUE,
        finance_step=Invoice.FinanceStep.FINANCE_MATURED,
        updated_at=timezone.now(),
    )


@transaction.atomic
def accrue_lateness_fees() -> int:
    """Accrue one lateness fee per full calendar month overdue on outstanding principal."""
    today = timezone.now().date()
    fees = current_fees()
    accrued_count = 0
    qs = (
        Invoice.objects.select_for_update()
        .filter(
            payout_status=Invoice.PayoutStatus.SETTLED,
            outstanding_cents__gt=0,
            due_date__isnull=False,
            due_date__lt=today,
        )
        .exclude(finance_step=Invoice.FinanceStep.FINANCE_REPAID)
    )
    for invoice in qs:
        target_months = months_late_for_invoice(invoice, today)
        while int(invoice.lateness_months_accrued or 0) < target_months:
            principal = outstanding_principal_cents(invoice)
            if principal <= 0:
                break
            fee = bps_of(principal, fees.lateness_fee_bps)
            month_index = int(invoice.lateness_months_accrued or 0) + 1
            if fee > 0:
                ledger_key = f"lateness-accrual-{invoice.id}-{month_index}"
                if not BalanceTransaction.objects.filter(idempotency_key=ledger_key).exists():
                    # AUDIT-024: recognize accrual on platform books when configured
                    # (memo only — cash still lands on repay via lateness_share).
                    from django.conf import settings as dj_settings
                    from django.contrib.auth import get_user_model

                    fee_user = invoice.merchant.user
                    pid = getattr(dj_settings, "PLATFORM_LEDGER_USER_ID", "") or ""
                    if pid:
                        platform_user = get_user_model().objects.filter(pk=pid).first()
                        if platform_user is not None:
                            fee_user = platform_user
                    record_fee(
                        fee_user,
                        fee,
                        destination_label=f"Lateness accrual · {invoice.code} · month {month_index}",
                        invoice=invoice,
                        pool=invoice.pool,
                        idempotency_key=ledger_key,
                        debit=False,
                    )
                invoice.outstanding_cents = int(invoice.outstanding_cents) + fee
                invoice.accrued_lateness_cents = int(invoice.accrued_lateness_cents or 0) + fee
            invoice.lateness_months_accrued = month_index
            invoice.repayment_state = Invoice.RepaymentState.OVERDUE
            invoice.finance_step = Invoice.FinanceStep.FINANCE_MATURED
            invoice.save(
                update_fields=[
                    "outstanding_cents",
                    "accrued_lateness_cents",
                    "lateness_months_accrued",
                    "repayment_state",
                    "finance_step",
                    "updated_at",
                ]
            )
            accrued_count += 1
    return accrued_count


@transaction.atomic
def settle_buyer_payment(invoice: Invoice, amount_cents: int, *, payment_intent=None) -> Invoice:
    """
    Apply a buyer face payment: clear financing outstanding first, then credit residual
    to the invoice owner.
    """
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if amount_cents <= 0:
        raise ValidationError("amount_cents must be positive.")
    # AUDIT-008: second capture must not book full face as merchant profit.
    if int(invoice.buyer_settled_cents or 0) > 0:
        raise ValidationError(
            {"detail": "Buyer already settled; hold capture for refund.", "code": "buyer_already_settled"}
        )
    face = int(invoice.total_amount_cents or 0)
    if face <= 0:
        raise ValidationError("Invoice face amount is missing.")
    # v1: require full face in one settlement.
    if amount_cents < face:
        raise ValidationError(
            {"detail": "Buyer settlement must cover the full invoice face amount.", "code": "face_required"}
        )
    amount_cents = face

    settle_key = (
        f"buyer-settle-{payment_intent.id}"
        if payment_intent is not None
        else f"buyer-settle-{invoice.id}-{amount_cents}"
    )
    if BalanceTransaction.objects.filter(idempotency_key=f"{settle_key}-residual").exists():
        return invoice
    if (
        payment_intent is not None
        and BalanceTransaction.objects.filter(idempotency_key=f"repay-pi-{payment_intent.id}").exists()
    ):
        return invoice

    # AUDIT-012: never credit residual / mark buyer settled while financing debt is not repayable.
    if invoice.payout_status != Invoice.PayoutStatus.SETTLED and int(invoice.outstanding_cents or 0) > 0:
        raise ValidationError(
            {
                "detail": "Financing is not yet in repayment. Buyer funds must stay unsettled.",
                "code": "debt_not_repayable",
            }
        )

    debt = int(invoice.outstanding_cents or 0)
    toward_debt = min(amount_cents, debt)

    if toward_debt > 0:
        repay_invoice(
            invoice,
            toward_debt,
            from_wallet=False,
            payment_intent=payment_intent,
            idempotency_key=f"repay-pi-{payment_intent.id}" if payment_intent else f"{settle_key}-debt",
        )
        invoice.refresh_from_db()

    if int(invoice.outstanding_cents or 0) > 0:
        raise ValidationError("Buyer settlement left financing debt outstanding.")

    residual = max(0, amount_cents - toward_debt)
    if residual > 0:
        credit_available(
            invoice.merchant.user,
            residual,
            tx_type=BalanceTransaction.Type.BUYER_RESIDUAL,
            destination_label=f"Buyer residual · {invoice.code}",
            invoice=invoice,
            pool=invoice.pool,
            payment_intent=payment_intent,
            idempotency_key=f"{settle_key}-residual",
        )
        invoice.merchant_residual_cents = int(invoice.merchant_residual_cents or 0) + residual

    invoice.buyer_settled_cents = int(invoice.buyer_settled_cents or 0) + amount_cents
    invoice.save(update_fields=["buyer_settled_cents", "merchant_residual_cents", "updated_at"])
    emit(
        event_type="invoice.buyer_settled",
        user=invoice.merchant.user,
        notify_admins=True,
        role_scope="merchant",
        notification={
            "category": "invoiceUpdates",
            "kind": "send",
            "title": f"Buyer paid {invoice.code}",
            "body": (
                f"{format_usd(amount_cents)} received. "
                f"Residual to merchant {format_usd(residual)}."
            ),
            "href": f"/merchant/invoices/{invoice.id}",
        },
        invalidate=_merchant_invoice_keys(invoice) + [key("balance"), key("balanceTx")],
        room=invoice_room(invoice.id),
        email="money",
        idempotency_key=f"email:invoice.buyer_settled:{invoice.id}:{amount_cents}",
        email_context={
            "amount_cents": amount_cents,
            "invoice_code": invoice.code,
            "residual_cents": residual,
            "outstanding_cents": invoice.outstanding_cents,
        },
    )
    return invoice


def repayment_reminder_recipients(invoice: Invoice) -> list:
    """Owner + signed co-signers with resolvable users/emails."""
    recipients = []
    owner = invoice.merchant.user
    recipients.append(owner)
    for cosigner in invoice.cosigners.filter(status=CoSigner.Status.SIGNED).select_related(
        "party_user", "invite"
    ):
        if cosigner.party_user_id and cosigner.party_user_id != owner.id:
            recipients.append(cosigner.party_user)
    return recipients


def send_repayment_reminders(*, force_invoice_id=None) -> int:
    """Daily reminders from 14 days before due through overdue while outstanding remains."""
    today = timezone.now().date()
    window_end = today + timedelta(days=14)
    fees = current_fees()
    qs = Invoice.objects.filter(
        payout_status=Invoice.PayoutStatus.SETTLED,
        outstanding_cents__gt=0,
        due_date__isnull=False,
    ).exclude(finance_step=Invoice.FinanceStep.FINANCE_REPAID)
    if force_invoice_id:
        qs = qs.filter(pk=force_invoice_id)
    else:
        qs = qs.filter(due_date__lte=window_end)
    sent = 0
    for invoice in qs.select_related("merchant__user").prefetch_related("cosigners__party_user"):
        overdue = bool(invoice.due_date and invoice.due_date < today)
        event = "invoice.repayment.overdue" if overdue else "invoice.repayment.reminder"
        kind = "overdue" if overdue else "reminder"
        idem = f"email:{event}:{invoice.id}:{today.isoformat()}"
        for user in repayment_reminder_recipients(invoice):
            emit(
                event_type=event,
                user=user,
                role_scope="merchant",
                notification={
                    "category": "invoiceUpdates",
                    "kind": "alert" if overdue else "warn",
                    "urgent": overdue,
                    "title": (
                        f"Repayment overdue · {invoice.code}"
                        if overdue
                        else f"Repayment due soon · {invoice.code}"
                    ),
                    "body": (
                        f"You still owe {format_usd(invoice.outstanding_cents)}. "
                        f"The due date {'was' if overdue else 'is'} {invoice.due_date:%d %b %Y}. "
                        f"A late fee of {fees.lateness_fee_bps / 100:g}% of the unpaid amount "
                        f"is added for each month the invoice is late."
                    ),
                    "href": f"/merchant/invoices/{invoice.id}",
                },
                invalidate=[key("merchantInvoice", str(invoice.id)), key("notifications")],
                email="money",
                idempotency_key=f"{idem}:{user.id}",
                email_context={
                    "invoice_code": invoice.code,
                    "outstanding_cents": invoice.outstanding_cents,
                    "due_date": str(invoice.due_date),
                    "funded_cents": invoice.funded_amount_cents,
                    "face_cents": invoice.total_amount_cents,
                    "lateness_fee_bps": fees.lateness_fee_bps,
                    "kind": kind,
                },
            )
            sent += 1
    return sent

