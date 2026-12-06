"""KYC background jobs (AUDIT-027 / AUDIT-029)."""

from __future__ import annotations

import logging
from datetime import timedelta

import httpx
from celery import shared_task
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from common.beat import run_with_beat_lock
from kyc.models import KycRecord, ReviewStatus
from notifications.emit import emit
from notifications.keys import key
from utils.didit import OPEN_PROVIDER_STATUSES

logger = logging.getLogger(__name__)


@shared_task(ignore_result=False, soft_time_limit=900, time_limit=960)
def expire_open_kyc_sessions():
    """Mark stale pending/processing provider sessions as rejected (AUDIT-027)."""

    def _run():
        now = timezone.now()
        qs = KycRecord.objects.filter(
            provider_status__in=list(OPEN_PROVIDER_STATUSES),
        ).filter(Q(provider_expires_at__isnull=True) | Q(provider_expires_at__lte=now))
        updated = 0
        for kyc in qs.iterator():
            with transaction.atomic():
                locked = KycRecord.objects.select_for_update().filter(pk=kyc.pk).first()
                if locked is None or locked.provider_status not in OPEN_PROVIDER_STATUSES:
                    continue
                locked.provider_status = ReviewStatus.REJECTED
                locked.admin_notes = (locked.admin_notes or "") + "\n[auto] Provider session expired."
                locked.save(update_fields=["provider_status", "admin_notes", "updated_at"])
                updated += 1
        return {"expired": updated}

    return run_with_beat_lock("expire_open_kyc_sessions", _run, timeout=1000)


@shared_task(
    bind=True,
    ignore_result=False,
    soft_time_limit=900,
    time_limit=960,
    autoretry_for=(httpx.TransportError, httpx.TimeoutException, ConnectionError, TimeoutError, OSError),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=5,
)
def pull_kyc_session_status(self=None):
    """AUDIT-027: poll open Didit sessions when webhooks are delayed."""

    def _run():
        from utils import didit

        open_qs = (
            KycRecord.objects.filter(provider_status__in=list(OPEN_PROVIDER_STATUSES))
            .exclude(provider_session_id="")
            .exclude(provider_session_id__isnull=True)
            .order_by("updated_at")[:50]
        )
        synced = 0
        transport_error: Exception | None = None
        for kyc in open_qs:
            session_id = (kyc.provider_session_id or "").strip()
            if not session_id or session_id.startswith("stub-"):
                continue
            try:
                fields = didit.sync_provider_fields(session_id)
            except (httpx.TransportError, httpx.TimeoutException, ConnectionError, TimeoutError, OSError) as exc:
                transport_error = exc
                logger.warning("Didit poll transport failure session=%s err=%s", session_id, exc)
                continue
            except Exception as exc:  # noqa: BLE001
                logger.warning("Didit poll failed session=%s err=%s", session_id, exc)
                continue
            if fields is None:
                continue
            status, liveness, score = fields
            with transaction.atomic():
                locked = KycRecord.objects.select_for_update().filter(pk=kyc.pk).first()
                if locked is None or locked.provider_status not in OPEN_PROVIDER_STATUSES:
                    continue
                locked.provider_status = status
                update_fields = ["provider_status", "updated_at"]
                if liveness:
                    locked.liveness_status = liveness
                    update_fields.append("liveness_status")
                if score is not None:
                    locked.liveness_score = score
                    update_fields.append("liveness_score")
                locked.save(update_fields=update_fields)
                synced += 1
        if transport_error is not None:
            raise transport_error
        return {"synced": synced}

    outcome = run_with_beat_lock("pull_kyc_session_status", _run, timeout=1000)
    return outcome


@shared_task(ignore_result=False, soft_time_limit=300, time_limit=360)
def admin_kyc_pending_sla_digest():
    """AUDIT-027: daily digest of KYC/KYB awaiting admin decision past SLA."""

    def _run():
        cutoff = timezone.now() - timedelta(hours=24)
        pending = KycRecord.objects.filter(
            provider_status=ReviewStatus.APPROVED,
            admin_status=ReviewStatus.PENDING,
            updated_at__lte=cutoff,
        ).count()
        if pending <= 0:
            return {"pending": 0, "notified": False}
        emit(
            event_type="kyc.admin.pending_sla",
            user=None,
            notify_admins=True,
            role_scope="admin",
            notification={
                "category": "kyc",
                "kind": "warn",
                "title": "KYC/KYB admin SLA backlog",
                "body": f"{pending} verification(s) await admin decision for >24h.",
                "urgent": True,
                "href": "/admin/merchants",
            },
            invalidate=[key("notifications")],
            email=False,
            idempotency_key=f"kyc.admin.pending_sla:{timezone.now().date().isoformat()}",
        )
        return {"pending": pending, "notified": True}

    return run_with_beat_lock("admin_kyc_pending_sla_digest", _run, timeout=400)
