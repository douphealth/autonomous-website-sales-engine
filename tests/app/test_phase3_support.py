"""Offline fixtures for the Phase 3 verifier tests (no tests here).

* :class:`LocalWeb`: an asyncio HTTP/1.1 server on 127.0.0.1 that routes by Host header and path, so one
  port serves many fictional ``.test`` sites. Port 443 behaves like an http-only site's by default:
  the connection is refused (instantly, by :class:`TestBackend`), and probes fall back to
  ``http://``. ``LocalWeb(https="eof")`` instead lets the server close the TLS handshake (a real
  ``SSLEOFError``), and ``https="bad_cert"`` makes the handshake fail certificate verification.
* :class:`FakeResolver`: a scripted DNS resolver (unknown names are NXDOMAIN) that counts concurrency.
* :func:`make_client`: a :class:`SafeHttpClient` wired to both through the explicit test hook.

All business data is synthetic: fictional names, 555-01xx numbers and reserved ``.test`` domains.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import ssl
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import httpcore

from wse.app.settings import Settings
from wse.app.verify.net import DnsAnswer, DnsStatus, GuardedResolver, LoopbackTestHook, SafeHttpClient

LOOPBACK = "127.0.0.1"
#: Sentinel ports :class:`TestBackend` answers itself; nothing real is ever contacted on them.
REFUSED_PORT = 1
BAD_CERT_PORT = 2


@dataclass
class Route:
    status: int = 200
    body: bytes | str = b""
    headers: dict[str, str] = field(default_factory=dict)
    content_type: str = "text/html; charset=utf-8"
    delay_s: float = 0.0
    #: Body sent in these pieces with ``chunk_delay_s`` between them (slow-trickle tests).
    chunks: list[bytes] | None = None
    chunk_delay_s: float = 0.0


Handler = Route | list[Route] | Callable[[str, str], Awaitable[Route]]


class LocalWeb:
    def __init__(self, *, https: str = "refuse") -> None:
        self.routes: dict[tuple[str, str], Handler] = {}
        self.requests: list[tuple[str, str]] = []
        #: Request headers (lower-case names) in arrival order, parallel to ``requests``.
        self.request_headers: list[dict[str, str]] = []
        self.active = 0
        self.max_active = 0
        self.tls_hellos = 0
        self.port = 0
        #: What port 443 does: "refuse" (no listener), "eof" (handshake closed), "bad_cert".
        self.https = https
        self._server: asyncio.Server | None = None

    @property
    def https_port(self) -> int:
        return {"refuse": REFUSED_PORT, "eof": self.port, "bad_cert": BAD_CERT_PORT}[self.https]

    # -- routing ------------------------------------------------------------------------------
    def add(self, host: str, path: str = "/", route: Handler | None = None, **kw: Any) -> LocalWeb:
        self.routes[(host.lower(), path)] = route if route is not None else Route(**kw)
        return self

    def page(self, host: str, html: str, path: str = "/") -> LocalWeb:
        return self.add(host, path, Route(body=html))

    def redirect(self, host: str, location: str, path: str = "/", status: int = 302) -> LocalWeb:
        return self.add(host, path, Route(status=status, headers={"Location": location}))

    @property
    def hosts(self) -> frozenset[str]:
        return frozenset(h for h, _ in self.routes)

    def hits(self, host: str) -> int:
        return sum(1 for h, _ in self.requests if h == host)

    # -- lifecycle ----------------------------------------------------------------------------
    async def start(self) -> LocalWeb:
        self._server = await asyncio.start_server(self._handle, LOOPBACK, 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 2)

    async def _route(self, host: str, path: str) -> Route:
        handler = self.routes.get((host, path)) or self.routes.get((host, "*"))
        if handler is None:
            return Route(status=404, body="not found")
        if isinstance(handler, Route):
            return handler
        if isinstance(handler, list):
            return handler.pop(0) if len(handler) > 1 else handler[0]
        return await handler(host, path)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        counted = False
        try:
            first = await reader.read(1)
            if not first or first == b"\x16":  # empty or a TLS ClientHello: this server speaks plain HTTP only
                self.tls_hellos += first == b"\x16"
                return
            head = first + await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            _method, target, _version = lines[0].split(" ", 2)
            headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:] if ln)}
            host = headers.get("host", "").split(":")[0].lower()
            path = target.split("?", 1)[0]
            self.requests.append((host, path))
            self.request_headers.append(headers)
            self.active += 1
            counted = True
            self.max_active = max(self.max_active, self.active)
            route = await self._route(host, path)
            if route.delay_s:
                await asyncio.sleep(route.delay_s)
            body = route.body.encode() if isinstance(route.body, str) else route.body
            pieces = route.chunks if route.chunks is not None else [body]
            length = sum(len(p) for p in pieces)
            out_headers = {"Content-Type": route.content_type, "Content-Length": str(length), "Connection": "close",
                           **route.headers}
            status_line = f"HTTP/1.1 {route.status} {'OK' if route.status < 400 else 'Error'}\r\n"
            writer.write((status_line + "".join(f"{k}: {v}\r\n" for k, v in out_headers.items()) + "\r\n")
                         .encode("latin-1"))
            for i, piece in enumerate(pieces):
                if i and route.chunk_delay_s:
                    await asyncio.sleep(route.chunk_delay_s)
                writer.write(piece)
                await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError):
            pass
        finally:
            if counted:
                self.active -= 1
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()


class FakeResolver:
    """Scripted DNS. ``answers`` maps a name to a DnsAnswer, a status, an address tuple, or a list of
    those (consumed in order, the last one repeating). Unknown names are NXDOMAIN."""

    def __init__(self, answers: Mapping[str, Any] | None = None, *, delay_s: float = 0.0,
                 default: Any = DnsStatus.NXDOMAIN) -> None:
        self.answers: dict[str, Any] = dict(answers or {})
        self.delay_s = delay_s
        self.default = default
        self.calls: list[str] = []
        self.active = 0
        self.max_active = 0

    def set(self, host: str, value: Any) -> None:
        self.answers[host] = value

    def point(self, hosts: Iterable[str], address: str = LOOPBACK) -> None:
        for host in hosts:
            self.answers[host] = (address,)

    @staticmethod
    def _answer(value: Any) -> DnsAnswer:
        if isinstance(value, DnsAnswer):
            return value
        if isinstance(value, DnsStatus):
            return DnsAnswer(value)
        if isinstance(value, tuple):
            return DnsAnswer(DnsStatus.OK, value)
        raise TypeError(value)

    async def resolve(self, host: str) -> DnsAnswer:
        self.calls.append(host)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            value = self.answers.get(host, self.default)
            if isinstance(value, list):
                value = value.pop(0) if len(value) > 1 else value[0]
            return self._answer(value)
        finally:
            self.active -= 1


async def _no_sleep(_seconds: float) -> None:
    await asyncio.sleep(0)


def connect_error(cause: BaseException) -> httpcore.ConnectError:
    """An httpcore ConnectError raised from ``cause``, as httpcore's own backends raise them."""
    try:
        try:
            raise cause
        except BaseException as inner:
            raise httpcore.ConnectError(str(inner)) from inner
    except httpcore.ConnectError as exc:
        return exc


