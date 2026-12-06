from datetime import timedelta

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from balances.models import Balance, BalanceTransaction
from balances.services import credit_available, debit_available, get_or_create_balance
from epochs.models import Epoch
from notifications.emit import emit
from pools.links import investor_pool_href
from notifications.formatting import format_usd
from notifications.keys import key
from invoices.models import Invoice
from pools.models import Pool, PoolPosition, PoolWithdrawalRequest


def _pool_deployed_cents(pool: Pool) -> int:
    return (
        Invoice.objects.filter(pool=pool, funded_amount_cents__gt=0)
        .exclude(finance_step=Invoice.FinanceStep.FINANCE_REPAID)
        .aggregate(s=Sum("funded_amount_cents"))["s"]
        or 0
    )


def _pool_reserved_withdrawal_cents(pool: Pool, *, exclude_request_id=None) -> int:
    qs = PoolWithdrawalRequest.objects.filter(
        pool=pool,
        status__in=[
            PoolWithdrawalRequest.Status.PENDING,
            PoolWithdrawalRequest.Status.ACCEPTED,
        ],
    )
    if exclude_request_id is not None:
        qs = qs.exclude(pk=exclude_request_id)
    return int(qs.aggregate(s=Sum("amount_cents"))["s"] or 0)


def _pool_free_liquidity_cents(pool: Pool, *, exclude_request_id=None) -> int:
    """Free = principal − deployed − reserved open withdrawals (AUDIT-001 residual)."""
    principal = (
        PoolPosition.objects.filter(pool=pool).aggregate(s=Sum("principal_cents"))["s"] or 0
    )
    free = int(principal) - int(_pool_deployed_cents(pool)) - _pool_reserved_withdrawal_cents(
        pool, exclude_request_id=exclude_request_id
    )
    return max(0, free)


def _lock_pool_liquidity(pool: Pool) -> Pool:
    """Serialize all capital claims on a pool."""
    pool = Pool.objects.select_for_update().get(pk=pool.pk)
    list(
        PoolWithdrawalRequest.objects.select_for_update()
        .filter(
            pool=pool,
            status__in=[
                PoolWithdrawalRequest.Status.PENDING,
                PoolWithdrawalRequest.Status.ACCEPTED,
            ],
        )
        .order_by("id")
    )
    list(PoolPosition.objects.select_for_update().filter(pool=pool).order_by("id"))
    return pool


@transaction.atomic
def deposit_into_pool(pool: Pool, investor, amount_cents: int, *, idempotency_key: str | None = None):
    if pool.closed or pool.status != Pool.Status.ACTIVE:
        raise ValidationError("Pool is not accepting deposits.")
    if not pool.auto_funding:
        raise ValidationError(
            {
                "detail": "Manual pools do not hold capital. Fund matching invoices directly.",
                "code": "manual_pool_no_deposit",
            }
        )
    if not pool.allow_public:
        is_owner = pool.owner_investor_id == investor.id
        has_position = PoolPosition.objects.filter(pool=pool, investor=investor).exists()
        if not is_owner and not has_position:
            raise ValidationError("This pool is invite-only and not open for public investment.")
    if amount_cents < pool.min_deposit_cents:
        raise ValidationError(f"Minimum deposit is {pool.min_deposit_cents} cents.")
    if not idempotency_key:
        raise ValidationError(
            {"detail": "Idempotency-Key header or body field is required.", "code": "idempotency_required"}
        )

    # AUDIT-009: serialize on wallet, then skip principal bump when debit key already exists.
    Balance.objects.select_for_update().get(pk=get_or_create_balance(investor.user).pk)
    existing = BalanceTransaction.objects.filter(idempotency_key=idempotency_key).first()
    if existing:
        # AUDIT-022: replay must match pool and amount.
        if existing.pool_id != pool.id or int(existing.amount_cents) != int(amount_cents):
            raise ValidationError(
                {"detail": "Idempotency key reused with a different payload.", "code": "idempotency_mismatch"}
            )
        return PoolPosition.objects.select_for_update().get(pool=pool, investor=investor)

    debit_available(
        investor.user,
        amount_cents,
        tx_type=BalanceTransaction.Type.POOL_ALLOCATE,
        destination_label=f"Pool deposit · {pool.name}",
        pool=pool,
        idempotency_key=idempotency_key,
    )
    position, _ = PoolPosition.objects.select_for_update().get_or_create(
        pool=pool,
        investor=investor,
        defaults={"principal_cents": 0},
    )
    position.principal_cents += amount_cents
    position.save(update_fields=["principal_cents", "updated_at"])
    emit(
        event_type="pool.deposit",
        user=investor.user,
        role_scope="investor",
        notification={
            "category": "poolMatching",
            "kind": "send",
            "title": f"Deposited {format_usd(amount_cents)} into {pool.name}",
            "body": "Your pool position was updated.",
            "href": investor_pool_href(pool),
        },
        invalidate=[
            key("balance"),
            key("balanceTx"),
            key("pools"),
            key("pool", str(pool.id)),
            key("investorDashboard"),
            key("notifications"),
        ],
        email="investment",
        idempotency_key=f"email:pool.deposit:{idempotency_key or position.id}:{amount_cents}",
        email_context={"amount_cents": amount_cents, "pool_name": pool.name},
    )
    return position


