"""Distributed locks + last-run markers for Celery Beat money jobs (AUDIT-015/029/045)."""

from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager
from typing import Iterator

from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

_LAST_RUN_PREFIX = "beat:last_run:"
_LOCK_PREFIX = "lock:"


def mark_beat_last_run(task_name: str) -> None:
    cache.set(f"{_LAST_RUN_PREFIX}{task_name}", timezone.now().isoformat(), timeout=60 * 60 * 48)


def get_beat_last_run(task_name: str) -> str | None:
    val = cache.get(f"{_LAST_RUN_PREFIX}{task_name}")
    return str(val) if val else None


@contextmanager
def beat_lock(name: str, *, timeout: int = 3500, blocking_timeout: int = 0) -> Iterator[bool]:
    """
    Non-blocking distributed lock via cache.add (SET NX).
    Yields True if acquired; False if another worker holds the lock.
    """
    key = f"{_LOCK_PREFIX}{name}"
    token = str(uuid.uuid4())
    acquired = bool(cache.add(key, token, timeout=timeout))
    if not acquired and blocking_timeout > 0:
        # Simple single-shot wait — money jobs should not block long.
        import time

        deadline = time.monotonic() + blocking_timeout
        while time.monotonic() < deadline and not acquired:
            time.sleep(0.2)
            acquired = bool(cache.add(key, token, timeout=timeout))
    try:
        yield acquired
    finally:
        if acquired:
            current = cache.get(key)
            if current == token:
                cache.delete(key)


def run_with_beat_lock(name: str, fn, *, timeout: int = 3500):
    """Run fn under lock; return skipped marker when lock not acquired."""
    with beat_lock(name, timeout=timeout, blocking_timeout=0) as acquired:
        if not acquired:
            logger.info("Beat lock busy — skipping %s", name)
            return {"skipped": "lock_held"}
        try:
            return fn()
        finally:
            # AUDIT-045: always stamp last-run when the job executed (even on retry raise).
            mark_beat_last_run(name)
