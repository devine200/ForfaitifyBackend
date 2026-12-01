"""HttpOnly refresh-token cookie helpers (AUDIT-017)."""

from __future__ import annotations

from django.conf import settings

REFRESH_COOKIE_NAME = "forfaitify_refresh"


def _cookie_secure() -> bool:
    # Secure required for SameSite=None; enable whenever not DEBUG.
    return not bool(getattr(settings, "DEBUG", False))


def _cookie_samesite() -> str:
    # AUDIT-017: Strict by default. Override via env for cross-site SPA (None) or local (Lax).
    configured = getattr(settings, "REFRESH_COOKIE_SAMESITE", None)
    if configured:
        return str(configured)
    if _cookie_secure():
        return "Strict"
    return "Lax"


def set_refresh_cookie(response, refresh: str) -> None:
    response.set_cookie(
        REFRESH_COOKIE_NAME,
        refresh,
        max_age=int(settings.SIMPLE_JWT["REFRESH_TOKEN_LIFETIME"].total_seconds()),
        httponly=True,
        secure=_cookie_secure(),
        samesite=_cookie_samesite(),
        path="/",
    )


def clear_refresh_cookie(response) -> None:
    response.delete_cookie(
        REFRESH_COOKIE_NAME,
        path="/",
        samesite=_cookie_samesite(),
    )


def read_refresh_token(request) -> str | None:
    # AUDIT-017 residual: cookie only — JS must not supply refresh in the body.
    raw = str(request.COOKIES.get(REFRESH_COOKIE_NAME) or "").strip()
    return raw or None
