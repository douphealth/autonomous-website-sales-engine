"""ASGI middleware: CORS with Private Network Access, baseline security headers, and access-log redaction.

CORS: only origins ``Settings.allows_origin`` accepts (``CORS_ORIGINS``, plus the deployment addresses of a listed
Cloudflare Pages project) get ``Access-Control-Allow-Origin``. Preflights allow
the methods GET, POST, PATCH, DELETE (revoking a device), OPTIONS and the headers Authorization and Content-Type,
and answer a Private Network
Access request (``Access-Control-Request-Private-Network: true``) with ``Access-Control-Allow-Private-Network:
true``, so a UI on ``https://<project>.pages.dev`` can call an API on localhost
(https://wicg.github.io/private-network-access/#headers, https://fetch.spec.whatwg.org/#http-cors-protocol).
The settings are read per request from the app state, so the module-level app needs no settings at import.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from wse.app.settings import Settings

ALLOWED_METHODS = ("GET", "POST", "PATCH", "DELETE", "OPTIONS")
ALLOWED_HEADERS = ("Authorization", "Content-Type")
#: Request headers browsers may always send (CORS-safelisted); allowed in preflights without listing.
SAFELISTED = frozenset({"accept", "accept-language", "content-language", "content-type"})
EXPOSED_HEADERS = "Content-Disposition"
#: How long a browser remembers a preflight: two hours, the most Chromium keeps. Regression: with ten minutes a
#: dashboard on Cloudflare Pages asked again before almost every request.
PREFLIGHT_MAX_AGE = "7200"


def _allowed(scope: Scope, origin: str | None) -> bool:
    app = scope.get("app")
    state = getattr(getattr(app, "state", None), "wse", None)
    settings = getattr(state, "settings", None)
    return isinstance(settings, Settings) and settings.allows_origin(origin)


class CorsMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        allowed = _allowed(scope, origin)
        if origin is not None and scope["method"] == "OPTIONS" and "access-control-request-method" in headers:
            await self._preflight(scope, receive, send, headers, origin if allowed else None)
            return
        if not allowed or origin is None:
            await self.app(scope, receive, send)
            return

        async def send_with_cors(message: Message) -> None:
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                out["Access-Control-Allow-Origin"] = origin
                out["Access-Control-Expose-Headers"] = EXPOSED_HEADERS
                out.add_vary_header("Origin")
            await send(message)

        await self.app(scope, receive, send_with_cors)

    async def _preflight(self, scope: Scope, receive: Receive, send: Send, headers: Headers,
                         origin: str | None) -> None:
        method = headers.get("access-control-request-method", "").upper()
        requested = [h.strip().lower() for h in headers.get("access-control-request-headers", "").split(",")
                     if h.strip()]
        allowed_headers = {h.lower() for h in ALLOWED_HEADERS} | SAFELISTED
        out: list[tuple[bytes, bytes]] = [(b"vary", b"Origin, Access-Control-Request-Method, "
                                                   b"Access-Control-Request-Headers, "
                                                   b"Access-Control-Request-Private-Network"),
                                          (b"content-type", b"text/plain; charset=utf-8")]
        if origin is None or method not in ALLOWED_METHODS or not set(requested) <= allowed_headers:
            body = b"CORS request not allowed"
            status = 403
        else:
            body = b""
            status = 204
            out += [(b"access-control-allow-origin", origin.encode("latin-1")),
                    (b"access-control-allow-methods", ", ".join(ALLOWED_METHODS).encode()),
                    (b"access-control-allow-headers", ", ".join(ALLOWED_HEADERS).encode()),
                    (b"access-control-max-age", PREFLIGHT_MAX_AGE.encode())]
            if headers.get("access-control-request-private-network", "").lower() == "true":
                out.append((b"access-control-allow-private-network", b"true"))
        out.append((b"content-length", str(len(body)).encode()))
        await send({"type": "http.response.start", "status": status, "headers": out})
        await send({"type": "http.response.body", "body": body})


class SecurityHeadersMiddleware:
    """``X-Content-Type-Options: nosniff`` on every response (routes add their own CSP/referrer headers)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                out.setdefault("X-Content-Type-Options", "nosniff")
            await send(message)

        await self.app(scope, receive, send_with_headers)


class ServerErrorJsonMiddleware:
    """Turns any unhandled exception into ``500 {"detail": "internal server error"}`` and logs only the exception
    type and the redacted path. It does not re-raise, so the server never logs a traceback (SQL errors can carry
    row values: business names, contact details, reply text). Added first, it sits inside the CORS and security
    header middleware (the 500 gets their headers) and outside the router's HTTPException handling. When the
    response had already started (a stream), the body is ended instead."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False
        finished = False

        async def tracking_send(message: Message) -> None:
            nonlocal started, finished
            if message["type"] == "http.response.start":
                started = True
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                finished = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception as exc:
            _log.error("unhandled error on %s %s (%s)", scope.get("method", "?"), redact_path(scope.get("path", "")),
                       type(exc).__name__)
            if finished:
                return
            try:
                if not started:
                    body = b'{"detail":"internal server error"}'
                    await send({"type": "http.response.start", "status": 500,
                                "headers": [(b"content-type", b"application/json"),
                                            (b"content-length", str(len(body)).encode()),
                                            (b"cache-control", b"no-store")]})
                    await send({"type": "http.response.body", "body": body})
                else:
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
            except Exception as send_error:  # the client went away
                _log.info("could not send the error response (%s)", type(send_error).__name__)


_log = logging.getLogger("api")


#: Path prefixes whose next segment names a business (slug) or carries a token.
_REDACT = re.compile(r"^/(preview|claim|u)/[^/?#]*(.*)$")


def redact_path(path: str) -> str:
    """Access-log form of a request path: no query string, and no slug or token."""
    bare = path.split("?", 1)[0]
    match = _REDACT.match(bare)
    if match is None:
        return bare
    rest = "/..." if match.group(2).strip("/") else ""
    return f"/{match.group(1)}/<redacted>{rest}"


class AccessLogRedactor(logging.Filter):
    """Rewrites uvicorn's access-log record (``client, method, path, version, status``) with :func:`redact_path`."""

    def filter(self, record: logging.LogRecord) -> bool:
        args: Any = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], redact_path(args[2]), *args[3:])
        return True


_FILTER = AccessLogRedactor()


def install_access_log_redaction() -> None:
    logger = logging.getLogger("uvicorn.access")
    if _FILTER not in logger.filters:
        logger.addFilter(_FILTER)


__all__ = ["ALLOWED_HEADERS", "ALLOWED_METHODS", "AccessLogRedactor", "CorsMiddleware", "SecurityHeadersMiddleware",
           "ServerErrorJsonMiddleware", "install_access_log_redaction", "redact_path"]