@transaction.atomic
def request_pool_withdrawal(
    pool: Pool,
    investor,
    amount_cents: int,
    *,
    idempotency_key: str | None = None,
) -> PoolWithdrawalRequest:
    if amount_cents <= 0:
        raise ValidationError("amount_cents must be positive.")
    if idempotency_key:
        existing = PoolWithdrawalRequest.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            return existing

    pool = _lock_pool_liquidity(pool)
    position = (
        PoolPosition.objects.select_for_update()
        .filter(pool=pool, investor=investor)
        .first()
    )
    if not position or position.principal_cents < amount_cents:
        raise ValidationError("Insufficient pool position.")

    open_statuses = [
        PoolWithdrawalRequest.Status.PENDING,
        PoolWithdrawalRequest.Status.ACCEPTED,
    ]
    pending = (
        PoolWithdrawalRequest.objects.filter(
            pool=pool, investor=investor, status__in=open_statuses
        ).aggregate(s=Sum("amount_cents"))["s"]
        or 0
    )
    if position.principal_cents - int(pending) < amount_cents:
        raise ValidationError(
            {
                "detail": "Withdrawal would over-commit pool position.",
                "code": "position_overcommitted",
            }
        )

    free = _pool_free_liquidity_cents(pool)
    if amount_cents > free:
        raise ValidationError(
            {
                "detail": "Insufficient free pool liquidity.",
                "code": "liquidity_locked",
                "available_cents": free,
            }
        )

    total_principal = (
        PoolPosition.objects.filter(pool=pool).aggregate(s=Sum("principal_cents"))["s"] or 0
    )
    share_bps = (
        (position.principal_cents * 10_000) // int(total_principal) if total_principal else 0
    )
    req = PoolWithdrawalRequest.objects.create(
        pool=pool,
        investor=investor,
        amount_cents=amount_cents,
        pool_share_bps_snapshot=share_bps,
        idempotency_key=idempotency_key or None,
    )
    emit(
        event_type="pool.withdrawal.requested",
        user=investor.user,
        notify_admins=True,
        role_scope="investor",
        notification={
            "category": "poolMatching",
            "kind": "warn",
            "title": f"Pool withdrawal requested · {pool.name}",
            "body": f"{format_usd(amount_cents)} is awaiting a decision.",
            "href": investor_pool_href(pool),
        },
        admin_notification={
            "category": "operations",
            "kind": "warn",
            "title": f"Pool withdrawal needs a decision · {pool.name}",
            "body": f"{format_usd(amount_cents)} was requested.",
            "href": f"/admin/pools/{pool.id}",
        },
        invalidate=[
            key("pools"),
            key("pool", str(pool.id)),
            key("investorDashboard"),
            key("adminDashboard"),
            key("notifications"),
        ],
        email="investment",
        idempotency_key=f"email:pool.withdrawal.requested:{req.id}",
        email_context={"amount_cents": amount_cents, "pool_name": pool.name},
    )
    return req


