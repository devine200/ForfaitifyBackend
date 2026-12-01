"""DocuSign (or compatible e-sign) client. Stubbed when COSIGN_MODE=stub in test."""

from __future__ import annotations

import hashlib
import hmac
import uuid
from dataclasses import dataclass
from typing import Any

from django.conf import settings

from common.runtime import allow_cosign_stub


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


def _configured() -> bool:
    return bool(
        settings.DOCUSIGN_INTEGRATION_KEY
        and settings.DOCUSIGN_ACCOUNT_ID
        and settings.DOCUSIGN_BASE_URL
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
    # Live JWT envelope creation is not implemented yet. Stub only in test + COSIGN_MODE=stub.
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
    # Placeholder until JWT envelope creation is implemented.
    raise RuntimeError("Live DocuSign envelope creation is not implemented yet.")


def parse_webhook(headers: dict[str, str], body: bytes) -> WebhookEvent:
    import json

    payload = json.loads(body.decode() or "{}")
    status_raw = (payload.get("status") or payload.get("event") or "pending").lower()
    mapping = {
        "completed": "signed",
        "signed": "signed",
        "declined": "rejected",
        "rejected": "rejected",
        "voided": "rejected",
    }
    return WebhookEvent(
        envelope_id=payload.get("envelopeId") or payload.get("envelope_id") or "",
        status=mapping.get(status_raw, "pending"),
        raw=payload,
    )


def verify_webhook_signature(headers: dict[str, str], body: bytes) -> bool:
    secret = getattr(settings, "DOCUSIGN_WEBHOOK_SECRET", "") or ""
    if not secret:
        return False
    provided = _header(headers, "x-docusign-signature-1")
    if not provided:
        return False
    if hmac.compare_digest(provided, secret):
        return True
    # Optional HMAC-of-body for proxies that sign the payload.
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, provided)
