"""Access control for ``/api/*`` (all routes except ``GET /api/health`` and ``POST /api/webhooks/*``).

* ``API_TOKEN`` set: every request needs ``Authorization: Bearer <API_TOKEN>`` (constant-time compare), else 401.
* ``API_TOKEN`` unset: only loopback clients are served (403 otherwise, telling the operator to set API_TOKEN).
  "Loopback" means the TCP peer is 127.0.0.1/::1, the ``Host`` header names a loopback host (a DNS-rebinding page
  cannot pass) and no proxy forwarding header is present (a local reverse proxy exposing the API needs a token).
* Either way, a state-changing request (POST/PATCH/PUT/DELETE) that carries an ``Origin`` header must come from the
  API's own origin or one listed in ``CORS_ORIGINS`` (cross-site request forgery guard for the loopback mode).
"""
from __future__ import annotations

import hmac
import ipaddress

from fastapi import HTTPException, Request

from wse.app.settings import Settings, normalize_origin

from .deps import get_state

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
FORWARDING_HEADERS = ("forwarded", "x-forwarded-for", "x-real-ip", "x-forwarded-host")
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
LOOPBACK_ONLY_MESSAGE = (
    "API_TOKEN is not set, so this API only serves requests from this machine (127.0.0.1 or ::1). "
    "Set API_TOKEN and send it as 'Authorization: Bearer <token>' to use it from elsewhere.")


def _is_loopback_ip(host: str | None) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def host_name(host_header: str) -> str:
    """The host part of a ``Host`` header (``[::1]:8000`` -> ``::1``, ``localhost:8000`` -> ``localhost``)."""
    value = host_header.strip().lower()
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


def is_loopback_request(request: Request) -> bool:
    client = request.client.host if request.client else None
    if not _is_loopback_ip(client):
        return False
    if any(name in request.headers for name in FORWARDING_HEADERS):
        return False
    host = host_name(request.headers.get("host", ""))
    return host in LOOPBACK_HOSTS or host.endswith(".localhost") or _is_loopback_ip(host)


def token_ok(header: str | None, token: str) -> bool:
    scheme, _, value = (header or "").strip().partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(value.strip().encode("utf-8"), token.encode("utf-8"))


def origin_allowed(request: Request, settings: Settings) -> bool:
    origin = request.headers.get("origin")
    if origin is None:
        return True
    normalized = normalize_origin(origin)
    if normalized is None:
        return False
    if normalized in settings.cors_origins:
        return True
    host = request.headers.get("host", "").strip().lower()
    own = {f"http://{host}", f"https://{host}"}
    return normalized in {normalize_origin(o) for o in own}


async def require_api(request: Request) -> None:
    """FastAPI dependency guarding the protected ``/api`` routes."""
    settings = get_state(request).settings
    if settings.api_token:
        if not token_ok(request.headers.get("authorization"), settings.api_token):
            raise HTTPException(401, "missing or invalid API token", headers={"WWW-Authenticate": "Bearer"})
    elif not is_loopback_request(request):
        raise HTTPException(403, LOOPBACK_ONLY_MESSAGE)
    if request.method in UNSAFE_METHODS and not origin_allowed(request, settings):
        raise HTTPException(403, "cross-origin request refused: add the origin to CORS_ORIGINS")


__all__ = ["LOOPBACK_ONLY_MESSAGE", "host_name", "is_loopback_request", "origin_allowed", "require_api", "token_ok"]
