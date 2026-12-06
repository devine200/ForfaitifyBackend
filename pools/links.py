"""Frontend page links used by notifications. Keep in sync with the routes in the web app."""

from pools.models import Pool

ADMIN_LEDGER_HREF = "/admin/balance"


def investor_pool_href(pool: Pool | None, pool_id=None) -> str:
    """Investor pool page. Custom and centralized pools use different routes."""
    if pool is None and pool_id is not None:
        pool = Pool.objects.filter(pk=pool_id).only("id", "type").first()
    if pool is None:
        return "/investor/marketplace/centralized"
    kind = "custom" if pool.type == Pool.Type.CUSTOM else "centralized"
    return f"/investor/marketplace/{kind}/{pool.id}"
