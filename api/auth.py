"""Access control for ``/api/*`` (all routes except ``GET /api/health``, ``POST /api/pair`` and
``POST /api/webhooks/*``). A request is let in, first match wins, as:

* ``master``: ``Authorization: Bearer <API_TOKEN>`` (constant-time compare) while API_TOKEN is set.
* ``device``: ``Authorization: Bearer wsed_...``, the key of a paired device that is not revoked
  (:mod:`wse.app.devices`). This works whether or not API_TOKEN is set: pairing a device is an explicit grant.
* ``loopback``: API_TOKEN unset and a loopback request. "Loopback" means the TCP peer is 127.0.0.1/::1, the
  ``Host`` header names a loopback host (a DNS-rebinding page cannot pass) and no proxy forwarding header is present
  (a local reverse proxy exposing the API needs a token).

Anything else is refused: 401 (``WWW-Authenticate: Bearer``) when API_TOKEN is set or a bearer value was sent,
else 403 telling the operator to set API_TOKEN. The kind is left in ``request.state.auth`` (and the device id in
``request.state.device_id``). Either way, a state-changing request (POST/PATCH/PUT/DELETE) that carries an
``Origin`` header must come from the API's own origin or one listed in ``CORS_ORIGINS`` (cross-site request forgery
guard for the loopback mode).

:func:`client_ip` names the client for rate limits: the TCP peer, or the rightmost valid ``X-Forwarded-For`` address
when the peer is a proxy listed in ``TRUSTED_PROXIES``. It never affects the loopback rule above.
"""
from __future__ import annotations

import functools
import hmac
import ipaddress
from typing import Literal

from fastapi import HTTPException, Request

from wse.app.devices import DEVICE_KEY_PREFIX
from wse.app.settings import Settings, normalize_origin

from .deps import get_state

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
FORWARDING_HEADERS = ("forwarded", "x-forwarded-for", "x-real-ip", "x-forwarded-host")
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
LOOPBACK_ONLY_MESSAGE = (
    "API_TOKEN is not set, so this API only serves requests from this machine (127.0.0.1 or ::1). "
    "Set API_TOKEN and send it as 'Authorization: Bearer <token>' to use it from elsewhere.")
CROSS_ORIGIN_MESSAGE = "cross-origin request refused: add the origin to CORS_ORIGINS"
AuthKind = Literal["master", "device", "loopback"]

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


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


def bearer_value(header: str | None) -> str | None:
    """The credential of an ``Authorization: Bearer <value>`` header, or None."""
    scheme, _, value = (header or "").strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip() or None


def token_ok(header: str | None, token: str) -> bool:
    value = bearer_value(header)
    if value is None:
        return False
    return hmac.compare_digest(value.encode("utf-8"), token.encode("utf-8"))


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


def _ip(text: str) -> IPAddress | None:
    value = text.strip()
    if value.startswith("[") and "]" in value:
        value = value[1:value.index("]")]
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


@functools.lru_cache(maxsize=16)
def _networks(entries: tuple[str, ...]) -> tuple[IPNetwork, ...]:
    return tuple(ipaddress.ip_network(entry, strict=False) for entry in entries)


def client_ip(request: Request, settings: Settings) -> str:
    """The client's address: the TCP peer, or, when the peer is inside ``TRUSTED_PROXIES`` and sent
    ``X-Forwarded-For``, the rightmost valid address in that header (the one the trusted proxy appended)."""
    peer_text = request.client.host if request.client else ""
    peer = _ip(peer_text)
    if peer is None:
        return peer_text or "unknown"
    if settings.trusted_proxies and any(peer in network for network in _networks(settings.trusted_proxies)):
        hops = [hop for header in request.headers.getlist("x-forwarded-for") for hop in header.split(",")]
        for hop in reversed(hops):
            forwarded = _ip(hop)
            if forwarded is not None:
                return str(forwarded)
    return str(peer)


async def resolve_auth(request: Request) -> AuthKind | None:
    """How ``request`` is let in to the protected routes (first match wins, see the module docstring), or None.
    A device key also leaves its device id in ``request.state.device_id``. Nothing else is checked here."""
    state = get_state(request)
    settings = state.settings
    bearer = bearer_value(request.headers.get("authorization"))
    if settings.api_token and bearer is not None and hmac.compare_digest(bearer.encode("utf-8"),
                                                                         settings.api_token.encode("utf-8")):
        return "master"
    if bearer is not None and bearer.startswith(DEVICE_KEY_PREFIX) and (
            device_id := await state.devices.authenticate(state.session_factory, bearer)) is not None:
        request.state.device_id = device_id
        return "device"
    if not settings.api_token and is_loopback_request(request):
        return "loopback"
    return None


async def require_api(request: Request) -> None:
    """FastAPI dependency guarding the protected ``/api`` routes."""
    settings = get_state(request).settings
    kind = await resolve_auth(request)
    if kind is None:
        if settings.api_token or bearer_value(request.headers.get("authorization")) is not None:
            raise HTTPException(401, "missing or invalid API token", headers={"WWW-Authenticate": "Bearer"})
        raise HTTPException(403, LOOPBACK_ONLY_MESSAGE)
    request.state.auth = kind
    if request.method in UNSAFE_METHODS and not origin_allowed(request, settings):
        raise HTTPException(403, CROSS_ORIGIN_MESSAGE)


__all__ = ["CROSS_ORIGIN_MESSAGE", "LOOPBACK_ONLY_MESSAGE", "AuthKind", "bearer_value", "client_ip", "host_name",
           "is_loopback_request", "origin_allowed", "require_api", "resolve_auth", "token_ok"]
