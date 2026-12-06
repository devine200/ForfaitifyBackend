import json
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from balances.models import BalanceTransaction
from balances.services import (
    credit_available,
    debit_available,
    reject_hold_for_intent,
    release_hold_for_intent,
    try_auto_repay_after_credit,
)
from common.permissions import (
    HasAdminCapability,
    HasApprovedActorVerification,
    IsAdmin,
    IsMerchantOrInvestor,
)
from common.runtime import allow_simulate_settle, runtime_public_dict
from notifications.emit import emit
from notifications.formatting import format_usd
from notifications.keys import key, money_actor_keys, role_dashboard
from payments.models import PaymentIntent, PaymentWebhookDelivery, PayoutMethod
from payments.serializers import (
    DepositSerializer,
    LedgerDecideSerializer,
    PaymentIntentSerializer,
    PayoutMethodSerializer,
    WithdrawalSerializer,
)
from payments.expiry import intent_expiry_at, is_expired
from utils import payments as payment_util


def _actor_portal(user, role: str | None) -> str:
    if role in ("merchant", "investor"):
        return role
    if getattr(user, "has_investor", False) and not getattr(user, "has_merchant", False):
        return "investor"
    return "merchant"


def _emit_deposit_success(user, intent: PaymentIntent, role: str | None = None):
    portal = _actor_portal(user, role or (intent.meta or {}).get("portal"))
    dash = role_dashboard(user, portal)
    emit(
        event_type="payment.deposit.succeeded",
        user=user,
        role_scope=portal,
        notification={
            "category": "deposits",
            "kind": "send",
            "title": f"Deposit of {format_usd(intent.amount_cents)} confirmed",
            "body": "Funds are available in your balance.",
            "href": "/merchant/account" if portal == "merchant" else "/investor/account",
        },
        invalidate=money_actor_keys(dashboard=dash) + [key("adminDashboard")],
        email="money",
        idempotency_key=f"email:payment.deposit.succeeded:{intent.id}",
        email_context={"amount_cents": intent.amount_cents, "fact_label": "Status", "fact_value": "Successful"},
    )


def _emit_withdrawal_submitted(user, intent: PaymentIntent, role: str | None = None):
    portal = _actor_portal(user, role)
    dash = role_dashboard(user, portal)
    keys = money_actor_keys(dashboard=dash) + [key("adminDashboard"), key("adminLedger")]
    emit(
        event_type="payment.withdrawal.submitted",
        user=user,
        notify_admins=True,
        role_scope=portal,
        notification={
            "category": "deposits",
            "kind": "warn",
            "title": f"Withdrawal of {format_usd(intent.amount_cents)} submitted",
            "body": "Your withdrawal is pending review before payout.",
            "href": "/merchant/account" if portal == "merchant" else "/investor/account",
        },
        admin_notification={
            "category": "operations",
            "kind": "warn",
            "title": f"Withdrawal of {format_usd(intent.amount_cents)} needs approval",
            "body": f"Requested by {user.email}.",
            "href": "/admin/balance",
        },
        invalidate=keys,
        email="money",
        idempotency_key=f"email:payment.withdrawal.submitted:{intent.id}",
        email_context={"amount_cents": intent.amount_cents, "fact_label": "Status", "fact_value": "Pending review"},
    )


def _emit_withdrawal_decided(user, intent: PaymentIntent, approved: bool):
    portal = _actor_portal(user, (intent.meta or {}).get("portal"))
    dash = role_dashboard(user, portal)
    status_label = "approved" if approved else "rejected"
    emit(
        event_type="payment.withdrawal.decided",
        user=user,
        notify_admins=True,
        role_scope=portal,
        notification={
            "category": "deposits",
            "kind": "send" if approved else "alert",
            "title": f"Withdrawal {status_label}: {format_usd(intent.amount_cents)}",
            "body": (
                "Funds have been released for payout."
                if approved
                else "The held amount was returned to your available balance."
            ),
            "urgent": not approved,
            "href": "/merchant/account" if portal == "merchant" else "/investor/account",
        },
        invalidate=money_actor_keys(dashboard=dash) + [key("adminDashboard"), key("adminLedger")],
        email="money",
        idempotency_key=f"email:payment.withdrawal.decided:{intent.id}:{status_label}",
        email_context={
            "amount_cents": intent.amount_cents,
            "decision": status_label,
        },
    )


@transaction.atomic
def _settle_deposit(intent: PaymentIntent, *, role: str | None = None) -> None:
    """AUDIT-023: credit before/with SUCCESSFUL in one atomic; short-circuit on credited."""
    credit_key = f"dep-credit-{intent.id}"
    already_credited = BalanceTransaction.objects.filter(idempotency_key=credit_key).exists()
    if not already_credited:
        credit_available(
            intent.user,
            intent.amount_cents,
            tx_type=BalanceTransaction.Type.DEPOSIT,
            destination_label="Balance deposit",
            payment_intent=intent,
            idempotency_key=credit_key,
        )
    if intent.status != PaymentIntent.Status.SUCCESSFUL:
        intent.status = PaymentIntent.Status.SUCCESSFUL
        intent.settled_at = timezone.now()
        intent.save(update_fields=["status", "settled_at", "updated_at"])
    if already_credited:
        return
    _emit_deposit_success(intent.user, intent, role)
    try_auto_repay_after_credit(intent.user)


