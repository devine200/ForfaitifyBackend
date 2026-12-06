from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.views import APIView

from common.permissions import (
    HasAdminCapability,
    HasApprovedKyc,
    IsAdmin,
    IsInvestor,
    user_has_admin_capability,
)
from pools.models import Pool, PoolLoanTier, PoolWithdrawalRequest
from pools.serializers import (
    AdminPoolCreateSerializer,
    AmountSerializer,
    CustomPoolCreateSerializer,
    DecideSerializer,
    PoolSerializer,
    PoolWithdrawalSerializer,
)
from pools.services import (
    decide_pool_withdrawal,
    deposit_into_pool,
    ensure_current_epoch,
    request_pool_withdrawal,
    settle_pool_withdrawal,
)


def _create_tiers(pool, tiers_data):
    for t in tiers_data or []:
        PoolLoanTier.objects.create(pool=pool, **t)


def _replace_tiers(pool, tiers_data):
    if tiers_data is None:
        return
    pool.loan_tiers.all().delete()
    _create_tiers(pool, tiers_data)


def _target_return_from_tiers(explicit_bps, tiers_data):
    if explicit_bps is not None:
        return explicit_bps
    tiers = list(tiers_data or [])
    if not tiers:
        return None
    return round(sum(int(t.get("interest_bps") or 0) for t in tiers) / len(tiers))


def _can_access_private_pool(user, pool: Pool) -> bool:
    if getattr(user, "is_admin", False):
        return True
    if pool.allow_public:
        return True
    if hasattr(user, "investor_profile"):
        investor = user.investor_profile
        if pool.owner_investor_id == investor.id:
            return True
        if pool.positions.filter(investor=investor).exists():
            return True
    return False


class PoolListView(generics.ListAPIView):
    serializer_class = PoolSerializer

    def get_queryset(self):
        qs = Pool.objects.prefetch_related("loan_tiers", "epochs", "positions")
        pool_type = self.request.query_params.get("type")
        status_q = self.request.query_params.get("status")
        mine = self.request.query_params.get("mine")
        closed = self.request.query_params.get("closed")
        if pool_type:
            qs = qs.filter(type=pool_type)
        if status_q:
            qs = qs.filter(status=status_q)
        if closed is not None:
            qs = qs.filter(closed=closed.lower() in ("1", "true", "yes"))
        if mine and hasattr(self.request.user, "investor_profile"):
            qs = qs.filter(positions__investor=self.request.user.investor_profile)
        user = self.request.user
        if getattr(user, "is_admin", False):
            return qs.distinct()
        if hasattr(user, "investor_profile"):
            investor = user.investor_profile
            from django.db.models import Q

            qs = qs.filter(
                Q(allow_public=True)
                | Q(owner_investor=investor)
                | Q(positions__investor=investor)
            )
        else:
            qs = qs.filter(allow_public=True)
        return qs.distinct()


class PoolDetailView(generics.RetrieveAPIView):
    serializer_class = PoolSerializer
    queryset = Pool.objects.prefetch_related("loan_tiers", "epochs", "positions")

    def get_object(self):
        obj = super().get_object()
        if not _can_access_private_pool(self.request.user, obj):
            from django.http import Http404

            raise Http404
        return obj


class CustomPoolCreateView(APIView):
    permission_classes = [IsInvestor, HasApprovedKyc]

    def post(self, request):
        ser = CustomPoolCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        tiers = data.pop("tiers", [])
        auto_funding = data.get("auto_funding", True)
        allow_public = data.get("allow_public", False) if auto_funding else False
        pool = Pool.objects.create(
            type=Pool.Type.CUSTOM,
            owner_investor=request.user.investor_profile,
            created_by=request.user,
            name=data["name"],
            countries=data.get("countries", []),
            industries=data.get("industries", []),
            exposure_limit_percent=data.get("exposure_limit_percent", 15),
            auto_funding=auto_funding,
            allow_public=allow_public,
            min_deposit_cents=data.get("min_deposit_cents", 10000),
            target_return_bps=_target_return_from_tiers(data.get("target_return_bps"), tiers),
            strategy=data.get("strategy", ""),
        )
        _create_tiers(pool, tiers)
        ensure_current_epoch(pool)
        return Response(PoolSerializer(pool, context={"request": request}).data, status=201)


