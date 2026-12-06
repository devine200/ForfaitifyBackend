"""Celery tasks for epoch advancement (AUDIT-015/029)."""

from __future__ import annotations

from celery import shared_task
from django.db import transaction
from django.utils import timezone

from common.beat import run_with_beat_lock
from epochs.events import emit_epoch_advanced
from epochs.models import Epoch
from pools.services import ensure_current_epoch

_NEXT = {
    Epoch.State.FUNDING_OPEN: Epoch.State.CAPITAL_DEPLOYED,
    Epoch.State.CAPITAL_DEPLOYED: Epoch.State.MATURED,
    Epoch.State.MATURED: Epoch.State.RETURNS_DISTRIBUTED,
    Epoch.State.RETURNS_DISTRIBUTED: Epoch.State.CLOSED,
}


@shared_task(ignore_result=False, soft_time_limit=900, time_limit=960)
def roll_epochs_task():
    """Advance past-due epochs; catch up multiple steps under row lock."""

    def _run():
        now = timezone.now()
        ids = list(
            Epoch.objects.exclude(state=Epoch.State.CLOSED)
            .filter(ends_at__lte=now)
            .values_list("id", flat=True)
        )
        advanced = 0
        for epoch_id in ids:
            with transaction.atomic():
                epoch = Epoch.objects.select_for_update().get(pk=epoch_id)
                while epoch.state != Epoch.State.CLOSED and epoch.ends_at <= timezone.now():
                    nxt = _NEXT.get(epoch.state)
                    if not nxt:
                        break
                    epoch.state = nxt
                    epoch.save(update_fields=["state", "updated_at"])
                    emit_epoch_advanced(epoch)
                    advanced += 1
                    if epoch.state == Epoch.State.CLOSED:
                        ensure_current_epoch(epoch.pool)
                        break
        return {"advanced": advanced}

    return run_with_beat_lock("roll_epochs_task", _run, timeout=1000)