@transaction.atomic
def _settle_invoice_repayment(intent: PaymentIntent) -> None:
    """AUDIT-007: apply up to outstanding; excess credited back — never drop PSP capture."""
    from invoices.models import Invoice
    from invoices.services import repay_invoice

    intent = PaymentIntent.objects.select_for_update().get(pk=intent.pk)
    if not intent.invoice_id:
        raise ValueError("Repayment intent is missing invoice.")
    if intent.status == PaymentIntent.Status.SUCCESSFUL and BalanceTransaction.objects.filter(
        idempotency_key=f"repay-pi-{intent.id}"
    ).exists():
        return
    invoice = Invoice.objects.select_for_update().get(pk=intent.invoice_id)
    if int(invoice.outstanding_cents or 0) <= 0:
        credit_available(
            intent.user,
            intent.amount_cents,
            tx_type=BalanceTransaction.Type.DEPOSIT,
            destination_label=f"Repayment refund · already cleared",
            payment_intent=intent,
            idempotency_key=f"repay-refund-{intent.id}",
        )
        meta = dict(intent.meta or {})
        meta["unapplied_cents"] = intent.amount_cents
        meta["dead_letter"] = "already_repaid"
        intent.meta = meta
        intent.status = PaymentIntent.Status.SUCCESSFUL
        intent.settled_at = timezone.now()
        intent.save(update_fields=["status", "settled_at", "meta", "updated_at"])
        return
    applied = min(int(intent.amount_cents), int(invoice.outstanding_cents))
    repay_invoice(
        invoice,
        applied,
        from_wallet=False,
        payment_intent=intent,
        idempotency_key=f"repay-pi-{intent.id}",
    )
    excess = int(intent.amount_cents) - applied
    if excess > 0:
        credit_available(
            intent.user,
            excess,
            tx_type=BalanceTransaction.Type.DEPOSIT,
            destination_label=f"Repayment excess · {invoice.code}",
            payment_intent=intent,
            idempotency_key=f"repay-excess-{intent.id}",
        )
    intent.status = PaymentIntent.Status.SUCCESSFUL
    intent.settled_at = timezone.now()
    intent.save(update_fields=["status", "settled_at", "updated_at"])


def _settle_buyer_settlement(intent: PaymentIntent) -> None:
    """Apply buyer face payment: clear financing debt, credit merchant residual."""
    from django.conf import settings as dj_settings
    from django.contrib.auth import get_user_model
    from rest_framework.exceptions import ValidationError

    from invoices.services import settle_buyer_payment

    if not intent.invoice_id:
        raise ValueError("Buyer settlement intent is missing invoice.")
    try:
        settle_buyer_payment(intent.invoice, intent.amount_cents, payment_intent=intent)
    except ValidationError as exc:
        detail = getattr(exc, "detail", None)
        code = None
        if isinstance(detail, dict):
            code = detail.get("code")
        if code == "debt_not_repayable":
            # AUDIT-012: leave capture unsettled until financing is repayable.
            if intent.status != PaymentIntent.Status.PENDING:
                intent.status = PaymentIntent.Status.PENDING
                intent.settled_at = None
                intent.save(update_fields=["status", "settled_at", "updated_at"])
            return
        if code == "buyer_already_settled":
            # AUDIT-008: park duplicate capture for ops refund — do not drop PSP money.
            suspense_user = intent.user
            pid = getattr(dj_settings, "PLATFORM_LEDGER_USER_ID", "") or ""
            if pid:
                platform_user = get_user_model().objects.filter(pk=pid).first()
                if platform_user is not None:
                    suspense_user = platform_user
            credit_available(
                suspense_user,
                intent.amount_cents,
                tx_type=BalanceTransaction.Type.DEPOSIT,
                destination_label="Buyer settle duplicate — ops refund",
                payment_intent=intent,
                idempotency_key=f"buyer-dup-{intent.id}",
            )
            meta = dict(intent.meta or {})
            meta["dead_letter"] = "buyer_already_settled"
            meta["unapplied_cents"] = intent.amount_cents
            intent.meta = meta
            intent.status = PaymentIntent.Status.SUCCESSFUL
            intent.settled_at = timezone.now()
            intent.save(update_fields=["status", "settled_at", "meta", "updated_at"])
            return
        raise
    if intent.status != PaymentIntent.Status.SUCCESSFUL:
        intent.status = PaymentIntent.Status.SUCCESSFUL
        intent.settled_at = timezone.now()
        intent.save(update_fields=["status", "settled_at", "updated_at"])


@transaction.atomic
def _settle_invoice_fund(intent: PaymentIntent) -> None:
    """Settle owner checkout for a manual-pool invoice (no pool capital held)."""
    from invoices.models import Invoice
    from invoices.services import fund_invoice_direct

    intent = PaymentIntent.objects.select_for_update().get(pk=intent.pk)
    if intent.status == PaymentIntent.Status.SUCCESSFUL:
        return
    if intent.status == PaymentIntent.Status.EXPIRED:
        raise ValueError("Intent expired.")
    if not intent.invoice_id:
        raise ValueError("Invoice fund intent is missing invoice.")
    investor = getattr(intent.user, "investor_profile", None)
    if investor is None:
        raise ValueError("Invoice fund intent user has no investor profile.")

    invoice = Invoice.objects.select_for_update().get(pk=intent.invoice_id)
    if (invoice.funded_amount_cents or 0) > 0:
        # AUDIT-023: duplicate capture — reject for ops/manual refund; do not mark successful.
        meta = dict(intent.meta or {})
        meta["reject_reason"] = "already_funded_duplicate_capture"
        intent.status = PaymentIntent.Status.REJECTED
        intent.meta = meta
        intent.save(update_fields=["status", "meta", "updated_at"])
        return

    # AUDIT-023: SUCCESSFUL only after funding commits.
    fund_invoice_direct(invoice, investor)
    intent.status = PaymentIntent.Status.SUCCESSFUL
    intent.settled_at = timezone.now()
    intent.save(update_fields=["status", "settled_at", "updated_at"])