@transaction.atomic
def decide_pool_withdrawal(req: PoolWithdrawalRequest, decision: str) -> PoolWithdrawalRequest:
    locked = (
        PoolWithdrawalRequest.objects.select_for_update()
        .select_related("pool", "investor__user")
        .get(pk=req.pk)
    )
    pool = _lock_pool_liquidity(locked.pool)
    locked = (
        PoolWithdrawalRequest.objects.select_for_update()
        .select_related("pool", "investor__user")
        .get(pk=req.pk)
    )
    if locked.status != PoolWithdrawalRequest.Status.PENDING:
        raise ValidationError("Request is not pending.")
    if decision == "accept":
        # Exclude this PENDING row so accepting it does not double-count reservation.
        free = _pool_free_liquidity_cents(pool, exclude_request_id=locked.pk)
        if locked.amount_cents > free:
            raise ValidationError(
                {
                    "detail": "Insufficient free pool liquidity.",
                    "code": "liquidity_locked",
                    "available_cents": free,
                }
            )
        locked.status = PoolWithdrawalRequest.Status.ACCEPTED
    elif decision == "reject":
        locked.status = PoolWithdrawalRequest.Status.REJECTED
    else:
        raise ValidationError("decision must be accept or reject.")
    locked.save(update_fields=["status", "updated_at"])
    emit(
        event_type="pool.withdrawal.decided",
        user=locked.investor.user,
        notify_admins=True,
        role_scope="investor",
        notification={
            "category": "poolMatching",
            "kind": "send" if decision == "accept" else "alert",
            "title": f"Pool withdrawal {decision}ed · {locked.pool.name}",
            "body": f"Your request for {format_usd(locked.amount_cents)} was {decision}ed.",
            "href": investor_pool_href(locked.pool),
        },
        invalidate=[
            key("pools"),
            key("pool", str(locked.pool_id)),
            key("investorDashboard"),
            key("adminDashboard"),
            key("notifications"),
        ],
        email="investment",
        idempotency_key=f"email:pool.withdrawal.decided:{locked.id}:{decision}",
        email_context={
            "amount_cents": locked.amount_cents,
            "pool_name": locked.pool.name,
            "decision": decision,
        },
    )
    return locked


@transaction.atomic
def settle_pool_withdrawal(req: PoolWithdrawalRequest) -> PoolWithdrawalRequest:
    locked = (
        PoolWithdrawalRequest.objects.select_for_update()
        .select_related("pool", "investor__user")
        .get(pk=req.pk)
    )
    pool = _lock_pool_liquidity(locked.pool)
    locked = (
        PoolWithdrawalRequest.objects.select_for_update()
        .select_related("pool", "investor__user")
        .get(pk=req.pk)
    )
    if locked.status != PoolWithdrawalRequest.Status.ACCEPTED:
        raise ValidationError("Request must be accepted before settle.")
    # Exclude self: this ACCEPTED claim is what we are paying out.
    free = _pool_free_liquidity_cents(pool, exclude_request_id=locked.pk)
    if locked.amount_cents > free:
        raise ValidationError(
            {
                "detail": "Insufficient free pool liquidity at settle time.",
                "code": "liquidity_locked",
                "available_cents": free,
            }
        )
    position = PoolPosition.objects.select_for_update().get(
        pool=pool, investor=locked.investor
    )
    if position.principal_cents < locked.amount_cents:
        raise ValidationError("Position too low to settle.")
    position.principal_cents -= locked.amount_cents
    position.save(update_fields=["principal_cents", "updated_at"])
    credit_available(
        locked.investor.user,
        locked.amount_cents,
        tx_type=BalanceTransaction.Type.POOL_WITHDRAW,
        destination_label=f"Pool withdrawal · {locked.pool.name}",
        pool=locked.pool,
        idempotency_key=f"pool-wdr-settle-{locked.id}",
    )
    locked.status = PoolWithdrawalRequest.Status.SETTLED
    locked.save(update_fields=["status", "updated_at"])
    emit(
        event_type="pool.withdrawal.settled",
        user=locked.investor.user,
        role_scope="investor",
        notification={
            "category": "deposits",
            "kind": "send",
            "title": f"Pool withdrawal settled · {locked.pool.name}",
            "body": f"{format_usd(locked.amount_cents)} returned to your available balance.",
            "href": "/investor/balance",
        },
        invalidate=[
            key("balance"),
            key("balanceTx"),
            key("pools"),
            key("pool", str(locked.pool_id)),
            key("investorDashboard"),
            key("notifications"),
        ],
        email="money",
        idempotency_key=f"email:pool.withdrawal.settled:{locked.id}",
        email_context={"amount_cents": locked.amount_cents, "pool_name": locked.pool.name},
    )
    return locked


@transaction.atomic
def ensure_current_epoch(pool: Pool, duration_days: int = 14) -> Epoch:
    # AUDIT-015: serialize open-epoch creation so concurrent beat ticks cannot double-open.
    pool = Pool.objects.select_for_update().get(pk=pool.pk)
    current = pool.epochs.exclude(state=Epoch.State.CLOSED).order_by("-index").first()
    if current:
        return current
    last = pool.epochs.order_by("-index").first()
    index = (last.index + 1) if last else 1
    start = timezone.now()
    end = start + timedelta(days=duration_days)
    return Epoch.objects.create(
        pool=pool,
        index=index,
        starts_at=start,
        ends_at=end,
        withdrawal_window_start=end - timedelta(days=3),
        withdrawal_window_end=end,
        state=Epoch.State.FUNDING_OPEN,
    )
