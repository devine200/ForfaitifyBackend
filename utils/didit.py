"""Didit KYC/KYB client. Documents stay on Didit; we only keep session id and status."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from django.conf import settings

SESSION_URL = "https://verification.didit.me/v3/session/"


@dataclass
class DiditSession:
    session_id: str
    url: str
    status: str  # pending | processing | approved | rejected


@dataclass
class WebhookEvent:
    session_id: str
    vendor_data: str
    review_status: str
    raw: dict[str, Any]
    liveness_status: str = ""
    liveness_score: float | None = None
    kind: str = ""  # "kyc" | "kyb" | ""


# Didit status strings are case-sensitive.
_STATUS = {
    "Approved": "approved",
    "Declined": "rejected",
    "In Review": "processing",
    "In Progress": "processing",
    "Awaiting User": "processing",
    "Resubmitted": "processing",
    "Not Started": "pending",
    # Cancelled / abandoned sessions should unlock retry (not stay "processing").
    "Abandoned": "pending",
    "Cancelled": "pending",
    "Canceled": "pending",
    "Pending": "pending",
    "Expired": "rejected",
    "Kyc Expired": "rejected",
}

# Local statuses that are still waiting on Didit (eligible for live sync).
OPEN_PROVIDER_STATUSES = frozenset({"pending", "processing"})


def map_status(raw: str | None) -> str:
    text = (raw or "").strip()
    if text in _STATUS:
        return _STATUS[text]
    value = text.upper().replace(" ", "_").replace("-", "_")
    if value == "APPROVED":
        return "approved"
    if value in {"DECLINED", "REJECTED", "EXPIRED", "KYC_EXPIRED"}:
        return "rejected"
    if value in {"NOT_STARTED", "ABANDONED", "CANCELLED", "CANCELED", "PENDING", ""}:
        return "pending"
    return "processing"


def retrieve_session(session_id: str) -> dict[str, Any] | None:
    """Fetch the current Didit session decision. Returns None when unavailable."""
    sid = (session_id or "").strip()
    if not sid or sid.startswith("stub-") or not _configured():
        return None
    url = f"{SESSION_URL.rstrip('/')}/{sid}/decision/"
    with httpx.Client(timeout=20) as client:
        resp = client.get(
            url,
            headers={
                "x-api-key": settings.DIDIT_API_KEY,
                "Content-Type": "application/json",
            },
        )
    if resp.status_code >= 400:
        return None
    data = resp.json() if resp.content else {}
    return data if isinstance(data, dict) else None


def sync_provider_fields(session_id: str) -> tuple[str, str, float | None] | None:
    """
    Return (provider_status, liveness_status, liveness_score) from Didit.
    None when the session cannot be retrieved.
    """
    data = retrieve_session(session_id)
    if not data:
        return None
    status = map_status(data.get("status"))
    liveness_status, liveness_score = extract_liveness({"decision": data, "data": data})
    return status, liveness_status, liveness_score


def _configured() -> bool:
    return bool(settings.DIDIT_API_KEY)


def create_session(*, user_id: str, workflow_id: str, callback_url: str) -> DiditSession:
    if settings.DIDIT_MODE == "live" and not _configured():
        raise RuntimeError("Didit live mode is on, but DIDIT_API_KEY is empty.")
    if not _configured():
        session_id = f"stub-{user_id[:16]}-{uuid.uuid4().hex[:8]}"
        return DiditSession(
            session_id=session_id,
            url=f"{callback_url}?verificationSessionId={session_id}&status=In%20Review",
            status="processing",
        )
    if not workflow_id:
        label = "live" if settings.DIDIT_MODE == "live" else "test"
        raise RuntimeError(f"Didit {label} workflow id is not configured.")

    payload = {
        "workflow_id": workflow_id,
        "vendor_data": user_id,
        "callback": callback_url,
        "callback_method": "both",
    }
    if settings.DIDIT_MODE == "test" and settings.DIDIT_SANDBOX_SCENARIO:
        payload["sandbox_scenario"] = settings.DIDIT_SANDBOX_SCENARIO
    with httpx.Client(timeout=20) as client:
        resp = client.post(
            SESSION_URL,
            headers={
                "x-api-key": settings.DIDIT_API_KEY,
                "Content-Type": "application/json",
            },
            json=payload,
        )
    data = resp.json() if resp.content else {}
    if resp.status_code >= 400:
        detail = data.get("detail") or data.get("message") or resp.text or "Didit session failed."
        detail_text = str(detail).strip() or "Didit session failed."
        # Didit uses similar wording to DRF auth errors — keep the source obvious.
        if "credential" in detail_text.lower() or resp.status_code in {401, 403}:
            raise RuntimeError(
                f"Didit rejected the API key ({detail_text}). "
                "Check DIDIT_TEST_API_KEY / DIDIT_API_KEY for the current DIDIT_MODE."
            )
        raise RuntimeError(detail_text)
    session_id = str(data.get("session_id") or "")
    url = str(data.get("url") or "")
    if not session_id or not url:
        raise RuntimeError("Didit did not return a verification url.")
    return DiditSession(session_id=session_id, url=url, status=map_status(data.get("status")))


def _decision_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    decision = payload.get("decision")
    if isinstance(decision, dict):
        return decision
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    nested = data.get("decision")
    return nested if isinstance(nested, dict) else {}


def extract_liveness(payload: dict[str, Any]) -> tuple[str, float | None]:
    """Primary liveness_checks[] item from a Didit decision payload."""
    decision = _decision_from_payload(payload)
    checks = decision.get("liveness_checks")
    if not isinstance(checks, list) or not checks:
        return "", None
    primary = checks[0] if isinstance(checks[0], dict) else {}
    status = map_status(primary.get("status"))
    score_raw = primary.get("score")
    score: float | None
    try:
        score = float(score_raw) if score_raw is not None else None
    except (TypeError, ValueError):
        score = None
    return status, score


def slim_webhook(payload: dict[str, Any]) -> dict[str, Any]:
    """Status metadata only. Decision documents and media stay on Didit."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    liveness_status, liveness_score = extract_liveness(payload)
    return {
        "event_id": payload.get("event_id"),
        "webhook_type": payload.get("webhook_type") or payload.get("event"),
        "timestamp": payload.get("timestamp"),
        "session_id": payload.get("session_id") or data.get("session_id"),
        "vendor_data": payload.get("vendor_data") or data.get("vendor_data"),
        "status": payload.get("status") or data.get("status"),
        "session_kind": payload.get("session_kind") or data.get("session_kind"),
        "liveness_status": liveness_status or None,
        "liveness_score": liveness_score,
    }