def _assert_payout_still_allowed(intent: PaymentIntent) -> None:
    """AUDIT-013: re-check gates inside the committed fence (before PSP call)."""
    from rest_framework.exceptions import ValidationError

    from common.permissions import _kind_approved, _profile_suspended

    user = intent.user
    if getattr(user, "account_status", "") == "suspended":
        raise ValidationError("Account suspended.")
    # Admin suspend writes profile.account_status — re-check those too.
    if intent.kind == PaymentIntent.Kind.INVOICE_PAYOUT:
        if _profile_suspended(user, merchant=True):
            raise ValidationError("Account suspended.")
    else:
        if _profile_suspended(user, merchant=True) or _profile_suspended(user, investor=True):
            raise ValidationError("Account suspended.")

    snapshot = (intent.meta or {}).get("payout_snapshot") or {}
    method = intent.payout_method
    live_ref = method.account_ref if method else ""
    if snapshot.get("account_ref") and live_ref != snapshot.get("account_ref"):
        raise ValidationError("Payout destination changed after hold; re-request withdrawal.")

    if intent.kind == PaymentIntent.Kind.INVOICE_PAYOUT:
        from invoices.models import Invoice
        from invoices.services import ensure_merchant_kyb

        inv = Invoice.objects.select_for_update().get(pk=intent.invoice_id)
        if inv.payout_status != Invoice.PayoutStatus.PENDING:
            raise ValidationError("Invoice not pending payout.")
        if inv.finance_step != Invoice.FinanceStep.FINANCE_FUNDED:
            raise ValidationError("Invoice not funded.")
        if inv.insurance_status != Invoice.InsuranceStatus.VERIFIED:
            raise ValidationError("Insurance not verified.")
        if inv.review_status != Invoice.ReviewStatus.APPROVED:
            raise ValidationError("Review not approved.")
        ensure_merchant_kyb(inv)
    else:
        if hasattr(user, "merchant_profile") and not hasattr(user, "investor_profile"):
            ok = _kind_approved(user, "kyb")
        elif hasattr(user, "investor_profile") and not hasattr(user, "merchant_profile"):
            ok = _kind_approved(user, "kyc")
        else:
            ok = _kind_approved(user, "kyb") or _kind_approved(user, "kyc")
        if not ok:
            raise ValidationError("KYC/KYB required.")


def fence_payout(intent_id) -> PaymentIntent:
    """AUDIT-003: commit PROCESSING fence + send claim before any PSP HTTP call."""
    with transaction.atomic():
        intent = (
            PaymentIntent.objects.select_for_update(of=("self",))
            .select_related("payout_method", "user", "invoice")
            .get(pk=intent_id)
        )
        meta = dict(intent.meta or {})
        # Already claimed/submitted — caller must not re-send.
        if intent.status == PaymentIntent.Status.PROCESSING and (
            meta.get("transfer_submitted") or meta.get("transfer_send_claimed")
        ):
            return intent
        if intent.status == PaymentIntent.Status.PROCESSING and meta.get("transfer_ref"):
            # Fenced but claim missing (legacy) — claim now so only one sender proceeds.
            if not meta.get("transfer_send_claimed"):
                meta["transfer_send_claimed"] = True
                meta["transfer_send_claimed_at"] = timezone.now().isoformat()
                intent.meta = meta
                intent.save(update_fields=["meta", "updated_at"])
                return intent
            return intent
        if intent.status != PaymentIntent.Status.PENDING:
            raise ValueError("Not pending.")
        _assert_payout_still_allowed(intent)
        source_ref = intent.processor_ref or str(intent.id)
        meta["transfer_ref"] = f"{source_ref}_xfer"
        # Claim the send inside the same committed fence so concurrent approves cannot both HTTP.
        meta["transfer_send_claimed"] = True
        meta["transfer_send_claimed_at"] = timezone.now().isoformat()
        intent.meta = meta
        intent.admin_decision = PaymentIntent.AdminDecision.APPROVE
        intent.status = PaymentIntent.Status.PROCESSING
        intent.expires_at = timezone.now() + timedelta(hours=48)
        intent.save(
            update_fields=["status", "admin_decision", "meta", "expires_at", "updated_at"]
        )
        return intent


