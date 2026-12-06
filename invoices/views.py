from django.db.models import Q, Sum
from django.http import FileResponse, Http404
from rest_framework import generics, permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from common.permissions import (
    HasAdminCapability,
    HasApprovedKyc,
    HasApprovedKyb,
    IsAdmin,
    IsInvestor,
    IsMerchant,
    user_has_admin_capability,
)
from invoices.models import Invoice, InvoiceAcknowledgement, InvoiceDocument
from invoices.serializers import (
    FundSerializer,
    InsuranceSerializer,
    InvoiceApplySerializer,
    InvoiceCreateSerializer,
    InvoiceDocumentSerializer,
    InvoiceSerializer,
    OwnerFundSerializer,
    OwnerRejectSerializer,
    RepaySerializer,
    ReviewSerializer,
    WithdrawFundingSerializer,
)
from invoices.services import (
    apply_invoice_to_pool,
    fund_invoice,
    generate_invoice_code,
    owner_reject_invoice,
    repay_invoice,
    review_invoice,
    set_insurance,
    withdraw_funding,
)
from cosign.models import CoSigner
from pools.models import PoolLoanTier
from notifications.emit import emit
from notifications.keys import key
from payments.models import PayoutMethod
from pools.models import Pool


class MerchantDashboardView(APIView):
    permission_classes = [IsMerchant]

    def get(self, request):
        from balances.activity import flow, percent_change, period_bounds
        from balances.models import BalanceTransaction

        invoices = Invoice.objects.filter(merchant=request.user.merchant_profile)
        _now, current_start, previous_start = period_bounds()
        inflow_types = [BalanceTransaction.Type.FUNDING, BalanceTransaction.Type.DEPOSIT]
        outflow_types = [
            BalanceTransaction.Type.WITHDRAWAL,
            BalanceTransaction.Type.REPAYMENT,
            BalanceTransaction.Type.FEE,
        ]
        inflows = flow(request.user, inflow_types, current_start, _now)
        inflows_prev = flow(request.user, inflow_types, previous_start, current_start)
        outflows = flow(request.user, outflow_types, current_start, _now)
        outflows_prev = flow(request.user, outflow_types, previous_start, current_start)
        repayments = flow(request.user, [BalanceTransaction.Type.REPAYMENT], current_start, _now)
        repayments_prev = flow(request.user, [BalanceTransaction.Type.REPAYMENT], previous_start, current_start)
        fees = flow(request.user, [BalanceTransaction.Type.FEE], current_start, _now)
        funding = flow(request.user, [BalanceTransaction.Type.FUNDING], current_start, _now)
        funding_prev = flow(request.user, [BalanceTransaction.Type.FUNDING], previous_start, current_start)
        awaiting = (
            invoices.filter(payout_status__in=["ready", "pending"]).aggregate(s=Sum("funded_amount_cents"))["s"] or 0
        )
        due = (
            invoices.filter(payout_status="settled")
            .exclude(finance_step="finance_repaid")
            .aggregate(s=Sum("outstanding_cents"))["s"]
            or 0
        )
        settled = invoices.filter(payout_status="settled")
        settled_count = settled.count()
        on_time = settled.exclude(repayment_state="overdue").count()
        closed = invoices.filter(finance_step="finance_repaid").count()
        return Response(
            {
                "invoice_count": invoices.count(),
                "outstanding_cents": invoices.aggregate(s=Sum("outstanding_cents"))["s"] or 0,
                "funded_cents": invoices.aggregate(s=Sum("funded_amount_cents"))["s"] or 0,
                "pending_review": invoices.filter(review_status="pending_review").count(),
                "ready_to_withdraw": invoices.filter(payout_status="ready").count(),
                "period_label": "30D",
                "period_inflows_cents": inflows,
                "period_outflows_cents": outflows,
                "net_cashflow_cents": inflows - outflows,
                "inflows_delta": percent_change(inflows, inflows_prev),
                "outflows_delta": percent_change(outflows, outflows_prev),
                "net_cashflow_delta": percent_change(inflows - outflows, inflows_prev - outflows_prev),
                "funding_received_cents": funding,
                "funding_received_delta": percent_change(funding, funding_prev),
                "awaiting_withdrawal_cents": awaiting,
                "due_for_repayment_cents": due,
                "repayments_cents": repayments,
                "repayments_delta": percent_change(repayments, repayments_prev),
                "fees_cents": fees,
                "invoices_closed": closed,
                "overdue_count": invoices.filter(repayment_state="overdue").count(),
                "on_time_rate": round(100 * on_time / settled_count) if settled_count else None,
                "completed_financing": invoices.filter(funded_amount_cents__gt=0).count(),
            }
        )