def _session_kind(payload: dict[str, Any]) -> str:
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    raw = str(payload.get("session_kind") or data.get("session_kind") or "").strip().lower()
    if raw in ("kyc", "kyb"):
        return raw
    # Didit sometimes nests kind under workflow metadata.
    workflow = payload.get("workflow") if isinstance(payload.get("workflow"), dict) else {}
    alt = str(workflow.get("session_kind") or workflow.get("kind") or "").strip().lower()
    return alt if alt in ("kyc", "kyb") else ""


def parse_webhook(body: bytes) -> WebhookEvent:
    payload = json.loads(body.decode() or "{}")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    session_id = str(payload.get("session_id") or data.get("session_id") or "")
    vendor_data = str(payload.get("vendor_data") or data.get("vendor_data") or "")
    status = map_status(payload.get("status") or data.get("status"))
    liveness_status, liveness_score = extract_liveness(payload)
    return WebhookEvent(
        session_id=session_id,
        vendor_data=vendor_data,
        review_status=status,
        raw=slim_webhook(payload),
        liveness_status=liveness_status,
        liveness_score=liveness_score,
        kind=_session_kind(payload),
    )


def _header(headers: dict[str, str], name: str) -> str:
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted and value:
            return value
    return ""


def _shorten_floats(value: Any) -> Any:
    if isinstance(value, list):
        return [_shorten_floats(item) for item in value]
    if isinstance(value, dict):
        return {key: _shorten_floats(item) for key, item in value.items()}
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def canonical_json(payload: Any) -> str:
    """shortenFloats → recursive key sort → compact JSON with unescaped Unicode."""
    return json.dumps(
        _shorten_floats(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def verify_webhook_signature(headers: dict[str, str], body: bytes) -> bool:
    """Verify X-Signature-V2. Freshness uses the signed body timestamp, not X-Timestamp."""
    secret = settings.DIDIT_WEBHOOK_SECRET
    if not secret:
        return False
    sig = _header(headers, "X-Signature-V2")
    if not sig:
        return False
    try:
        payload = json.loads(body.decode() or "{}")
    except json.JSONDecodeError:
        return False
    expected = hmac.new(secret.encode(), canonical_json(payload).encode(), hashlib.sha256).hexdigest()
    if len(sig) != len(expected) or not hmac.compare_digest(expected, sig):
        return False
    try:
        ts = float(payload.get("timestamp"))
    except (TypeError, ValueError):
        return False
    return abs(time.time() - ts) <= 300