def _approve_payout_intent(intent: PaymentIntent) -> PaymentIntent:
    """Admin approve → committed fence → processor transfer → settle or keep hold."""
    intent = fence_payout(intent.pk)  # committed before HTTP
    meta = dict(intent.meta or {})
    if meta.get("transfer_submitted") or meta.get("transfer_http_started"):
        return intent  # reconciler / other approve owns in-flight transfer

    method = intent.payout_method
    snapshot = meta.get("payout_snapshot") or {}
    account_ref = snapshot.get("account_ref") or (method.account_ref if method else "")
    source_ref = intent.processor_ref or str(intent.id)
    transfer_ref = meta.get("transfer_ref") or f"{source_ref}_xfer"

    # AUDIT-003: second atomic claim so concurrent approves cannot both HTTP.
    with transaction.atomic():
        locked = PaymentIntent.objects.select_for_update().get(pk=intent.pk)
        lmeta = dict(locked.meta or {})
        if lmeta.get("transfer_submitted") or lmeta.get("transfer_http_started"):
            return locked
        lmeta["transfer_http_started"] = True
        lmeta["transfer_http_started_at"] = timezone.now().isoformat()
        locked.meta = lmeta
        locked.save(update_fields=["meta", "updated_at"])
        intent = locked
        transfer_ref = lmeta.get("transfer_ref") or transfer_ref
        account_ref = (lmeta.get("payout_snapshot") or {}).get("account_ref") or account_ref

    transfer = payment_util.initiate_transfer(
        processor_ref=source_ref,
        user_id=str(intent.user_id),
        amount_cents=intent.amount_cents,
        payout_account_ref=account_ref,
        currency=intent.currency,
        narration=f"Forfaitify {intent.kind} {intent.id}",
    )

    with transaction.atomic():
        intent = PaymentIntent.objects.select_for_update().get(pk=intent.pk)
        meta = dict(intent.meta or {})
        meta["transfer"] = transfer.raw or {}
        meta["transfer_ref"] = transfer.processor_ref or transfer_ref
        meta["transfer_submitted"] = True
        intent.meta = meta

        # AUDIT-003: never settle from initiate_transfer alone — verify first (or leave to reconciler).
        if transfer.status == "successful" and intent.processor == "flutterwave":
            try:
                verified = payment_util.verify_flutterwave_transfer(
                    meta.get("transfer_ref") or transfer_ref,
                    amount_cents=intent.amount_cents,
                    currency=intent.currency,
                )
                v_status = str(verified.get("status") or "").lower()
                from utils.payments import _SUCCESS

                if v_status in _SUCCESS:
                    intent.status = PaymentIntent.Status.SUCCESSFUL
                    intent.settled_at = timezone.now()
                    meta["reconcile_verify"] = verified
                    intent.meta = meta
                    intent.save(update_fields=["status", "settled_at", "meta", "updated_at"])
                    release_hold_for_intent(intent)
                    if intent.kind == PaymentIntent.Kind.INVOICE_PAYOUT and intent.invoice_id:
                        from invoices.services import mark_invoice_payout_settled

                        mark_invoice_payout_settled(intent.invoice)
                    _emit_withdrawal_decided(intent.user, intent, approved=True)
                    return intent
            except Exception:  # noqa: BLE001 — keep PROCESSING; reconciler retries
                pass
            intent.save(update_fields=["meta", "updated_at"])
            return intent
        if transfer.status == "successful" and intent.processor == "dummy":
            intent.status = PaymentIntent.Status.SUCCESSFUL
            intent.settled_at = timezone.now()
            intent.save(update_fields=["status", "settled_at", "meta", "updated_at"])
            release_hold_for_intent(intent)
            if intent.kind == PaymentIntent.Kind.INVOICE_PAYOUT and intent.invoice_id:
                from invoices.services import mark_invoice_payout_settled

                mark_invoice_payout_settled(intent.invoice)
            _emit_withdrawal_decided(intent.user, intent, approved=True)
        elif transfer.status == "rejected" and (transfer.raw or {}).get("definite_decline", False):
            # AUDIT-002: unhold only on definite business decline (default False).
            intent.status = PaymentIntent.Status.REJECTED
            intent.admin_decision = PaymentIntent.AdminDecision.REJECT
            intent.save(update_fields=["status", "admin_decision", "meta", "updated_at"])
            reject_hold_for_intent(intent)
            if intent.kind == PaymentIntent.Kind.INVOICE_PAYOUT and intent.invoice_id:
                from invoices.services import mark_invoice_payout_failed

                mark_invoice_payout_failed(intent.invoice)
            _emit_withdrawal_decided(intent.user, intent, approved=False)
        else:
            # pending / unknown — PROCESSING + hold intact; Beat reconciler verifies.
            intent.save(update_fields=["meta", "updated_at"])
        return intent


class PayoutMethodListCreateView(generics.ListCreateAPIView):
    permission_classes = [IsMerchantOrInvestor]
    serializer_class = PayoutMethodSerializer

    def get_queryset(self):
        return PayoutMethod.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        obj = serializer.save(user=self.request.user)
        if obj.is_default:
            PayoutMethod.objects.filter(user=self.request.user).exclude(pk=obj.pk).update(is_default=False)


class PayoutMethodDeleteView(generics.DestroyAPIView):
    permission_classes = [IsMerchantOrInvestor]
    serializer_class = PayoutMethodSerializer

    def get_queryset(self):
        return PayoutMethod.objects.filter(user=self.request.user)