class CustomPoolUpdateView(APIView):
    permission_classes = [IsInvestor]

    def patch(self, request, pk):
        pool = Pool.objects.get(pk=pk, type=Pool.Type.CUSTOM)
        if pool.owner_investor_id != request.user.investor_profile.id:
            return Response({"detail": "Not your pool."}, status=403)
        ser = CustomPoolCreateSerializer(data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        tiers = data.pop("tiers", None)
        for field in (
            "name",
            "countries",
            "industries",
            "auto_funding",
            "allow_public",
            "min_deposit_cents",
            "target_return_bps",
            "strategy",
        ):
            if field in data:
                setattr(pool, field, data[field])
        if "exposure_limit_percent" in data:
            # tighten-only after deposits
            if pool.positions.exists() and data["exposure_limit_percent"] > pool.exposure_limit_percent:
                return Response({"detail": "Cannot raise exposure after deposits."}, status=400)
            pool.exposure_limit_percent = data["exposure_limit_percent"]
        if pool.auto_funding is False:
            pool.allow_public = False
        if "target_return_bps" not in data and tiers is not None:
            derived = _target_return_from_tiers(None, tiers)
            if derived is not None:
                pool.target_return_bps = derived
        pool.save()
        _replace_tiers(pool, tiers)
        return Response(PoolSerializer(pool, context={"request": request}).data)


class AdminPoolCreateView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("pools.manage",)

    def post(self, request):
        ser = AdminPoolCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        tiers = data.pop("tiers", [])
        auto_funding = data.get("auto_funding", True)
        allow_public = data.get("allow_public", True) if auto_funding else False
        pool = Pool.objects.create(
            type=Pool.Type.CENTRALIZED,
            created_by=request.user,
            name=data["name"],
            countries=data.get("countries", []),
            industries=data.get("industries", []),
            min_deposit_cents=data.get("min_deposit_cents", 10000),
            target_size_cents=data.get("target_size_cents"),
            target_return_bps=_target_return_from_tiers(data.get("target_return_bps"), tiers),
            strategy=data.get("strategy", ""),
            exposure_limit_percent=data.get("exposure_limit_percent", 15),
            auto_funding=auto_funding,
            allow_public=allow_public,
        )
        _create_tiers(pool, tiers)
        ensure_current_epoch(pool)
        return Response(PoolSerializer(pool, context={"request": request}).data, status=201)


class AdminPoolUpdateView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("pools.manage",)

    def patch(self, request, pk):
        pool = Pool.objects.get(pk=pk)
        ser = AdminPoolCreateSerializer(data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        tiers = data.pop("tiers", None)
        for field in (
            "name",
            "countries",
            "industries",
            "min_deposit_cents",
            "target_size_cents",
            "target_return_bps",
            "strategy",
            "exposure_limit_percent",
            "auto_funding",
            "allow_public",
        ):
            if field in data:
                setattr(pool, field, data[field])
        if "status" in request.data:
            # AUDIT-025: only allow legal Pool.Status transitions.
            nxt = request.data["status"]
            if nxt not in Pool.Status.values:
                return Response({"detail": "Invalid pool status."}, status=400)
            allowed = {
                Pool.Status.ACTIVE: {Pool.Status.INACTIVE},
                Pool.Status.INACTIVE: {Pool.Status.ACTIVE},
            }
            if nxt != pool.status and nxt not in allowed.get(pool.status, set()):
                return Response({"detail": "Illegal pool status transition."}, status=400)
            pool.status = nxt
        if pool.auto_funding is False:
            pool.allow_public = False
        if "target_return_bps" not in data and tiers is not None:
            derived = _target_return_from_tiers(None, tiers)
            if derived is not None:
                pool.target_return_bps = derived
        pool.save()
        _replace_tiers(pool, tiers)
        return Response(PoolSerializer(pool, context={"request": request}).data)


class AdminPoolCloseView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("pools.manage",)

    def post(self, request, pk):
        pool = Pool.objects.get(pk=pk)
        pool.closed = True
        pool.status = Pool.Status.INACTIVE
        pool.save(update_fields=["closed", "status", "updated_at"])
        return Response(PoolSerializer(pool, context={"request": request}).data)


class PoolDepositView(APIView):
    permission_classes = [IsInvestor, HasApprovedKyc]

    def post(self, request, pk):
        ser = AmountSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        pool = Pool.objects.get(pk=pk)
        if not _can_access_private_pool(request.user, pool):
            return Response(
                {"detail": "This pool is invite-only and not open for public investment."},
                status=403,
            )
        idem = (
            ser.validated_data.get("idempotency_key") or request.headers.get("Idempotency-Key") or ""
        ).strip()
        if not idem:
            return Response(
                {"detail": "Idempotency-Key header or body field is required."},
                status=400,
            )
        position = deposit_into_pool(
            pool,
            request.user.investor_profile,
            ser.validated_data["amount_cents"],
            idempotency_key=idem,
        )
        return Response(
            {"pool_id": str(pool.id), "principal_cents": position.principal_cents},
            status=status.HTTP_201_CREATED,
        )


class PoolWithdrawalCreateView(APIView):
    permission_classes = [IsInvestor, HasApprovedKyc]

    def post(self, request, pk):
        ser = AmountSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        pool = Pool.objects.get(pk=pk)
        if not pool.auto_funding:
            return Response(
                {
                    "detail": "Manual pools do not hold capital to withdraw.",
                    "code": "manual_pool_no_withdrawal",
                },
                status=400,
            )
        idem = (request.headers.get("Idempotency-Key") or "").strip() or None
        req = request_pool_withdrawal(
            pool,
            request.user.investor_profile,
            ser.validated_data["amount_cents"],
            idempotency_key=idem,
        )
        return Response(PoolWithdrawalSerializer(req).data, status=201)


class PoolWithdrawalListView(generics.ListAPIView):
    """Admin-only queue of pool withdrawal requests for a pool."""

    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("pools.withdrawals",)
    serializer_class = PoolWithdrawalSerializer

    def get_queryset(self):
        return PoolWithdrawalRequest.objects.filter(pool_id=self.kwargs["pk"])


class AdminPoolWithdrawalDecideView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("pools.withdrawals",)

    def post(self, request, pk):
        if not user_has_admin_capability(request.user, "pools.withdrawals"):
            return Response({"detail": HasAdminCapability.message}, status=403)
        ser = DecideSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        req = PoolWithdrawalRequest.objects.get(pk=pk)
        decide_pool_withdrawal(req, ser.validated_data["decision"])
        return Response(PoolWithdrawalSerializer(req).data)


class PoolWithdrawalSettleView(APIView):
    permission_classes = [IsAdmin, HasAdminCapability]
    required_capabilities = ("pools.withdrawals",)

    def post(self, request, pool_id, pk):
        if not user_has_admin_capability(request.user, "pools.withdrawals"):
            return Response({"detail": HasAdminCapability.message}, status=403)
        req = PoolWithdrawalRequest.objects.get(pk=pk, pool_id=pool_id)
        settle_pool_withdrawal(req)
        return Response(PoolWithdrawalSerializer(req).data)
