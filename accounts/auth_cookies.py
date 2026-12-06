"""HttpOnly refresh-token cookie helpers + double-submit CSRF (AUDIT-017 / AUDIT-036)."""

from __future__ import annotations

import hmac
import secrets

from django.conf import settings
from rest_framework.response import Response

REFRESH_COOKIE_NAME = "forfaitify_refresh"
CSRF_COOKIE_NAME = "forfaitify_csrf"
CSRF_HEADER_NAME = "X-CSRFToken"


def _cookie_secure() -> bool:
    # AUDIT-016: Secure whenever prod mode or DEBUG is off.
    if getattr(settings, "FORFAITIFY_MODE", "test") == "prod":
        return True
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
    # AUDIT-036: readable CSRF twin for double-submit on cookie-auth POSTs.
    set_csrf_cookie(response)


def set_csrf_cookie(response) -> str:
    token = secrets.token_urlsafe(32)
    response.set_cookie(
        CSRF_COOKIE_NAME,
        token,
        max_age=int(settings.SIMPLE_JWT["REFRESH_TOKEN_LIFETIME"].total_seconds()),
        httponly=False,
        secure=_cookie_secure(),
        samesite=_cookie_samesite(),
        path="/",
    )
    return token


def clear_refresh_cookie(response) -> None:
    response.delete_cookie(
        REFRESH_COOKIE_NAME,
        path="/",
        samesite=_cookie_samesite(),
    )
    response.delete_cookie(
        CSRF_COOKIE_NAME,
        path="/",
        samesite=_cookie_samesite(),
    )


def read_refresh_token(request) -> str | None:
    # AUDIT-017 residual: cookie only — JS must not supply refresh in the body.
    raw = str(request.COOKIES.get(REFRESH_COOKIE_NAME) or "").strip()
    return raw or None


def read_csrf_cookie(request) -> str:
    return str(request.COOKIES.get(CSRF_COOKIE_NAME) or "").strip()


def read_csrf_header(request) -> str:
    return str(request.headers.get(CSRF_HEADER_NAME) or "").strip()


def csrf_ok(request) -> bool:
    """Double-submit: header must match non-empty CSRF cookie."""
    cookie = read_csrf_cookie(request)
    header = read_csrf_header(request)
    if not cookie or not header:
        return False
    return hmac.compare_digest(cookie, header)


def require_cookie_csrf(request) -> Response | None:
    """
    AUDIT-036: when refresh cookie is present, require matching X-CSRFToken.
    Returns a DRF Response on failure, else None.
    """
    if not read_refresh_token(request):
        return None
    if csrf_ok(request):
        return None
    return Response(
        {"detail": "CSRF check failed.", "code": "csrf_failed"},
        status=403,
    )