class DepositView(APIView):
    permission_classes = [IsMerchantOrInvestor, HasApprovedActorVerification]

    def post(self, request):
        from payments.idempotency import (
            create_payment_intent,
            existing_intent_response,
            resolve_idempotency_key,
        )

        ser = DepositSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        amount = ser.validated_data["amount_cents"]
        idem = resolve_idempotency_key(
            request, ser.validated_data.get("idempotency_key")
        )
        if not idem:
            return Response(
                {"detail": "Idempotency-Key header or body field is required."},
                status=400,
            )
        prior = existing_intent_response(
            idem,
            user_id=request.user.id,
            amount_cents=amount,
            kind=PaymentIntent.Kind.DEPOSIT,
        )
        if prior is not None:
            return prior

        result = payment_util.create_deposit(
            str(request.user.id),
            amount,
            currency=settings.DEFAULT_CURRENCY,
            idempotency_key=idem,
            customer_email=getattr(request.user, "email", None),
        )
        if not result.success or result.status == "rejected":
            return Response(
                {"detail": result.message or "Deposit could not be created."},
                status=400,
            )
        meta = dict(result.raw or {})
        # Remember which portal started the deposit, so the confirmation links to the same portal.
        if ser.validated_data.get("role"):
            meta["portal"] = ser.validated_data["role"]
        intent, existed = create_payment_intent(
            user=request.user,
            kind=PaymentIntent.Kind.DEPOSIT,
            amount_cents=amount,
            currency=settings.DEFAULT_CURRENCY,
            status=result.status
            if result.status in dict(PaymentIntent.Status.choices)
            else PaymentIntent.Status.PENDING,
            processor=result.processor,
            processor_ref=result.processor_ref,
            idempotency_key=idem,
            settled_at=timezone.now() if result.status == "successful" else None,
            expires_at=intent_expiry_at(PaymentIntent.Kind.DEPOSIT),
            meta=meta,
        )
        if existed:
            return Response(PaymentIntentSerializer(intent).data)
        if result.checkout_url or result.status == "pending":
            base = settings.FRONTEND_BASE_URL.rstrip("/")
            meta["checkout_url"] = (
                result.checkout_url
                or f"{base}/payments/return?payment={intent.id}&ref={intent.processor_ref}"
            )
            if "payment=" not in meta["checkout_url"]:
                sep = "&" if "?" in meta["checkout_url"] else "?"
                meta["checkout_url"] = f"{meta['checkout_url']}{sep}payment={intent.id}"
            if "ref=" not in meta["checkout_url"]:
                sep = "&" if "?" in meta["checkout_url"] else "?"
                meta["checkout_url"] = (
                    f"{meta['checkout_url']}{sep}ref={intent.processor_ref}"
                )
            intent.meta = meta
            intent.save(update_fields=["meta", "updated_at"])
        if result.status == "successful":
            _settle_deposit(intent, role=ser.validated_data.get("role") or request.data.get("role"))
        return Response(PaymentIntentSerializer(intent).data, status=status.HTTP_201_CREATED)


class WithdrawalView(APIView):
    permission_classes = [IsMerchantOrInvestor, HasApprovedActorVerification]

    @transaction.atomic
    def post(self, request):
        from payments.idempotency import (
            create_payment_intent,
            existing_intent_response,
            resolve_idempotency_key,
        )

        ser = WithdrawalSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        amount = ser.validated_data["amount_cents"]
        method = PayoutMethod.objects.filter(
            user=request.user, id=ser.validated_data["payout_method_id"]
        ).first()
        if not method:
            return Response({"detail": "Payout method not found."}, status=404)
        idem = resolve_idempotency_key(
            request, ser.validated_data.get("idempotency_key")
        )
        if not idem:
            return Response(
                {"detail": "Idempotency-Key header or body field is required."},
                status=400,
            )
        prior = existing_intent_response(
            idem,
            user_id=request.user.id,
            amount_cents=amount,
            kind=PaymentIntent.Kind.WITHDRAWAL,
        )
        if prior is not None:
            return prior

        from admin_ops.fees import bps_of, current_fees
        from balances.services import merchant_unrestricted_available_cents, record_fee

        fees = current_fees()
        fee_cents = bps_of(amount, fees.withdrawal_fee_bps)
        total_debit = amount + fee_cents
        unrestricted = merchant_unrestricted_available_cents(request.user)
        if unrestricted < total_debit:
            return Response(
                {
                    "detail": (
                        "Insufficient withdrawable balance. Invoice funding is pool-tagged and "
                        "must be withdrawn via the invoice payout flow."
                    ),
                    "available_cents": unrestricted,
                    "required_cents": total_debit,
                    "withdrawal_fee_cents": fee_cents,
                },
                status=400,
            )

        result = payment_util.create_withdrawal(
            str(request.user.id),
            amount,
            method.account_ref,
            currency=settings.DEFAULT_CURRENCY,
            idempotency_key=idem,
        )
        intent, existed = create_payment_intent(
            user=request.user,
            kind=PaymentIntent.Kind.WITHDRAWAL,
            amount_cents=amount,
            currency=settings.DEFAULT_CURRENCY,
            status=PaymentIntent.Status.PENDING,
            processor=result.processor,
            processor_ref=result.processor_ref,
            payout_method=method,
            requires_admin_review=True,
            idempotency_key=idem,
            expires_at=intent_expiry_at(PaymentIntent.Kind.WITHDRAWAL),
            meta={
                **(result.raw or {}),
                "withdrawal_fee_cents": fee_cents,
                "total_debit_cents": total_debit,
                **({"portal": ser.validated_data["role"]} if ser.validated_data.get("role") else {}),
                "payout_snapshot": {
                    "account_ref": method.account_ref,
                    "payout_method_id": str(method.id),
                },
            },
        )
        if existed:
            return Response(PaymentIntentSerializer(intent).data)
        debit_available(
            request.user,
            amount,
            tx_type=BalanceTransaction.Type.WITHDRAWAL,
            destination_label=f"{method.label} — {method.account_ref[-4:]}",
            hold=True,
            payment_intent=intent,
            idempotency_key=f"wdr-hold-{intent.id}",
            ceiling_cents=unrestricted,
        )
        if fee_cents:
            # After amount hold, fee must fit in remaining unrestricted.
            record_fee(
                request.user,
                fee_cents,
                destination_label="Withdrawal fee",
                payment_intent=intent,
                idempotency_key=f"wdr-fee-{intent.id}",
                debit=True,
                ceiling_cents=max(0, unrestricted - amount),
            )
        _emit_withdrawal_submitted(request.user, intent, ser.validated_data.get("role"))
        return Response(PaymentIntentSerializer(intent).data, status=status.HTTP_201_CREATED)


class PaymentDetailView(generics.RetrieveAPIView):
    serializer_class = PaymentIntentSerializer

    def get_queryset(self):
        qs = PaymentIntent.objects.all()
        if getattr(self.request.user, "is_admin", False):
            return qs
        return qs.filter(user=self.request.user)


