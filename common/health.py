"""Liveness + background job health (AUDIT-015 / AUDIT-045)."""

from __future__ import annotations

from datetime import timedelta
from datetime import timezone as dt_timezone

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from common.beat import get_beat_last_run
from common.runtime import is_prod

# Task name → max expected silence before unhealthy.
_BEAT_SLAS: dict[str, timedelta] = {
    "sweep_auto_repayments": timedelta(hours=3),
    "accrue_lateness_fees_task": timedelta(hours=36),
    "send_repayment_reminders_task": timedelta(hours=36),
    "expire_payment_intents": timedelta(minutes=20),
    "reconcile_processing_payouts": timedelta(minutes=20),
    "expire_open_kyc_sessions": timedelta(hours=3),
    "roll_epochs_task": timedelta(hours=3),
    "pull_kyc_session_status": timedelta(hours=3),
    "admin_kyc_pending_sla_digest": timedelta(hours=36),
}

# AUDIT-015: these must tick in prod or the deploy is API-only (money jobs dead).
_CRITICAL_BEAT_TASKS = (
    "expire_payment_intents",
    "reconcile_processing_payouts",
    "sweep_auto_repayments",
)


class LivenessView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response({"ok": True})


class BackgroundHealthView(APIView):
    """
    Redis + Beat last-run markers (AUDIT-015 enforcement point).

    Railway/Compose must probe this path — not bare /health/ — so an API-only
    deploy fails health when critical Beat jobs never tick.
    """

    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        redis_ok = True
        redis_detail = "ok"
        redis_url = (getattr(settings, "REDIS_URL", "") or "").strip()
        if not redis_url:
            redis_ok = False
            redis_detail = "REDIS_URL unset"
        else:
            try:
                cache.set("health:background:ping", "1", timeout=30)
                if cache.get("health:background:ping") != "1":
                    redis_ok = False
                    redis_detail = "cache round-trip failed"
            except Exception as exc:  # noqa: BLE001
                redis_ok = False
                redis_detail = str(exc)[:200]

        now = timezone.now()
        tasks: dict[str, dict] = {}
        stale = False
        missing_critical = False
        for name, sla in _BEAT_SLAS.items():
            raw = get_beat_last_run(name)
            last = parse_datetime(raw) if raw else None
            if last is None:
                status = "missing"
                # Prod: missing critical beat markers ⇒ unhealthy (API-only deploy trap).
                if is_prod() and name in _CRITICAL_BEAT_TASKS:
                    missing_critical = True
                    status = "missing_critical"
            else:
                if timezone.is_naive(last):
                    last = timezone.make_aware(last, dt_timezone.utc)
                age_ok = (now - last) <= sla
                status = "ok" if age_ok else "stale"
                if not age_ok:
                    stale = True
            tasks[name] = {
                "last_run": raw,
                "status": status,
                "sla_seconds": int(sla.total_seconds()),
            }

        healthy = redis_ok and not stale and not missing_critical
        return Response(
            {
                "ok": healthy,
                "redis": {"ok": redis_ok, "detail": redis_detail},
                "tasks": tasks,
            },
            status=200 if healthy else 503,
        )
