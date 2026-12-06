"""DocuSign (or compatible e-sign) client. Stubbed when COSIGN_MODE=stub in test."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from django.conf import settings

from common.runtime import allow_cosign_stub

logger = logging.getLogger(__name__)


@dataclass
class EnvelopeResult:
    envelope_id: str
    signing_url: str
    status: str
    raw: dict[str, Any] | None = None


@dataclass
class WebhookEvent:
    envelope_id: str
    status: str  # pending | signed | rejected
    raw: dict[str, Any]
    event_id: str = ""


def _configured() -> bool:
    return bool(
        settings.DOCUSIGN_INTEGRATION_KEY
        and settings.DOCUSIGN_ACCOUNT_ID
        and settings.DOCUSIGN_BASE_URL
        and getattr(settings, "DOCUSIGN_USER_ID", "")
    )


def _header(headers: dict[str, str], name: str) -> str:
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted and value:
            return str(value)
    return ""


def create_envelope(
    *,
    template_id: str | None,
    signer_email: str,
    signer_name: str,
    document_name: str,
    return_url: str,
) -> EnvelopeResult:
    # Stub only when explicitly allowed (test + COSIGN_MODE=stub).
    if allow_cosign_stub():
        envelope_id = f"stub-env-{uuid.uuid4().hex[:12]}"
        sep = "&" if "?" in return_url else "?"
        return EnvelopeResult(
            envelope_id=envelope_id,
            signing_url=f"{return_url}{sep}envelope_id={envelope_id}&stub=1",
            status="pending",
            raw={
                "stub": True,
                "template_id": template_id,
                "signer_email": signer_email,
                "signer_name": signer_name,
                "document_name": document_name,
                "docusign_configured": _configured(),
            },
        )
    if not _configured():
        raise RuntimeError(
            "DocuSign is not configured. Set COSIGN_MODE=stub with FORFAITIFY_MODE=test "
            "for local flows, or provide live DocuSign credentials."
        )

    # AUDIT-006 residual: live create requires an active template_id (refuse empty envelopes).
    tid = (template_id or "").strip()
    if not tid:
        raise RuntimeError(
            "Live DocuSign requires a non-empty template_id. "
            "Set DOCUSIGN_TEMPLATE_ID / pass template_id, or use COSIGN_MODE=stub in test."
        )

    # Live path: create envelope via DocuSign eSign REST (JWT auth token expected in env).
    # DOCUSIGN_ACCESS_TOKEN may be injected by ops; otherwise we fail closed rather than invent IDs.
    access_token = (getattr(settings, "DOCUSIGN_ACCESS_TOKEN", "") or "").strip()
    if not access_token:
        raise RuntimeError(
            "Live DocuSign requires DOCUSIGN_ACCESS_TOKEN (JWT exchange) in addition to account keys."
        )

    base = str(settings.DOCUSIGN_BASE_URL).rstrip("/")
    account_id = settings.DOCUSIGN_ACCOUNT_ID
    # Prefer template roles only — do not invent blank document envelopes.
    payload: dict[str, Any] = {
        "emailSubject": document_name or "Forfaitify agreement",
        "status": "sent",
        "templateId": tid,
        "templateRoles": [
            {
                "email": signer_email,
                "name": signer_name,
                "roleName": "Signer",
                "clientUserId": signer_email,
            }
        ],
    }

    resp = httpx.post(
        f"{base}/v2.1/accounts/{account_id}/envelopes",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json=payload,
        timeout=30.0,
    )
    if resp.status_code >= 400:
        logger.error("DocuSign envelope create failed: %s %s", resp.status_code, resp.text[:500])
        raise RuntimeError(f"DocuSign envelope create failed ({resp.status_code}).")
    data = resp.json()
    envelope_id = str(data.get("envelopeId") or "").strip()
    if not envelope_id:
        raise RuntimeError("DocuSign returned no envelopeId.")

    # Recipient view (embedded signing URL)
    view_payload = {
        "returnUrl": return_url,
        # AUDIT-011: never use authenticationMethod=none for embedded signing.
        "authenticationMethod": "email",
        "email": signer_email,
        "userName": signer_name,
        "clientUserId": signer_email,
    }
    view_resp = httpx.post(
        f"{base}/v2.1/accounts/{account_id}/envelopes/{envelope_id}/views/recipient",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json=view_payload,
        timeout=30.0,
    )
    signing_url = return_url
    if view_resp.status_code < 400:
        signing_url = str(view_resp.json().get("url") or return_url)

    return EnvelopeResult(
        envelope_id=envelope_id,
        signing_url=signing_url,
        status="pending",
        raw=data,
    )


def retrieve_envelope(envelope_id: str) -> dict[str, Any]:
    """AUDIT-011: verify envelope status at DocuSign before trusting webhook."""
    if allow_cosign_stub() and not _configured():
        # Stub: open envelope unless webhook already completed it separately.
        return {"status": "sent", "envelopeId": envelope_id}
    access_token = (getattr(settings, "DOCUSIGN_ACCESS_TOKEN", "") or "").strip()
    account_id = getattr(settings, "DOCUSIGN_ACCOUNT_ID", "") or ""
    base = (getattr(settings, "DOCUSIGN_BASE_URL", "") or "").rstrip("/")
    if not access_token or not account_id or not base:
        raise RuntimeError("DocuSign is not configured for envelope retrieve.")
    resp = httpx.get(
        f"{base}/v2.1/accounts/{account_id}/envelopes/{envelope_id}",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30.0,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"DocuSign envelope retrieve failed ({resp.status_code}).")
    data = resp.json() if resp.content else {}
    if not isinstance(data, dict):
        raise RuntimeError("DocuSign envelope retrieve returned non-object.")
    return data


def parse_webhook(headers: dict[str, str], body: bytes) -> WebhookEvent:
    payload = json.loads(body.decode() or "{}")
    status_raw = (payload.get("status") or payload.get("event") or "pending").lower()
    mapping = {
        "completed": "signed",
        "signed": "signed",
        "declined": "rejected",
        "rejected": "rejected",
        "voided": "rejected",
    }
    envelope_id = str(payload.get("envelopeId") or payload.get("envelope_id") or "").strip()
    if not envelope_id:
        raise ValueError("envelopeId is required.")
    event_id = str(
        payload.get("eventId")
        or payload.get("event_id")
        or payload.get("id")
        or f"{envelope_id}:{status_raw}"
    ).strip()
    return WebhookEvent(
        envelope_id=envelope_id,
        status=mapping.get(status_raw, "pending"),
        raw=payload,
        event_id=event_id[:128],
    )


def verify_webhook_signature(headers: dict[str, str], body: bytes) -> bool:
    """AUDIT-024 residual: live verify is HMAC-only (no raw-secret equality)."""
    secret = getattr(settings, "DOCUSIGN_WEBHOOK_SECRET", "") or ""
    if not secret:
        return False
    provided = _header(headers, "x-docusign-signature-1")
    if not provided:
        return False
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    if hmac.compare_digest(digest, provided):
        return True
    # Stub/test only: allow legacy raw-secret equality when cosign stub is active.
    if allow_cosign_stub():
        return hmac.compare_digest(provided, secret)
    return False