def _resolve_intent_for_webhook(processor_ref: str) -> PaymentIntent | None:
    intent = PaymentIntent.objects.filter(processor_ref=processor_ref).first()
    if intent or not processor_ref:
        return intent
    base = processor_ref.removesuffix("_xfer")
    intent = PaymentIntent.objects.filter(processor_ref=base).first()
    if intent:
        return intent
    return PaymentIntent.objects.filter(meta__transfer_ref=processor_ref).first()


_CHECKOUT_KINDS = (
    PaymentIntent.Kind.DEPOSIT,
    PaymentIntent.Kind.REPAYMENT,
    PaymentIntent.Kind.BUYER_SETTLEMENT,
    PaymentIntent.Kind.INVOICE_FUND,
)


def _apply_webhook_event(intent: PaymentIntent, event: payment_util.WebhookEvent) -> bool:
    """
    Mutate ledger/intent for a verified webhook event. Caller holds the row lock.
    Returns True when the event reached a terminal intent outcome (for applied_at).
    """
    # AUDIT-009/041: successful checkouts may settle past soft expiry within 48h only.
    soft_expired = intent.status == PaymentIntent.Status.EXPIRED or is_expired(intent)
    if soft_expired and not (
        event.status == "successful" and intent.kind in _CHECKOUT_KINDS
    ):
        if intent.status != PaymentIntent.Status.EXPIRED:
            intent.status = PaymentIntent.Status.EXPIRED
            intent.save(update_fields=["status", "updated_at"])
        return True
    if (
        event.status == "successful"
        and soft_expired
        and intent.kind in _CHECKOUT_KINDS
        and intent.expires_at
        and intent.expires_at < timezone.now() - timedelta(hours=48)
    ):
        meta = dict(intent.meta or {})
        meta["dead_letter"] = "late_capture"
        meta["unapplied_cents"] = intent.amount_cents
        intent.meta = meta
        intent.status = PaymentIntent.Status.SUCCESSFUL
        intent.settled_at = timezone.now()
        intent.save(update_fields=["status", "settled_at", "meta", "updated_at"])
        # AUDIT-041: park on platform suspense wallet when configured; else user hold.
        from django.conf import settings as dj_settings
        from django.contrib.auth import get_user_model

        suspense_user = intent.user
        pid = getattr(dj_settings, "PLATFORM_LEDGER_USER_ID", "") or ""
        if pid:
            platform_user = get_user_model().objects.filter(pk=pid).first()
            if platform_user is not None:
                suspense_user = platform_user
        credit_available(
            suspense_user,
            intent.amount_cents,
            tx_type=BalanceTransaction.Type.DEPOSIT,
            destination_label="Late capture suspense — ops review",
            payment_intent=intent,
            idempotency_key=f"late-capture-hold-{intent.id}",
        )
        emit(
            event_type="payment.late_capture",
            user=intent.user,
            notify_admins=True,
            role_scope="admin",
            notification={
                "category": "deposits",
                "kind": "alert",
                "title": "Late PSP capture parked for review",
                "body": f"Intent {intent.id} settled >48h after expiry.",
                "urgent": True,
                "href": "/admin/balance",
            },
            invalidate=[key("adminLedger"), key("notifications")],
            email=False,
            idempotency_key=f"payment.late_capture:{intent.id}",
        )
        return True

    if event.status == "successful":
        if intent.kind == PaymentIntent.Kind.DEPOSIT:
            if intent.status == PaymentIntent.Status.SUCCESSFUL:
                return True
            _settle_deposit(intent)
            return True
        if intent.kind == PaymentIntent.Kind.REPAYMENT:
            if intent.status == PaymentIntent.Status.SUCCESSFUL:
                return True
            _settle_invoice_repayment(intent)
            return True
        if intent.kind == PaymentIntent.Kind.BUYER_SETTLEMENT:
            if intent.status == PaymentIntent.Status.SUCCESSFUL:
                return True
            _settle_buyer_settlement(intent)
            return intent.status == PaymentIntent.Status.SUCCESSFUL
        if intent.kind == PaymentIntent.Kind.INVOICE_FUND:
            if intent.status != PaymentIntent.Status.SUCCESSFUL:
                _settle_invoice_fund(intent)
            return True
        if intent.kind in (
            PaymentIntent.Kind.WITHDRAWAL,
            PaymentIntent.Kind.INVOICE_PAYOUT,
        ):
            if intent.requires_admin_review and intent.admin_decision != PaymentIntent.AdminDecision.APPROVE:
                return False
            if intent.status in (
                PaymentIntent.Status.PENDING,
                PaymentIntent.Status.PROCESSING,
            ):
                intent.status = PaymentIntent.Status.SUCCESSFUL
                intent.settled_at = timezone.now()
                intent.save(update_fields=["status", "settled_at", "updated_at"])
                release_hold_for_intent(intent)
                if intent.kind == PaymentIntent.Kind.INVOICE_PAYOUT and intent.invoice_id:
                    from invoices.services import mark_invoice_payout_settled

                    mark_invoice_payout_settled(intent.invoice)
                _emit_withdrawal_decided(intent.user, intent, approved=True)
                return True
            return intent.status == PaymentIntent.Status.SUCCESSFUL
        return False

    if event.status != "rejected":
        return False

    if intent.kind in _CHECKOUT_KINDS and intent.status != PaymentIntent.Status.SUCCESSFUL:
        intent.status = PaymentIntent.Status.REJECTED
        intent.save(update_fields=["status", "updated_at"])
        return True
    if intent.kind in (
        PaymentIntent.Kind.WITHDRAWAL,
        PaymentIntent.Kind.INVOICE_PAYOUT,
    ) and intent.status in (
        PaymentIntent.Status.PENDING,
        PaymentIntent.Status.PROCESSING,
    ):
        intent.status = PaymentIntent.Status.REJECTED
        intent.save(update_fields=["status", "updated_at"])
        reject_hold_for_intent(intent)
        if intent.kind == PaymentIntent.Kind.INVOICE_PAYOUT and intent.invoice_id:
            from invoices.services import mark_invoice_payout_failed

            mark_invoice_payout_failed(intent.invoice)
        _emit_withdrawal_decided(intent.user, intent, approved=False)
        return True
    return False