class MerchantInvoiceListCreateView(APIView):
    permission_classes = [IsMerchant]

    def get(self, request):
        from django.db.models import Q

        owned = Q(merchant=request.user.merchant_profile)
        cosigning = Q(cosigners__party_user=request.user) | Q(
            cosigners__invite__invitee_email__iexact=request.user.email
        )
        qs = (
            Invoice.objects.filter(owned | cosigning)
            .distinct()
            .prefetch_related("documents", "cosigners")
        )
        status_q = request.query_params.get("status")
        if status_q:
            qs = qs.filter(display_status=status_q)
        return Response(InvoiceSerializer(qs, many=True).data)

    def post(self, request):
        if not HasApprovedKyb().has_permission(request, self):
            return Response({"detail": HasApprovedKyb.message, "code": "kyb"}, status=403)
        ser = InvoiceCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        if not (
            data["ack_repayment_terms"]
            and data["ack_late_penalties"]
            and data["ack_contract_enforcement"]
        ):
            return Response({"detail": "All acknowledgements required."}, status=400)

        from rest_framework.exceptions import ValidationError as DRFValidationError

        from invoices.services import validate_funding_amounts

        loan = data["loan_amount_cents"]
        total = data["total_amount_cents"]
        try:
            validate_funding_amounts(total, loan)
        except DRFValidationError as err:
            return Response(err.detail, status=400)
        invoice = Invoice.objects.create(
            code=generate_invoice_code(),
            name=data["name"],
            title=data.get("title") or data["name"],
            merchant=request.user.merchant_profile,
            buyer_name=data.get("buyer_name", ""),
            industry=data.get("industry") or request.user.merchant_profile.industry,
            country=data.get("country") or request.user.country,
            years_in_operation_snapshot=data.get("years_in_operation")
            or request.user.merchant_profile.years_in_operation,
            loan_amount_cents=loan,
            total_amount_cents=total,
            amount_left_cents=loan,
            duration_days=data.get("duration_days") or 30,
            repayment_amount_cents=loan,
            outstanding_cents=0,
            review_status=Invoice.ReviewStatus.DRAFT,
            display_status=Invoice.DisplayStatus.PENDING,
            finance_step=Invoice.FinanceStep.CREATED,
        )
        for kind, flag in (
            (InvoiceAcknowledgement.Kind.REPAYMENT_TERMS, "ack_repayment_terms"),
            (InvoiceAcknowledgement.Kind.LATE_PENALTIES, "ack_late_penalties"),
            (InvoiceAcknowledgement.Kind.CONTRACT_ENFORCEMENT, "ack_contract_enforcement"),
        ):
            if data[flag]:
                InvoiceAcknowledgement.objects.create(invoice=invoice, kind=kind)

        upload = request.FILES.get("file")
        if upload:
            InvoiceDocument.objects.create(invoice=invoice, name=upload.name, file=upload)

        merchant_name = request.user.full_name or request.user.email
        CoSigner.objects.create(
            invoice=invoice,
            party_user=request.user,
            party_name=merchant_name,
            status=CoSigner.Status.PENDING,
        )

        emit(
            event_type="invoice.created",
            user=request.user,
            notify_admins=True,
            role_scope="merchant",
            notification={
                "category": "invoiceUpdates",
                "kind": "send",
                "title": f"Invoice {invoice.code} created",
                "body": "Invite a cosigner and complete DocuSign before applying to a pool.",
                "href": f"/merchant/invoices/{invoice.id}",
            },
            invalidate=[
                key("merchantInvoices"),
                key("merchantInvoice", str(invoice.id)),
                key("merchantDashboard"),
                key("adminInvoices"),
                key("adminDashboard"),
                key("notifications"),
            ],
            email=False,
        )
        return Response(InvoiceSerializer(invoice).data, status=201)


class MerchantInvoiceApplyView(APIView):
    permission_classes = [IsMerchant, HasApprovedKyb]

    def post(self, request, pk):
        ser = InvoiceApplySerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        invoice = Invoice.objects.filter(pk=pk, merchant=request.user.merchant_profile).first()
        if not invoice:
            return Response({"detail": "Invoice not found."}, status=404)
        pool = Pool.objects.filter(pk=ser.validated_data["pool_id"], status="active", closed=False).first()
        if not pool:
            return Response({"detail": "Pool not found or inactive."}, status=404)
        tier = PoolLoanTier.objects.filter(pk=ser.validated_data["loan_tier_id"], pool=pool).first()
        if not tier:
            return Response({"detail": "Loan tier not found for this pool."}, status=404)
        apply_invoice_to_pool(
            invoice,
            pool,
            tier,
            ack_pool_terms=ser.validated_data.get("ack_pool_terms", True),
        )
        return Response(InvoiceSerializer(invoice).data)


class MerchantInvoiceDetailView(generics.RetrieveAPIView):
    permission_classes = [IsMerchant]
    serializer_class = InvoiceSerializer

    def get_queryset(self):
        user = self.request.user
        owned = Q(merchant=user.merchant_profile)
        cosigning = Q(cosigners__party_user=user) | Q(
            cosigners__invite__invitee_email__iexact=user.email
        )
        return (
            Invoice.objects.filter(owned | cosigning)
            .distinct()
            .prefetch_related("documents", "cosigners")
        )