class _FailingTlsStream(httpcore.AsyncNetworkStream):
    """A connected stream whose TLS handshake fails with ``error`` (what httpcore's AnyIO backend
    raises: ``ConnectError`` from the ``ssl`` exception)."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:  # noqa: ASYNC109
        raise httpcore.ReadError("handshake never completed")

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:  # noqa: ASYNC109
        raise httpcore.WriteError("handshake never completed")

    async def aclose(self) -> None:
        return None

    async def start_tls(self, ssl_context: ssl.SSLContext, server_hostname: str | None = None,
                        timeout: float | None = None) -> httpcore.AsyncNetworkStream:  # noqa: ASYNC109
        raise connect_error(self._error)

    def get_extra_info(self, info: str) -> Any:
        return None


class TestBackend(httpcore.AsyncNetworkBackend):
    """The socket layer for tests: :data:`REFUSED_PORT` is refused and :data:`BAD_CERT_PORT` fails TLS
    verification at once; every other connect goes to ``inner`` (the real AnyIO backend by default)."""

    __test__ = False  # not a pytest test class

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self.inner = inner or httpcore.AnyIOBackend()

    async def connect_tcp(self, host: str, port: int, timeout: float | None = None,  # noqa: ASYNC109
                          local_address: str | None = None,
                          socket_options: Iterable[Any] | None = None) -> httpcore.AsyncNetworkStream:
        if port == REFUSED_PORT:
            raise connect_error(ConnectionRefusedError(errno.ECONNREFUSED, "refused"))
        if port == BAD_CERT_PORT:
            return _FailingTlsStream(ssl.SSLCertVerificationError(
                1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer cert"))
        return await self.inner.connect_tcp(host, port, timeout=timeout, local_address=local_address,
                                            socket_options=socket_options)

    async def sleep(self, seconds: float) -> None:
        await self.inner.sleep(seconds)


def make_client(settings: Settings, web: LocalWeb | None, resolver: FakeResolver, *, point_web: bool = True,
                hook_hosts: Iterable[str] = (), **kw: Any) -> SafeHttpClient:
    """A SafeHttpClient whose DNS is ``resolver`` and whose loopback access is limited to ``web``'s hosts."""
    hosts = set(hook_hosts)
    port_map: dict[int, int] = {}
    if web is not None:
        hosts |= set(web.hosts)
        port_map = {80: web.port, 443: web.https_port}
        if point_web:
            resolver.point(web.hosts)
    kw.setdefault("max_retries", 0)
    kw.setdefault("backoff_base_s", 0.0)
    kw.setdefault("timeout_s", 3.0)
    kw.setdefault("sleep", _no_sleep)
    kw["network_backend"] = TestBackend(kw.get("network_backend"))
    guarded = GuardedResolver(resolver, concurrency=settings.dns_concurrency, max_retries=kw["max_retries"],
                              backoff_base_s=0.0, timeout_s=2.0, sleep=_no_sleep)
    hook = LoopbackTestHook(hosts=frozenset(hosts), port_map=port_map) if hosts else None
    return SafeHttpClient(settings, resolver=guarded, test_hook=hook, **kw)


def business_page(name: str, *, phone: str = "", city: str = "", trade_words: str = "plumbing repair",
                  title: str | None = None, extra: str = "", links: Iterable[tuple[str, str]] = ()) -> str:
    anchors = "".join(f'<a href="{href}">{text}</a>' for href, text in links)
    tel = f'<p>Call <a href="tel:{phone}">{phone}</a></p>' if phone else ""
    return (f"<!doctype html><html lang=en><head><title>{title if title is not None else name}</title></head>"
            f"<body><h1>{name}</h1><p>{trade_words} in {city}</p>{tel}{extra}<nav>{anchors}</nav></body></html>")


PARKED_PAGE = ("<!doctype html><html><head><title>example domain</title></head><body>"
               "<p>This domain is for sale! Buy this domain today.</p></body></html>")
UNRELATED_PAGE = ("<!doctype html><html><head><title>Northwind Bakery</title></head><body><h1>Northwind Bakery</h1>"
                  "<p>Fresh bread daily. Call 212-555-0199.</p></body></html>")