class PaymentsWebhookView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        from django.db import IntegrityError

        body = request.body
        headers = {k: v for k, v in request.headers.items()}
        if not payment_util.verify_webhook_signature(headers, body):
            return Response({"detail": "Invalid signature."}, status=401)
        try:
            payload = json.loads(body.decode() or "{}")
            event = payment_util.parse_webhook(headers, body)
            event_id = payment_util.webhook_event_id(payload if isinstance(payload, dict) else {})
        except (ValueError, json.JSONDecodeError) as exc:
            return Response({"detail": f"Unusable webhook: {exc}"}, status=400)
        if not event_id:
            return Response({"detail": "event_id is required."}, status=400)

        intent = _resolve_intent_for_webhook(event.processor_ref)
        if not intent:
            return Response({"ok": True, "detail": "unknown_ref"})

        is_payout = intent.kind in (
            PaymentIntent.Kind.WITHDRAWAL,
            PaymentIntent.Kind.INVOICE_PAYOUT,
        )
        if event.status == "successful":
            if event.amount_cents is None:
                return Response({"detail": "Amount is required."}, status=400)
            if int(event.amount_cents) != int(intent.amount_cents):
                return Response({"detail": "Amount mismatch."}, status=400)
            if not event.currency or str(event.currency).upper() != str(intent.currency).upper():
                return Response({"detail": "Currency mismatch."}, status=400)
            # AUDIT-003/004: verify-before-credit; payouts use transfer verify.
            if intent.processor == "flutterwave":
                try:
                    if is_payout:
                        transfer_ref = str(
                            (intent.meta or {}).get("transfer_ref") or event.processor_ref
                        )
                        verified = payment_util.verify_flutterwave_transfer(
                            transfer_ref,
                            amount_cents=intent.amount_cents,
                            currency=intent.currency,
                        )
                    else:
                        verified = payment_util.verify_flutterwave_transaction(
                            intent.processor_ref
                        )
                except Exception as exc:  # noqa: BLE001 — surface as 502 to PSP for retry
                    return Response(
                        {"detail": f"Flutterwave verify failed: {exc}"},
                        status=502,
                    )
                v_status = str(verified.get("status") or "").lower()
                if v_status not in ("successful", "success", "completed"):
                    return Response({"ok": True, "detail": "not_successful_on_verify"})
                try:
                    v_cents = payment_util._amount_to_cents(verified)
                except ValueError:
                    v_cents = None
                if v_cents is not None and int(v_cents) != int(intent.amount_cents):
                    return Response({"detail": "Verified amount mismatch."}, status=400)
        elif event.status == "rejected" and is_payout and intent.processor == "flutterwave":
            # AUDIT-004: never unhold on reject webhook without matched transfer verify.
            transfer_ref = str((intent.meta or {}).get("transfer_ref") or event.processor_ref)
            try:
                verified = payment_util.verify_flutterwave_transfer(
                    transfer_ref,
                    amount_cents=intent.amount_cents,
                    currency=intent.currency,
                )
            except Exception as exc:  # noqa: BLE001
                return Response(
                    {"detail": f"Flutterwave transfer verify failed: {exc}"},
                    status=502,
                )
            v_status = str(verified.get("status") or "").lower()
            from utils.payments import _REJECTED

            if v_status not in _REJECTED:
                return Response({"ok": True, "detail": "not_rejected_on_verify"})
        elif event.amount_cents is not None and int(event.amount_cents) != int(intent.amount_cents):
            return Response({"detail": "Amount mismatch."}, status=400)
        elif event.currency and str(event.currency).upper() != str(intent.currency).upper():
            return Response({"detail": "Currency mismatch."}, status=400)

        # AUDIT-005: allow re-entry while applied_at is null (buyer-settle soft-fail retry).
        eid = event_id[:128]
        try:
            with transaction.atomic():
                delivery, created = PaymentWebhookDelivery.objects.select_for_update().get_or_create(
                    event_id=eid,
                    defaults={"processor_ref": event.processor_ref[:255]},
                )
                if not created and delivery.applied_at is not None:
                    return Response({"ok": True, "duplicate": True})
                intent = PaymentIntent.objects.select_for_update().get(pk=intent.pk)
                applied = _apply_webhook_event(intent, event)
                if applied and delivery.applied_at is None:
                    delivery.applied_at = timezone.now()
                    delivery.processor_ref = event.processor_ref[:255]
                    delivery.save(update_fields=["applied_at", "processor_ref"])
        except IntegrityError:
            with transaction.atomic():
                delivery = (
                    PaymentWebhookDelivery.objects.select_for_update().filter(event_id=eid).first()
                )
                if delivery is None or delivery.applied_at is not None:
                    return Response({"ok": True, "duplicate": True})
                intent = PaymentIntent.objects.select_for_update().get(pk=intent.pk)
                applied = _apply_webhook_event(intent, event)
                if applied and delivery.applied_at is None:
                    delivery.applied_at = timezone.now()
                    delivery.processor_ref = event.processor_ref[:255]
                    delivery.save(update_fields=["applied_at", "processor_ref"])
        return Response({"ok": True})


