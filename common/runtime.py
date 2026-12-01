"""Integration runtime mode — independent of Django DEBUG.

FORFAITIFY_MODE=test|prod controls whether stub/dummy rails are allowed.
DJANGO_DEBUG only controls verbose errors / static serving.
"""

from __future__ import annotations

from django.conf import settings


def forfaitify_mode() -> str:
    return getattr(settings, "FORFAITIFY_MODE", "test")


def is_prod() -> bool:
    return forfaitify_mode() == "prod"


def is_test() -> bool:
    return not is_prod()


def allow_payment_dummy() -> bool:
    return is_test() and (settings.PAYMENT_PROCESSOR or "").strip().lower() == "dummy"


def payment_dummy_instant_settle() -> bool:
    """Fast demo path: credit on create. Default off so UI shows webhook settle."""
    return allow_payment_dummy() and bool(
        getattr(settings, "PAYMENT_DUMMY_INSTANT_SETTLE", False)
    )


def allow_simulate_settle() -> bool:
    """Test-only: authenticated client may trigger a signed dummy webhook settle."""
    return allow_payment_dummy() and not payment_dummy_instant_settle()


def allow_auth_stub() -> bool:
    return is_test() and bool(getattr(settings, "AUTH_STUB_MODE", False))


def allow_didit_auto_admin() -> bool:
    """Deprecated: Didit never auto-approves admin_status (Phase 2A). Always False."""
    return False


def allow_cosign_stub() -> bool:
    return is_test() and getattr(settings, "COSIGN_MODE", "stub") == "stub"


def runtime_public_dict() -> dict:
    """Safe for the SPA — no secrets."""
    processor = (settings.PAYMENT_PROCESSOR or "dummy").strip().lower()
    return {
        "forfaitify_mode": forfaitify_mode(),
        "payment_processor": processor,
        "payment_dummy_instant_settle": payment_dummy_instant_settle(),
        "simulate_settle_enabled": allow_simulate_settle(),
        "cosign_mode": getattr(settings, "COSIGN_MODE", "stub"),
        "didit_mode": getattr(settings, "DIDIT_MODE", "test"),
        "auth_stub_mode": allow_auth_stub(),
        "kyc_admin_review_email": bool(getattr(settings, "KYC_ADMIN_REVIEW_EMAIL", False)),
        "didit_auto_admin": False,
    }