class MerchantInvoiceDocumentView(APIView):
    permission_classes = [IsMerchant]

    def post(self, request, pk):
        invoice = Invoice.objects.get(pk=pk, merchant=request.user.merchant_profile)
        upload = request.FILES.get("file")
        if not upload:
            return Response({"detail": "file required"}, status=400)
        doc = InvoiceDocument.objects.create(
            invoice=invoice,
            name=request.data.get("name") or upload.name,
            file=upload,
            visibility=request.data.get("visibility") or "available",
        )
        return Response(InvoiceDocumentSerializer(doc).data, status=201)


class MerchantWithdrawFundingView(APIView):
    permission_classes = [IsMerchant, HasApprovedKyb]

    def post(self, request, pk):
        ser = WithdrawFundingSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        invoice = Invoice.objects.get(pk=pk, merchant=request.user.merchant_profile)
        method = PayoutMethod.objects.filter(
            user=request.user, id=ser.validated_data["payout_method_id"]
        ).first()
        if not method:
            return Response({"detail": "Payout method not found."}, status=404)
        invoice = withdraw_funding(invoice, method)
        return Response(InvoiceSerializer(invoice).data)


class MerchantRepayView(APIView):
    """Start a processor checkout for invoice repayment (no wallet balance required)."""

    permission_classes = [IsMerchant, HasApprovedKyb]

    def post(self, request, pk):
        from django.conf import settings
        from django.utils import timezone
        from rest_framework import status as http_status

        from invoices.services import user_can_repay_invoice
        from payments.models import PaymentIntent
        from payments.serializers import PaymentIntentSerializer
        from payments.views import _settle_invoice_repayment
        from utils import payments as payment_util

        ser = RepaySerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        invoice = Invoice.objects.filter(pk=pk).first()
        if not invoice or not user_can_repay_invoice(request.user, invoice):
            return Response({"detail": "Invoice not found."}, status=404)
        if invoice.payout_status != Invoice.PayoutStatus.SETTLED:
            return Response(
                {"detail": "Repayment unlocks after funding withdrawal settles."},
                status=400,
            )
        if invoice.finance_step == Invoice.FinanceStep.FINANCE_REPAID or invoice.outstanding_cents <= 0:
            return Response({"detail": "Invoice already repaid."}, status=400)

        amount = min(int(ser.validated_data["amount_cents"]), int(invoice.outstanding_cents))
        if amount <= 0:
            return Response({"detail": "amount_cents must be positive."}, status=400)

        from payments.idempotency import (
            create_payment_intent,
            existing_intent_response,
            resolve_idempotency_key,
        )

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
            kind=PaymentIntent.Kind.REPAYMENT,
        )
        if prior is not None:
            return prior
        if PaymentIntent.objects.filter(
            invoice=invoice,
            kind=PaymentIntent.Kind.REPAYMENT,
            status=PaymentIntent.Status.PENDING,
        ).exists():
            return Response(
                {
                    "detail": "A repayment for this invoice is already pending.",
                    "code": "repay_in_flight",
                },
                status=400,
            )

        result = payment_util.create_deposit(
            str(request.user.id),
            amount,
            currency=settings.DEFAULT_CURRENCY,
            idempotency_key=idem,
            customer_email=getattr(request.user, "email", None),
        )
        meta = dict(result.raw or {})
        meta["purpose"] = "invoice_repayment"
        meta["invoice_id"] = str(invoice.id)
        from payments.expiry import intent_expiry_at

        intent, existed = create_payment_intent(
            user=request.user,
            kind=PaymentIntent.Kind.REPAYMENT,
            amount_cents=amount,
            currency=settings.DEFAULT_CURRENCY,
            invoice=invoice,
            status=result.status
            if result.status in dict(PaymentIntent.Status.choices)
            else PaymentIntent.Status.PENDING,
            processor=result.processor,
            processor_ref=result.processor_ref,
            idempotency_key=idem,
            settled_at=timezone.now() if result.status == "successful" else None,
            expires_at=intent_expiry_at(PaymentIntent.Kind.REPAYMENT),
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
            intent.meta = meta
            intent.save(update_fields=["meta", "updated_at"])

        if result.status == "successful":
            _settle_invoice_repayment(intent)

        return Response(
            PaymentIntentSerializer(intent).data,
            status=http_status.HTTP_201_CREATED,
        )


class MerchantBuyerSettlementView(APIView):
    """Mint a processor checkout for the buyer to pay the invoice face amount."""

    permission_classes = [IsMerchant, HasApprovedKyb]

    def post(self, request, pk):
        from django.conf import settings
        from django.utils import timezone
        from rest_framework import status as http_status

        from invoices.services import (
            ensure_buyer_settlement_token,
            user_can_repay_invoice,
        )
        from payments.models import PaymentIntent
        from payments.serializers import PaymentIntentSerializer
        from payments.views import _settle_buyer_settlement
        from utils import payments as payment_util

        invoice = Invoice.objects.filter(pk=pk).first()
        if not invoice or not user_can_repay_invoice(request.user, invoice):
            return Response({"detail": "Invoice not found."}, status=404)
        if invoice.finance_step == Invoice.FinanceStep.FINANCE_REPAID and invoice.buyer_settled_cents > 0:
            return Response({"detail": "Buyer settlement already completed."}, status=400)
        # AUDIT-012: block buyer checkout until funding withdrawal has settled.
        if invoice.payout_status != Invoice.PayoutStatus.SETTLED:
            return Response(
                {
                    "detail": "Buyer settlement unlocks after funding withdrawal settles.",
                    "code": "debt_not_repayable",
                },
                status=400,
            )
        face = int(invoice.total_amount_cents or 0)
        if face <= 0:
            return Response({"detail": "Invoice face amount is missing."}, status=400)

        from payments.idempotency import (
            create_payment_intent,
            existing_intent_response,
            resolve_idempotency_key,
        )

        token = ensure_buyer_settlement_token(invoice)
        idem = resolve_idempotency_key(request)
        if not idem:
            return Response(
                {"detail": "Idempotency-Key header or body field is required."},
                status=400,
            )
        prior = existing_intent_response(
            idem,
            user_id=request.user.id,
            amount_cents=face,
            kind=PaymentIntent.Kind.BUYER_SETTLEMENT,
        )
        if prior is not None:
            return prior

        result = payment_util.create_deposit(
            str(request.user.id),
            face,
            currency=settings.DEFAULT_CURRENCY,
            idempotency_key=idem,
            customer_email=getattr(request.user, "email", None),
        )
        meta = dict(result.raw or {})
        meta["purpose"] = "buyer_settlement"
        meta["invoice_id"] = str(invoice.id)
        meta["buyer_settlement_token"] = token
        from payments.expiry import intent_expiry_at

        intent, existed = create_payment_intent(
            user=request.user,
            kind=PaymentIntent.Kind.BUYER_SETTLEMENT,
            amount_cents=face,
            currency=settings.DEFAULT_CURRENCY,
            invoice=invoice,
            status=result.status
            if result.status in dict(PaymentIntent.Status.choices)
            else PaymentIntent.Status.PENDING,
            processor=result.processor,
            processor_ref=result.processor_ref,
            idempotency_key=idem,
            settled_at=timezone.now() if result.status == "successful" else None,
            expires_at=intent_expiry_at(PaymentIntent.Kind.BUYER_SETTLEMENT),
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
            intent.meta = meta
            intent.save(update_fields=["meta", "updated_at"])

        if result.status == "successful":
            _settle_buyer_settlement(intent)

        return Response(
            PaymentIntentSerializer(intent).data,
            status=http_status.HTTP_201_CREATED,
        )


class MerchantRepaymentRemindView(APIView):
    """Rate-limited manual reminder to owner + signed cosigners."""

    permission_classes = [IsMerchant, HasApprovedKyb]

    def post(self, request, pk):
        from invoices.services import send_repayment_reminders, user_can_access_invoice_merchant

        invoice = Invoice.objects.filter(pk=pk).first()
        if not invoice or not user_can_access_invoice_merchant(request.user, invoice):
            return Response({"detail": "Invoice not found."}, status=404)
        if invoice.outstanding_cents <= 0:
            return Response({"detail": "Nothing outstanding to remind about."}, status=400)
        sent = send_repayment_reminders(force_invoice_id=invoice.id)
        return Response({"sent": sent})


class MerchantPoolBrowseView(generics.ListAPIView):
    permission_classes = [IsMerchant]
    from pools.serializers import PoolSerializer

    serializer_class = PoolSerializer

    def get_queryset(self):
        from pools.models import Pool

        return Pool.objects.filter(status="active", closed=False)


class InvestorDashboardView(APIView):
    permission_classes = [IsInvestor]

    def get(self, request):
        from balances.activity import (
            earning_streak_months,
            flow,
            interest_series_for,
            percent_change,
            period_bounds,
            return_queryset,
        )
        from balances.models import BalanceTransaction
        from balances.services import get_or_create_balance
        from pools.models import PoolPosition

        from admin_ops.fees import current_fees

        positions = PoolPosition.objects.filter(
            investor=request.user.investor_profile
        ).select_related("pool").prefetch_related("pool__loan_tiers")
        deployed = positions.aggregate(s=Sum("principal_cents"))["s"] or 0
        custom = positions.filter(pool__type="custom").aggregate(s=Sum("principal_cents"))["s"] or 0
        central = positions.filter(pool__type="centralized").aggregate(s=Sum("principal_cents"))["s"] or 0
        balance = get_or_create_balance(request.user)
        _now, current_start, previous_start = period_bounds()
        inflow_types = [
            BalanceTransaction.Type.DEPOSIT,
            BalanceTransaction.Type.RETURN,
            BalanceTransaction.Type.POOL_WITHDRAW,
        ]
        outflow_types = [
            BalanceTransaction.Type.WITHDRAWAL,
            BalanceTransaction.Type.POOL_ALLOCATE,
            BalanceTransaction.Type.FEE,
        ]
        inflows = flow(request.user, inflow_types, current_start, _now)
        inflows_prev = flow(request.user, inflow_types, previous_start, current_start)
        outflows = flow(request.user, outflow_types, current_start, _now)
        outflows_prev = flow(request.user, outflow_types, previous_start, current_start)
        returns = flow(request.user, [BalanceTransaction.Type.RETURN], current_start, _now)
        fees = flow(request.user, [BalanceTransaction.Type.FEE], current_start, _now)
        pending_returns = (
            BalanceTransaction.objects.filter(
                balance__user=request.user,
                type=BalanceTransaction.Type.RETURN,
                status=BalanceTransaction.Status.PENDING,
            ).aggregate(s=Sum("amount_cents"))["s"]
            or 0
        )
        equity = balance.available_cents + balance.held_cents + deployed
        streak = earning_streak_months(request.user)
        returns_all = return_queryset(request.user).aggregate(s=Sum("amount_cents"))["s"] or 0

        weighted = 0
        weight_principal = 0
        for pos in positions.filter(principal_cents__gt=0):
            pool = pos.pool
            rate_bps = pool.target_return_bps
            if rate_bps is None:
                tier_rates = [t.interest_bps for t in pool.loan_tiers.all()]
                if not tier_rates:
                    continue
                rate_bps = sum(tier_rates) // len(tier_rates)
            weighted += pos.principal_cents * rate_bps
            weight_principal += pos.principal_cents
        blended_net_yield_bps = None
        if weight_principal > 0:
            gross_bps = weighted // weight_principal
            platform_fee_bps = int(current_fees().platform_fee_bps or 0)
            blended_net_yield_bps = gross_bps * (10_000 - platform_fee_bps) // 10_000

        return Response(
            {
                "total_invested_cents": deployed,
                "active_positions": positions.filter(principal_cents__gt=0).count(),
                "available_cents": balance.available_cents,
                "held_cents": balance.held_cents,
                "updated_at": balance.updated_at,
                "equity_cents": equity,
                "deployed_cents": deployed,
                "pending_returns_cents": pending_returns,
                "utilization_pct": round(100 * deployed / equity) if equity else 0,
                "custom_principal_cents": custom,
                "central_principal_cents": central,
                "period_label": "30D",
                "inflows_cents": inflows,
                "outflows_cents": outflows,
                "net_cashflow_cents": inflows - outflows,
                "inflows_delta": percent_change(inflows, inflows_prev),
                "outflows_delta": percent_change(outflows, outflows_prev),
                "net_cashflow_delta": percent_change(inflows - outflows, inflows_prev - outflows_prev),
                "net_pnl_cents": returns - fees,
                "earnings_to_date_cents": returns_all,
                "earning_streak_months": streak,
                "blended_net_yield_bps": blended_net_yield_bps,
                "range": request.query_params.get("range", "monthly"),
                "interest_series": interest_series_for(return_queryset(request.user)),
            }
        )


def _investor_visible_invoices(user):
    """Invoices an investor may see: own manual-pool requests, or auto-pool member invoices."""
    from pools.models import Pool, PoolPosition

    investor = getattr(user, "investor_profile", None)
    if investor is None:
        return Invoice.objects.none()

    owned_manual = Pool.objects.filter(owner_investor=investor, auto_funding=False).values_list(
        "id", flat=True
    )
    member_auto = PoolPosition.objects.filter(
        investor=investor, pool__auto_funding=True
    ).values_list("pool_id", flat=True)

    return (
        Invoice.objects.filter(inactive=False)
        .filter(Q(pool_id__in=owned_manual) | Q(pool_id__in=member_auto))
        .prefetch_related("documents", "cosigners")
    )


class InvestorInvoiceListView(generics.ListAPIView):
    permission_classes = [IsInvestor]
    serializer_class = InvoiceSerializer

    def get_queryset(self):
        qs = _investor_visible_invoices(self.request.user)
        pool_id = self.request.query_params.get("pool_id")
        if pool_id:
            qs = qs.filter(pool_id=pool_id)
        # Manual owner queue: include pending_review + approved awaiting fund.
        status = self.request.query_params.get("status")
        if status == "financing_requests":
            qs = qs.filter(
                review_status__in=[
                    Invoice.ReviewStatus.PENDING_REVIEW,
                    Invoice.ReviewStatus.APPROVED,
                ],
                funded_amount_cents=0,
            )
        elif status:
            qs = qs.filter(review_status=status)
        else:
            qs = qs.filter(
                review_status__in=[
                    Invoice.ReviewStatus.PENDING_REVIEW,
                    Invoice.ReviewStatus.APPROVED,
                ]
            )
        return qs


class InvestorInvoiceDetailView(generics.RetrieveAPIView):
    permission_classes = [IsInvestor]
    serializer_class = InvoiceSerializer

    def get_queryset(self):
        return _investor_visible_invoices(self.request.user)


class InvestorOwnerRejectInvoiceView(APIView):
    permission_classes = [IsInvestor, HasApprovedKyc]

    def post(self, request, pk):
        ser = OwnerRejectSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        invoice = Invoice.objects.select_related("pool").get(pk=pk)
        owner_reject_invoice(
            invoice,
            request.user.investor_profile,
            reason=ser.validated_data["reason"],
        )
        invoice.refresh_from_db()
        return Response(InvoiceSerializer(invoice).data)


class InvestorOwnerFundInvoiceView(APIView):
    """Start processor checkout so the manual-pool owner funds an invoice directly."""

    permission_classes = [IsInvestor, HasApprovedKyc]

    def post(self, request, pk):
        from django.conf import settings
        from django.db import transaction
        from rest_framework import status as http_status
        from rest_framework.exceptions import ValidationError as DRFValidationError

        from invoices.services import _assert_fundable
        from payments.expiry import intent_expiry_at
        from payments.idempotency import (
            create_payment_intent,
            existing_intent_response,
            resolve_idempotency_key,
        )
        from payments.models import PaymentIntent
        from payments.serializers import PaymentIntentSerializer
        from payments.views import _settle_invoice_fund
        from utils import payments as payment_util

        ser = OwnerFundSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        investor = request.user.investor_profile

        # AUDIT-009: create the PaymentIntent inside the same lock window as the
        # open-intent check so concurrent double-clicks cannot mint two checkouts.
        with transaction.atomic():
            invoice = (
                Invoice.objects.select_for_update(of=("self",))
                .select_related("pool", "pool__owner_investor")
                .get(pk=pk)
            )
            if not invoice.pool_id or invoice.pool.auto_funding:
                return Response(
                    {
                        "detail": "Direct funding is only available on manual pools.",
                        "code": "manual_only",
                    },
                    status=400,
                )
            if invoice.pool.owner_investor_id != investor.id:
                return Response(
                    {"detail": "Only the pool owner can fund this invoice."},
                    status=403,
                )
            if invoice.review_status != Invoice.ReviewStatus.APPROVED:
                return Response(
                    {"detail": "Invoice must be approved before funding."},
                    status=400,
                )
            try:
                _assert_fundable(invoice)
            except DRFValidationError as exc:
                return Response(exc.detail, status=400)

            amount = int(invoice.loan_amount_cents)
            if amount <= 0:
                return Response({"detail": "Invoice has no loan amount to fund."}, status=400)

            open_intent = (
                PaymentIntent.objects.select_for_update()
                .filter(
                    invoice=invoice,
                    kind=PaymentIntent.Kind.INVOICE_FUND,
                    status__in=[
                        PaymentIntent.Status.PENDING,
                        PaymentIntent.Status.PROCESSING,
                        PaymentIntent.Status.SUCCESSFUL,
                    ],
                )
                .first()
            )
            if open_intent:
                return Response(PaymentIntentSerializer(open_intent).data)

            if (invoice.funded_amount_cents or 0) > 0:
                return Response(
                    {"detail": "Invoice is already funded.", "code": "already_funded"},
                    status=400,
                )

            client_idem = resolve_idempotency_key(
                request, ser.validated_data.get("idempotency_key")
            )
            base_idem = f"owner-fund:{invoice.id}"
            prior_count = PaymentIntent.objects.filter(
                invoice=invoice, kind=PaymentIntent.Kind.INVOICE_FUND
            ).count()
            idem = client_idem or (
                base_idem if prior_count == 0 else f"{base_idem}:{prior_count + 1}"
            )
            existing_resp = existing_intent_response(
                idem,
                user_id=request.user.id,
                amount_cents=amount,
                kind=PaymentIntent.Kind.INVOICE_FUND,
            )
            if existing_resp is not None:
                existing = PaymentIntent.objects.filter(idempotency_key=idem).first()
                if existing and existing.status in (
                    PaymentIntent.Status.EXPIRED,
                    PaymentIntent.Status.REJECTED,
                ):
                    idem = f"{base_idem}:{prior_count + 1}"
                else:
                    return existing_resp

            intent, existed = create_payment_intent(
                user=request.user,
                kind=PaymentIntent.Kind.INVOICE_FUND,
                amount_cents=amount,
                currency=settings.DEFAULT_CURRENCY,
                invoice=invoice,
                status=PaymentIntent.Status.PENDING,
                processor=getattr(settings, "PAYMENT_PROCESSOR", "dummy"),
                processor_ref="",
                idempotency_key=idem,
                expires_at=intent_expiry_at(PaymentIntent.Kind.INVOICE_FUND),
                meta={
                    "purpose": "invoice_fund",
                    "invoice_id": str(invoice.id),
                    "pool_id": str(invoice.pool_id),
                },
            )
            if existed:
                return Response(PaymentIntentSerializer(intent).data)
            invoice_id = invoice.id
            pool_id = invoice.pool_id

        result = payment_util.create_deposit(
            str(request.user.id),
            amount,
            currency=settings.DEFAULT_CURRENCY,
            idempotency_key=idem,
            customer_email=getattr(request.user, "email", None),
        )
        if not result.success or result.status == "rejected":
            intent.status = PaymentIntent.Status.REJECTED
            intent.meta = {**(intent.meta or {}), "create_error": result.message}
            intent.save(update_fields=["status", "meta", "updated_at"])
            return Response(
                {"detail": result.message or "Funding checkout could not be created."},
                status=400,
            )

        meta = dict(intent.meta or {})
        meta.update(result.raw or {})
        meta["purpose"] = "invoice_fund"
        meta["invoice_id"] = str(invoice_id)
        meta["pool_id"] = str(pool_id)
        intent.processor = result.processor
        intent.processor_ref = result.processor_ref or ""
        if result.checkout_url or result.status == "pending":
            base = settings.FRONTEND_BASE_URL.rstrip("/")
            meta["checkout_url"] = (
                result.checkout_url
                or f"{base}/payments/return?payment={intent.id}&ref={intent.processor_ref}"
            )
            if "payment=" not in meta["checkout_url"]:
                sep = "&" if "?" in meta["checkout_url"] else "?"
                meta["checkout_url"] = f"{meta['checkout_url']}{sep}payment={intent.id}"
        intent.meta = meta
        intent.save(update_fields=["processor", "processor_ref", "meta", "updated_at"])

        if result.status == "successful":
            _settle_invoice_fund(intent)
            intent.refresh_from_db()

        return Response(
            PaymentIntentSerializer(intent).data,
            status=http_status.HTTP_201_CREATED,
        )


class AdminDashboardView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("dashboard.view",)

    def get(self, request):
        from balances.activity import interest_series_for, percent_change, period_bounds, return_queryset
        from payments.models import PaymentIntent
        from pools.models import PoolPosition

        now, current_start, previous_start = period_bounds()

        def intent_sum(kind, start, end):
            return (
                PaymentIntent.objects.filter(
                    kind=kind,
                    status=PaymentIntent.Status.SUCCESSFUL,
                    created_at__gte=start,
                    created_at__lt=end,
                ).aggregate(s=Sum("amount_cents"))["s"]
                or 0
            )

        deposits = intent_sum("deposit", current_start, now)
        deposits_prev = intent_sum("deposit", previous_start, current_start)
        withdrawals = intent_sum("withdrawal", current_start, now)
        withdrawals_prev = intent_sum("withdrawal", previous_start, current_start)
        from balances.models import Balance, BalanceTransaction

        pending = PaymentIntent.objects.filter(
            kind__in=[PaymentIntent.Kind.WITHDRAWAL, PaymentIntent.Kind.INVOICE_PAYOUT],
            status__in=[PaymentIntent.Status.PENDING, PaymentIntent.Status.PROCESSING],
            requires_admin_review=True,
        )
        aum = PoolPosition.objects.aggregate(s=Sum("principal_cents"))["s"] or 0
        deployed = (
            Invoice.objects.filter(funded_amount_cents__gt=0)
            .exclude(finance_step=Invoice.FinanceStep.FINANCE_REPAID)
            .aggregate(s=Sum("outstanding_cents"))["s"]
            or 0
        )
        cash = Balance.objects.aggregate(s=Sum("available_cents"))["s"] or 0
        fees = (
            BalanceTransaction.objects.filter(
                type=BalanceTransaction.Type.FEE,
                status=BalanceTransaction.Status.SUCCESSFUL,
                created_at__gte=current_start,
                created_at__lt=now,
            ).aggregate(s=Sum("amount_cents"))["s"]
            or 0
        )
        fees_prev = (
            BalanceTransaction.objects.filter(
                type=BalanceTransaction.Type.FEE,
                status=BalanceTransaction.Status.SUCCESSFUL,
                created_at__gte=previous_start,
                created_at__lt=current_start,
            ).aggregate(s=Sum("amount_cents"))["s"]
            or 0
        )
        return Response(
            {
                "pending_review_count": Invoice.objects.filter(
                    review_status=Invoice.ReviewStatus.PENDING_REVIEW
                ).count(),
                "overdue_count": Invoice.objects.filter(repayment_state="overdue").count(),
                "overdue_cents": Invoice.objects.filter(repayment_state="overdue").aggregate(
                    s=Sum("outstanding_cents")
                )["s"]
                or 0,
                "pending_review_cents": Invoice.objects.filter(
                    review_status=Invoice.ReviewStatus.PENDING_REVIEW
                ).aggregate(s=Sum("loan_amount_cents"))["s"]
                or 0,
                "outstanding_cents": deployed,
                "pending_withdrawals": pending.count(),
                "pending_withdrawal_cents": pending.aggregate(s=Sum("amount_cents"))["s"] or 0,
                "period_label": "30D",
                "deposits_cents": deposits,
                "deposits_delta": percent_change(deposits, deposits_prev),
                "withdrawals_cents": withdrawals,
                "withdrawals_delta": percent_change(withdrawals, withdrawals_prev),
                "net_flow_cents": deposits - withdrawals,
                "net_flow_delta": percent_change(deposits - withdrawals, deposits_prev - withdrawals_prev),
                "invested_aum_cents": aum,
                "available_liquidity_cents": max(0, aum - deployed) + cash,
                "platform_revenue_cents": fees,
                "platform_revenue_delta": percent_change(fees, fees_prev),
                "interest_series": interest_series_for(return_queryset()),
            }
        )


class AdminInvoiceListView(generics.ListAPIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("invoices.read",)
    serializer_class = InvoiceSerializer

    def get_queryset(self):
        qs = Invoice.objects.prefetch_related("documents", "cosigners")
        queue = self.request.query_params.get("queue")
        if queue == "pending":
            qs = qs.filter(review_status=Invoice.ReviewStatus.PENDING_REVIEW)
        elif queue == "ready_to_fund":
            qs = qs.filter(
                review_status=Invoice.ReviewStatus.APPROVED,
                funded_amount_cents=0,
            )
        elif queue == "funded":
            qs = qs.filter(funded_amount_cents__gt=0)
        elif queue == "rejected":
            qs = qs.filter(review_status=Invoice.ReviewStatus.REJECTED)
        elif queue == "overdue":
            qs = qs.filter(repayment_state="overdue")
        return qs


class AdminInvoiceDetailView(generics.RetrieveAPIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("invoices.read",)
    serializer_class = InvoiceSerializer
    queryset = Invoice.objects.prefetch_related("documents", "cosigners")


class AdminInvoiceReviewView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("invoices.review",)

    def post(self, request, pk):
        if not user_has_admin_capability(request.user, "invoices.review"):
            return Response({"detail": HasAdminCapability.message}, status=403)
        ser = ReviewSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        invoice = Invoice.objects.get(pk=pk)
        review_invoice(
            invoice,
            ser.validated_data["decision"],
            reason=ser.validated_data.get("reason") or "",
        )
        return Response(InvoiceSerializer(invoice).data)


class AdminInvoiceInsuranceView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("invoices.review",)

    def patch(self, request, pk):
        ser = InsuranceSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        invoice = Invoice.objects.get(pk=pk)
        set_insurance(invoice, ser.validated_data["status"])
        return Response(InvoiceSerializer(invoice).data)


class AdminInvoiceFundView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("invoices.fund",)

    def post(self, request, pk):
        if not user_has_admin_capability(request.user, "invoices.fund"):
            return Response({"detail": HasAdminCapability.message}, status=403)
        ser = FundSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        invoice = Invoice.objects.get(pk=pk)
        pool = None
        pool_id = ser.validated_data.get("pool_id")
        if pool_id:
            pool = Pool.objects.get(pk=pool_id)
        fund_invoice(invoice, pool)
        return Response(InvoiceSerializer(invoice).data)


class InvoiceDocumentDownloadView(APIView):
    """AUDIT-005: serve invoice documents only to authorized parties."""

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, doc_id):
        from invoices.services import (
            user_can_access_invoice_investor,
            user_can_access_invoice_merchant,
        )

        doc = (
            InvoiceDocument.objects.select_related(
                "invoice__merchant__user", "invoice__pool"
            )
            .filter(pk=doc_id)
            .first()
        )
        if doc is None:
            raise Http404()
        invoice = doc.invoice
        user = request.user
        allowed = False
        if getattr(user, "is_admin", False):
            # AUDIT-018: admin document access requires invoices.read.
            from common.permissions import user_has_admin_capability

            allowed = user_has_admin_capability(user, "invoices.read")
        elif user_can_access_invoice_merchant(user, invoice):
            allowed = True
        elif user_can_access_invoice_investor(user, invoice):
            allowed = True
        if not allowed:
            raise Http404()
        if str(doc.visibility or "").lower() == "redacted" and not getattr(
            user, "is_admin", False
        ):
            raise Http404()
        try:
            handle = doc.file.open("rb")
        except Exception as exc:  # noqa: BLE001
            raise Http404() from exc
        filename = doc.name or "document"
        return FileResponse(handle, as_attachment=True, filename=filename)