class PaymentSimulateSettleView(APIView):
    """
    Test-mode only: fire a signed dummy webhook for the caller's pending intent.
    Goes through the same verify → parse → amount → settle path as a real processor.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        if not allow_simulate_settle():
            return Response(
                {"detail": "Simulate settle is only available in test mode with dummy processor."},
                status=404,
            )
        intent = PaymentIntent.objects.filter(pk=pk).first()
        if not intent:
            return Response({"detail": "Not found."}, status=404)
        is_owner = intent.user_id == request.user.id
        is_admin = getattr(request.user, "is_admin", False)
        if not is_owner and not is_admin:
            return Response({"detail": "Not found."}, status=404)
        if intent.processor != "dummy":
            return Response({"detail": "Only dummy intents can be simulate-settled."}, status=400)
        if intent.status == PaymentIntent.Status.SUCCESSFUL:
            return Response(PaymentIntentSerializer(intent).data)
        if intent.status == PaymentIntent.Status.EXPIRED or is_expired(intent):
            return Response({"detail": "Intent expired.", "code": "intent_expired"}, status=400)
        if intent.status not in (
            PaymentIntent.Status.PENDING,
            PaymentIntent.Status.PROCESSING,
        ):
            return Response({"detail": f"Intent status is {intent.status}."}, status=400)

        body, headers = payment_util.build_signed_dummy_webhook_body(
            processor_ref=intent.processor_ref,
            amount_cents=intent.amount_cents,
            currency=intent.currency,
            status="successful",
        )
        if not payment_util.verify_webhook_signature(headers, body):
            return Response({"detail": "Internal signature failed."}, status=500)
        try:
            event = payment_util.parse_webhook(headers, body)
        except (ValueError, json.JSONDecodeError) as exc:
            return Response({"detail": str(exc)}, status=400)

        with transaction.atomic():
            locked = PaymentIntent.objects.select_for_update().get(pk=intent.pk)
            if locked.status == PaymentIntent.Status.SUCCESSFUL:
                return Response(PaymentIntentSerializer(locked).data)
            _apply_webhook_event(locked, event)
            locked.refresh_from_db()
            meta = dict(locked.meta or {})
            meta["simulated_settle"] = True
            meta["settlement_path"] = "checkout_webhook"
            locked.meta = meta
            locked.save(update_fields=["meta", "updated_at"])

        locked.refresh_from_db()
        return Response(PaymentIntentSerializer(locked).data)


class RuntimeConfigView(APIView):
    """Runtime flags for SPA visibility (no secrets). AUDIT-042: auth outside DEBUG."""

    permission_classes = [permissions.AllowAny]

    def get(self, request):
        from django.conf import settings as dj_settings

        from common.runtime import is_prod

        # AUDIT-042: require auth whenever DEBUG is off (staging + prod).
        if not dj_settings.DEBUG and not request.user.is_authenticated:
            return Response({"detail": "Authentication required."}, status=401)
        data = runtime_public_dict()
        if is_prod():
            data.pop("auth_stub_mode", None)
            data.pop("simulate_settle_enabled", None)
        return Response(data)


class AdminLedgerListView(generics.ListAPIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("ledger.read",)
    serializer_class = PaymentIntentSerializer

    def get_queryset(self):
        return PaymentIntent.objects.filter(
            status__in=[PaymentIntent.Status.PENDING, PaymentIntent.Status.PROCESSING],
            requires_admin_review=True,
        )


class AdminLedgerDecideView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("ledger.decide",)

    def post(self, request, pk):
        # AUDIT-003: do not wrap payout approve in one atomic with the PSP HTTP call.
        ser = LedgerDecideSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        decision = ser.validated_data["decision"]
        if decision == "approve":
            with transaction.atomic():
                intent = PaymentIntent.objects.select_for_update().get(pk=pk)
                if intent.status != PaymentIntent.Status.PENDING:
                    return Response({"detail": "Not pending."}, status=400)
                if intent.kind == PaymentIntent.Kind.DEPOSIT:
                    intent.admin_decision = PaymentIntent.AdminDecision.APPROVE
                    intent.save(update_fields=["admin_decision", "updated_at"])
                    _settle_deposit(intent)
                    intent.refresh_from_db()
                    return Response(PaymentIntentSerializer(intent).data)
                intent_id = intent.pk
            try:
                intent = _approve_payout_intent(
                    PaymentIntent.objects.get(pk=intent_id)
                )
            except Exception as exc:  # noqa: BLE001 — surface transfer errors
                return Response({"detail": str(exc)}, status=502)
            intent.refresh_from_db()
            return Response(PaymentIntentSerializer(intent).data)

        with transaction.atomic():
            intent = PaymentIntent.objects.select_for_update().get(pk=pk)
            if intent.status != PaymentIntent.Status.PENDING:
                return Response({"detail": "Not pending."}, status=400)
            intent.status = PaymentIntent.Status.REJECTED
            intent.admin_decision = PaymentIntent.AdminDecision.REJECT
            intent.save(update_fields=["status", "admin_decision", "updated_at"])
            if intent.kind in (
                PaymentIntent.Kind.WITHDRAWAL,
                PaymentIntent.Kind.INVOICE_PAYOUT,
            ):
                reject_hold_for_intent(intent)
                if intent.kind == PaymentIntent.Kind.INVOICE_PAYOUT and intent.invoice_id:
                    from invoices.services import mark_invoice_payout_failed

                    mark_invoice_payout_failed(intent.invoice)
                _emit_withdrawal_decided(intent.user, intent, approved=False)
            intent.refresh_from_db()
            return Response(PaymentIntentSerializer(intent).data)
