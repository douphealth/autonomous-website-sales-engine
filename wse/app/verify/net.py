"""SSRF-safe async HTTP and DNS for website verification.

What it guarantees:

* Only ``http``/``https`` on the default ports, no credentials in URLs (the engine's own rule,
  :meth:`wse.net.Fetcher._validate`).
* Every connection, including each redirect hop, is resolved by :class:`GuardedResolver` inside the
  connection pool's network backend and opened to one of the validated addresses: there is no second
  lookup between the check and the connect, so DNS rebinding cannot swap the address. A host whose
  answer contains any non-public address is refused (:func:`is_public_address`, the engine's
  :func:`wse.net.resolve_public` rule, made stricter for IPv6 forms that embed an IPv4 address).
* TLS verifies the certificate for the hostname (SNI), not for the IP.
* Redirects are capped and followed by hand; the body is read with a cap on decoded bytes (gzip
  bombs included); each request has a deadline and every fetch has a total deadline.
* Global concurrency: one semaphore bounds in-flight HTTP requests (``settings.http_concurrency``),
  another bounds DNS lookups (``settings.dns_concurrency``).
* Retries with exponential backoff and jitter (:func:`wse.app.queue.backoff_delay`) on timeouts,
  429, 5xx and transient DNS failures, up to ``settings.max_retries``.
* Outcomes are classified in three groups. *Definitive* failures are facts about the world that every
  visitor meets: NXDOMAIN, no address, connection refused, 404/410, an answer made only of
  non-public addresses. *Transient* ones may clear up: timeouts, SERVFAIL, 429, 5xx, connection
  resets and a TLS handshake the server closed. *Unverifiable* ones mean a server answered but this
  client could not or would not read it: certificate verification or other TLS failures (browsers
  fetch missing intermediates through AIA; OpenSSL does not), and the client's own policy refusals
  (non-default port, credentials or another scheme in a redirect, more than ``MAX_REDIRECTS`` hops,
  a DNS answer mixing public and private addresses). Only definitive failures may ever count as
  evidence that a site is broken.
* Cookies live for one :meth:`SafeHttpClient.fetch` (its redirect chain) and are never kept by the
  shared client, so nothing accumulates across sites.

Loopback is never reachable in production. Tests opt in through :class:`LoopbackTestHook`, which
only exists while pytest runs a test (``PYTEST_CURRENT_TEST``), allows loopback only for the
hostnames it names (never for IP literals) and can map ports 80/443 to a local test server.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import email.utils
import errno
import functools
import ipaddress
import logging
import os
import random
import ssl
import time
import zlib
from collections import OrderedDict
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from http.cookiejar import CookieJar, DefaultCookiePolicy
from types import MappingProxyType
from typing import Any, Protocol, cast, runtime_checkable
from urllib.parse import urljoin, urlsplit

import certifi
import httpcore
import httpx

from wse import config as legacy_config
from wse import net as legacy_net
from wse.app.queue import backoff_delay
from wse.app.settings import Settings, get_settings

log = logging.getLogger("wse.app.verify")

#: Sent with every verification request. Honest about what it is; no browser impersonation.
USER_AGENT = "Mozilla/5.0 (compatible; wse-campaign-app/1.0; +website-presence-check)"
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
MAX_REDIRECTS = legacy_net.MAX_REDIRECTS
#: The engine's page-size cap (``fetch.max_html_bytes`` in :data:`wse.config.DEFAULT_SETTINGS`).
DEFAULT_MAX_BYTES = int(cast(Mapping[str, Any], legacy_config.DEFAULT_SETTINGS["fetch"])["max_html_bytes"])
#: Cap on one backoff sleep between HTTP retries (seconds).
RETRY_SLEEP_CAP_S = 30.0
#: DNS answers (and negative answers) are reused for this long within one client.
DNS_CACHE_TTL_S = 300.0
DNS_CACHE_SIZE = 20_000


# --------------------------------------------------------------------------------------------- DNS


class DnsStatus(StrEnum):
    OK = "ok"
    NXDOMAIN = "nxdomain"   # the name does not exist (authoritative)
    NODATA = "nodata"       # the name exists but has no A/AAAA record
    BADNAME = "badname"     # not a valid DNS name
    SERVFAIL = "servfail"   # the authoritative chain failed: may recover
    TIMEOUT = "timeout"
    ERROR = "error"         # resolver-side problem (refused, unreachable, ...)


DEFINITIVE_DNS = frozenset({DnsStatus.OK, DnsStatus.NXDOMAIN, DnsStatus.NODATA, DnsStatus.BADNAME})
TRANSIENT_DNS = frozenset({DnsStatus.SERVFAIL, DnsStatus.TIMEOUT, DnsStatus.ERROR})


@dataclass(frozen=True, slots=True)
class DnsAnswer:
    status: DnsStatus
    addresses: tuple[str, ...] = ()

    @property
    def transient(self) -> bool:
        return self.status in TRANSIENT_DNS


@runtime_checkable
class Resolver(Protocol):
    """Anything that turns a hostname into a :class:`DnsAnswer` (tests use a fake)."""

    async def resolve(self, host: str) -> DnsAnswer: ...


def _ares_status(code: int) -> DnsStatus:
    from aiodns import error as ares

    if code == ares.ARES_ENOTFOUND:
        return DnsStatus.NXDOMAIN
    if code == ares.ARES_ENODATA:
        return DnsStatus.NODATA
    if code in (ares.ARES_EBADNAME, ares.ARES_EBADSTR):
        return DnsStatus.BADNAME
    if code == ares.ARES_ESERVFAIL:
        return DnsStatus.SERVFAIL
    if code == ares.ARES_ETIMEOUT:
        return DnsStatus.TIMEOUT
    return DnsStatus.ERROR


def combine_answers(a: DnsAnswer, aaaa: DnsAnswer) -> DnsAnswer:
    """Merge the A and AAAA answers for one name: any address wins, then NXDOMAIN, then NODATA."""
    addresses = a.addresses + aaaa.addresses
    if addresses:
        return DnsAnswer(DnsStatus.OK, addresses)
    statuses = (a.status, aaaa.status)
    if DnsStatus.NXDOMAIN in statuses:
        return DnsAnswer(DnsStatus.NXDOMAIN)
    if DnsStatus.BADNAME in statuses:
        return DnsAnswer(DnsStatus.BADNAME)
    if all(s in (DnsStatus.NODATA, DnsStatus.OK) for s in statuses):
        return DnsAnswer(DnsStatus.NODATA)
    return DnsAnswer(next(s for s in statuses if s in TRANSIENT_DNS))


class AiodnsResolver:
    """A/AAAA lookups through c-ares (aiodns 4, ``query_dns``), which keeps NXDOMAIN, NODATA and
    SERVFAIL apart. The c-ares channel is created lazily inside the running event loop.

    ``timeout_s`` is c-ares' per-try ceiling: recent c-ares shortens the first tries from measured
    server latency, so after a run of fast cached answers a slow upstream lookup can time out in well
    under a second. Four tries (each doubling) ride that out before a TIMEOUT is reported; the
    :class:`GuardedResolver` deadline and retries still bound the total.
    """

    def __init__(self, *, timeout_s: float = 2.0, tries: int = 4, nameservers: Sequence[str] | None = None) -> None:
        self._timeout_s = timeout_s
        self._tries = tries
        self._nameservers = list(nameservers) if nameservers else None
        self._resolver: Any = None

    def _channel(self) -> Any:
        if self._resolver is None:
            import aiodns

            self._resolver = aiodns.DNSResolver(nameservers=self._nameservers, timeout=self._timeout_s,
                                                tries=self._tries)
        return self._resolver

    async def _query(self, host: str, qtype: str) -> DnsAnswer:
        from aiodns.error import DNSError

        try:
            result = await self._channel().query_dns(host, qtype)
        except DNSError as exc:
            code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else -1
            return DnsAnswer(_ares_status(code))
        except (UnicodeError, ValueError):
            return DnsAnswer(DnsStatus.BADNAME)
        addresses: list[str] = []
        for record in getattr(result, "answer", ()):
            addr = getattr(getattr(record, "data", None), "addr", None)
            if isinstance(addr, str):
                addresses.append(addr)
        return DnsAnswer(DnsStatus.OK, tuple(addresses)) if addresses else DnsAnswer(DnsStatus.NODATA)

    async def resolve(self, host: str) -> DnsAnswer:
        a, aaaa = await asyncio.gather(self._query(host, "A"), self._query(host, "AAAA"))
        return combine_answers(a, aaaa)

    async def aclose(self) -> None:
        if self._resolver is not None:
            resolver, self._resolver = self._resolver, None
            await resolver.close()


def normalize_host(host: str) -> str:
    return host.strip().lower().rstrip(".")


class GuardedResolver:
    """The global DNS gate: a semaphore of ``dns_concurrency`` lookups, retries with backoff on
    transient answers, single-flight for concurrent lookups of one name, and a TTL cache."""

    def __init__(self, inner: Resolver, *, concurrency: int, max_retries: int = 3, backoff_base_s: float = 0.5,
                 timeout_s: float = 5.0, cache_ttl_s: float = DNS_CACHE_TTL_S, cache_size: int = DNS_CACHE_SIZE,
                 rng: random.Random | None = None,
                 sleep: Callable[[float], Awaitable[None]] | None = None) -> None:
        if concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        self.inner = inner
        self.concurrency = concurrency
        self.max_retries = max(0, max_retries)
        self.backoff_base_s = backoff_base_s
        self.timeout_s = timeout_s
        self.cache_ttl_s = cache_ttl_s
        self.cache_size = cache_size
        self._sem = asyncio.Semaphore(concurrency)
        self._cache: OrderedDict[str, tuple[float, DnsAnswer]] = OrderedDict()
        self._inflight: dict[str, asyncio.Future[DnsAnswer]] = {}
        self._rng = rng
        self._sleep = sleep or asyncio.sleep
        self.stats: dict[str, int] = {"lookups": 0, "cache_hits": 0, "retries": 0, "transient": 0,
                                      "in_flight": 0, "max_in_flight": 0}

    async def resolve(self, host: str) -> DnsAnswer:
        name = normalize_host(host)
        if not name:
            return DnsAnswer(DnsStatus.BADNAME)
        cached = self._cache.get(name)
        if cached is not None and cached[0] > time.monotonic():
            self._cache.move_to_end(name)
            self.stats["cache_hits"] += 1
            return cached[1]
        pending = self._inflight.get(name)
        if pending is not None:
            return await asyncio.shield(pending)
        future: asyncio.Future[DnsAnswer] = asyncio.get_running_loop().create_future()
        self._inflight[name] = future
        try:
            answer = await self._resolve_uncached(name)
        except Exception as exc:
            future.set_exception(exc)
            future.exception()  # mark retrieved: waiters re-raise it, nobody logs "never retrieved"
            raise
        except BaseException:
            # The owner was cancelled: waiters get a transient answer (never cached) and may retry.
            future.set_result(DnsAnswer(DnsStatus.ERROR))
            raise
        else:
            future.set_result(answer)
        finally:
            self._inflight.pop(name, None)
        if not answer.transient:
            self._cache[name] = (time.monotonic() + self.cache_ttl_s, answer)
            while len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)
        return answer

    async def _resolve_uncached(self, name: str) -> DnsAnswer:
        answer = DnsAnswer(DnsStatus.ERROR)
        for attempt in range(1, self.max_retries + 2):
            async with self._sem:
                self.stats["lookups"] += 1
                self.stats["in_flight"] += 1
                self.stats["max_in_flight"] = max(self.stats["max_in_flight"], self.stats["in_flight"])
                try:
                    async with asyncio.timeout(self.timeout_s):
                        answer = await self.inner.resolve(name)
                except TimeoutError:
                    answer = DnsAnswer(DnsStatus.TIMEOUT)
                finally:
                    self.stats["in_flight"] -= 1
            if not answer.transient:
                return answer
            self.stats["transient"] += 1
            if attempt > self.max_retries:
                break
            self.stats["retries"] += 1
            await self._sleep(backoff_delay(attempt, self.backoff_base_s, cap_s=5.0, rng=self._rng))
        return answer

    async def aclose(self) -> None:
        closer = getattr(self.inner, "aclose", None)
        if closer is not None:
            await closer()


# ------------------------------------------------------------------------------------ address policy


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _embedded_ipv4(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    """IPv4 addresses an IPv6 address carries (mapped, 6to4, Teredo, NAT64 well-known prefix)."""
    if not isinstance(ip, ipaddress.IPv6Address):
        return []
    out: list[ipaddress.IPv4Address] = []
    if ip.ipv4_mapped is not None:
        out.append(ip.ipv4_mapped)
    if ip.sixtofour is not None:
        out.append(ip.sixtofour)
    if ip.teredo is not None:
        out.extend(ip.teredo)
    if ip in _NAT64:
        out.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return out


def is_public_address(address: str) -> bool:
    """True for a globally routable unicast address.

    The rule is the engine's (:func:`wse.net.resolve_public`: ``is_global`` and not multicast, applied
    by calling it on the literal, which needs no lookup), plus a check of every IPv4 address an IPv6
    form embeds, so ``::ffff:127.0.0.1``, ``2002:7f00:1::`` and ``64:ff9b::a9fe:a9fe`` are refused.
    """
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0].strip("[]"))
    except ValueError:
        return False
    if any(not is_public_address(str(inner)) for inner in _embedded_ipv4(ip)):
        return False
    try:
        legacy_net.resolve_public(str(ip), 80)
    except legacy_net.FetchError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class LoopbackTestHook:
    """Test-only escape hatch: named hosts may resolve to loopback, and connect ports can be remapped
    (for example ``{80: server_port, 443: server_port}``). IP literals are never allowed, so a
    redirect to ``http://127.0.0.1/`` is still refused. Constructing it outside a running pytest test
    raises, so production code cannot enable it by accident."""

    hosts: frozenset[str]
    port_map: Mapping[int, int] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if "PYTEST_CURRENT_TEST" not in os.environ:
            raise RuntimeError("LoopbackTestHook is only available inside a pytest test")
        object.__setattr__(self, "hosts", frozenset(normalize_host(h) for h in self.hosts))
        object.__setattr__(self, "port_map", MappingProxyType(dict(self.port_map)))

    def allows(self, host: str, address: str) -> bool:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        return host in self.hosts and ip.is_loopback


def address_allowed(host: str, address: str, hook: LoopbackTestHook | None = None) -> bool:
    return is_public_address(address) or (hook is not None and hook.allows(normalize_host(host), address))


# ------------------------------------------------------------------------------- failures and codes


#: Failures that may clear up on retry. Never evidence that a site is missing.
TRANSIENT_ERRORS = frozenset({
    "timeout", "connect_timeout", "connect_error", "connection_reset", "read_error", "protocol_error",
    "deadline_exceeded", "dns_servfail", "dns_timeout", "dns_error", "tls_handshake_eof",
})
#: Failures that will repeat for every visitor: the URL cannot serve a page to anyone. Only these may
#: support a BROKEN claim.
DEFINITIVE_ERRORS = frozenset({
    "dns_nxdomain", "dns_nodata", "dns_badname",
    # Many small sites have no https listener at all, so a refused port is ordinary and permanent. It is still
    # not enough on its own: every absence claim also needs a completed web search (scoring.ABSENCE_CLAIMS).
    "connection_refused",
})
#: A server answered, but this client could not or would not read it (its TLS stack, or its own
#: policy). Browsers may well show the site, so these are never evidence of absence.
UNVERIFIABLE_ERRORS = frozenset({
    "tls_invalid_certificate", "tls_error", "nonstandard_port", "bad_url", "too_many_redirects",
    "blocked_mixed_address", "unsupported_encoding", "bad_encoding",
    # Regression: an answer with only private addresses (a Pi-hole or office DNS filter answering 0.0.0.0) counted
    # as a definitive failure, so the operator's own filter could make a listed site "broken". The site may well be
    # up for everyone else; the fetch stays refused (SSRF protection), it is just not evidence.
    "blocked_address",
})
#: Transient, but not retried inside one fetch: a server that closes the TLS handshake usually does
#: so every time (no certificate for the name), and the probe moves on to plain http at once. The
#: lead-level retry gives it another chance later.
NOT_RETRIED_ERRORS = frozenset({"tls_handshake_eof"})
#: A host that did not answer in time (see ``fetch(retry_timeouts=False)``).
TIMEOUT_ERRORS = frozenset({"timeout", "connect_timeout"})
_DNS_CODES = {
    DnsStatus.NXDOMAIN: "dns_nxdomain", DnsStatus.NODATA: "dns_nodata", DnsStatus.BADNAME: "dns_badname",
    DnsStatus.SERVFAIL: "dns_servfail", DnsStatus.TIMEOUT: "dns_timeout", DnsStatus.ERROR: "dns_error",
}


class NetFailure(Exception):
    """A classified network failure (``code`` is one of the error codes above)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code

    @property
    def transient(self) -> bool:
        return self.code in TRANSIENT_ERRORS


class _ConnectRefusal(httpcore.ConnectError):
    """Raised by the guarded backend; carries the classified code through httpcore."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _exception_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)


_TLS_EOF = (ssl.SSLEOFError, ssl.SSLZeroReturnError, ssl.SSLSyscallError)
#: anyio's names for "the peer went away" (raised from the SSL error during a handshake).
_ANYIO_EOF = frozenset({"EndOfStream", "BrokenResourceError"})


def classify_connect_error(exc: BaseException) -> str:
    """Code for a failed connect or TLS handshake, from the whole exception chain.

    * certificate verification failed -> ``tls_invalid_certificate`` (unverifiable: a server exists)
    * the server closed or reset the handshake -> ``tls_handshake_eof`` (transient: overload,
      connection limits, a WAF, or no certificate for the name)
    * a reset or aborted connection -> ``connection_reset`` (transient)
    * any other TLS failure (protocol version, no shared cipher, plain HTTP on 443) -> ``tls_error``
      (unverifiable)
    """
    chain = list(_exception_chain(exc))
    if any(isinstance(e, ssl.SSLCertVerificationError) for e in chain):
        return "tls_invalid_certificate"
    if any(isinstance(e, _TLS_EOF) or (type(e).__module__.startswith("anyio") and type(e).__name__ in _ANYIO_EOF)
           for e in chain):
        return "tls_handshake_eof"
    if any(isinstance(e, (ConnectionResetError, ConnectionAbortedError))
           or (isinstance(e, OSError) and e.errno in (errno.ECONNRESET, errno.ECONNABORTED, 10053, 10054))
           for e in chain):
        return "connection_reset"
    if any(isinstance(e, ssl.SSLError) for e in chain):
        return "tls_error"
    if any(isinstance(e, ConnectionRefusedError)
           or (isinstance(e, OSError) and e.errno in (errno.ECONNREFUSED, 10061)) for e in chain):
        return "connection_refused"
    if any(isinstance(e, TimeoutError) for e in chain):
        return "connect_timeout"
    return "connect_error"


def to_net_failure(exc: BaseException) -> NetFailure:
    if isinstance(exc, NetFailure):
        return exc
    if isinstance(exc, _ConnectRefusal):
        return NetFailure(exc.code)
    if isinstance(exc, httpcore.ConnectTimeout):
        return NetFailure("connect_timeout")
    if isinstance(exc, httpcore.ConnectError):
        return NetFailure(classify_connect_error(exc))
    if isinstance(exc, httpcore.TimeoutException):
        return NetFailure("timeout")
    if isinstance(exc, httpcore.UnsupportedProtocol):
        return NetFailure("bad_url")
    if isinstance(exc, httpcore.ProtocolError):
        return NetFailure("protocol_error")
    return NetFailure("read_error")


_HTTPCORE_FAILURES = (httpcore.TimeoutException, httpcore.NetworkError, httpcore.ProtocolError,
                      httpcore.UnsupportedProtocol)


# ------------------------------------------------------------------------- guarded httpcore plumbing


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    """Resolves every connection itself and connects only to validated addresses."""

    def __init__(self, resolver: GuardedResolver, hook: LoopbackTestHook | None,
                 inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._resolver = resolver
        self._hook = hook
        self._inner = inner or httpcore.AnyIOBackend()

    async def _addresses(self, host: str) -> list[str]:
        name = normalize_host(host)
        try:
            literal: str | None = str(ipaddress.ip_address(name.strip("[]")))
        except ValueError:
            literal = None
        if literal is not None:
            addresses: Sequence[str] = (literal,)
        else:
            answer = await self._resolver.resolve(name)
            if answer.status is not DnsStatus.OK:
                raise _ConnectRefusal(_DNS_CODES.get(answer.status, "dns_error"))
            addresses = answer.addresses
        # Refuse mixed answers, as the engine does: one private address poisons the name. Only an answer
        # with no public address at all is definitive (nobody on the internet can reach it); a mixed
        # answer is this client's policy, and browsers may still connect to the public address.
        allowed = [a for a in addresses if address_allowed(name, a, self._hook)]
        if not allowed:
            raise _ConnectRefusal("blocked_address")
        if len(allowed) != len(addresses):
            raise _ConnectRefusal("blocked_mixed_address")
        v4 = [a for a in addresses if ipaddress.ip_address(a).version == 4]
        v6 = [a for a in addresses if ipaddress.ip_address(a).version == 6]
        return (v4 + v6)[:2]

    # The ``timeout`` parameters below are httpcore's AsyncNetworkBackend interface, not our choice.
    async def connect_tcp(self, host: str, port: int, timeout: float | None = None,  # noqa: ASYNC109
                          local_address: str | None = None,
                          socket_options: Iterable[Any] | None = None) -> httpcore.AsyncNetworkStream:
        addresses = await self._addresses(host)
        target_port = self._hook.port_map.get(port, port) if self._hook is not None else port
        last: httpcore.ConnectError | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(address, target_port, timeout=timeout,
                                                      local_address=local_address, socket_options=socket_options)
            except httpcore.ConnectTimeout:
                raise
            except httpcore.ConnectError as exc:
                last = exc
        assert last is not None  # noqa: S101 - addresses is never empty here
        raise _ConnectRefusal(classify_connect_error(last)) from last

    async def connect_unix_socket(self, path: str, timeout: float | None = None,  # noqa: ASYNC109
                                  socket_options: Iterable[Any] | None = None) -> httpcore.AsyncNetworkStream:
        raise _ConnectRefusal("blocked_address")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _ResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream: AsyncIterable[bytes]) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async for chunk in self._stream:
                yield chunk
        except _HTTPCORE_FAILURES as exc:
            raise to_net_failure(exc) from exc

    async def aclose(self) -> None:
        closer = getattr(self._stream, "aclose", None)
        if closer is not None:
            await closer()


class _GuardedTransport(httpx.AsyncBaseTransport):
    """httpx transport over an httpcore pool that uses :class:`_GuardedBackend` (no proxies, no env)."""

    def __init__(self, backend: httpcore.AsyncNetworkBackend, *, ssl_context: ssl.SSLContext, max_connections: int,
                 max_keepalive: int) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context, max_connections=max_connections, max_keepalive_connections=max_keepalive,
            keepalive_expiry=5.0, http1=True, http2=False, retries=0, network_backend=backend)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not isinstance(request.stream, AsyncIterable):
            raise TypeError("an async request stream is required")
        core_request = httpcore.Request(
            method=request.method,
            url=httpcore.URL(scheme=request.url.raw_scheme, host=request.url.raw_host, port=request.url.port,
                             target=request.url.raw_path),
            headers=request.headers.raw, content=request.stream, extensions=request.extensions)
        try:
            response = await self._pool.handle_async_request(core_request)
        except _HTTPCORE_FAILURES as exc:
            raise to_net_failure(exc) from exc
        if not isinstance(response.stream, AsyncIterable):
            raise TypeError("an async response stream is required")
        return httpx.Response(status_code=response.status, headers=response.headers,
                              stream=_ResponseStream(response.stream), extensions=response.extensions)

    async def aclose(self) -> None:
        await self._pool.aclose()


# ------------------------------------------------------------------------------------ log redaction


_REDACT: contextvars.ContextVar[bool] = contextvars.ContextVar("wse_verify_redact", default=False)


class _RedactRequestLog(logging.Filter):
    """httpx logs every request URL at INFO and httpcore logs every connect (with the host name) at
    DEBUG. URLs and hosts fetched by the verifier name real businesses, so inside verifier calls the
    record keeps only an aggregate-safe message."""

    def filter(self, record: logging.LogRecord) -> bool:
        if _REDACT.get():
            record.msg = f"verifier {record.name} event (URL and host redacted)"
            record.args = ()
        return True


_FILTER = _RedactRequestLog()
#: A logger's filters only see records logged on that exact logger, so every httpcore module logger
#: (``logging.getLogger(...)`` in httpcore's ``_async``/``_sync`` modules) is named here.
REDACTED_LOGGERS = ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2", "httpcore.proxy",
                    "httpcore.socks")


def install_log_redaction() -> None:
    for name in REDACTED_LOGGERS:
        logger = logging.getLogger(name)
        if _FILTER not in logger.filters:
            logger.addFilter(_FILTER)


@contextlib.contextmanager
def redacted_logs() -> Iterator[None]:
    install_log_redaction()
    token = _REDACT.set(True)
    try:
        yield
    finally:
        _REDACT.reset(token)


# --------------------------------------------------------------------------------------- body read


class _BoundedDecoder:
    """Decodes ``Content-Encoding`` incrementally and never produces more than ``limit + 1`` bytes."""

    def __init__(self, encoding: str, limit: int) -> None:
        self.encoding = encoding
        self.limit = limit
        self._produced = 0
        self._deflate_fallback = False
        self._z: Any = None
        if encoding in ("gzip", "x-gzip"):
            self._z = zlib.decompressobj(16 + zlib.MAX_WBITS)
        elif encoding == "deflate":
            self._z = zlib.decompressobj(zlib.MAX_WBITS)
        elif encoding not in ("", "identity"):
            raise NetFailure("unsupported_encoding")

    @property
    def full(self) -> bool:
        return self._produced > self.limit

    def feed(self, chunk: bytes) -> bytes:
        room = self.limit + 1 - self._produced
        if room <= 0:
            return b""
        out: bytes
        if self._z is None:
            out = chunk[:room]
        else:
            try:
                out = self._z.decompress(chunk, room)
            except zlib.error:
                if self.encoding != "deflate" or self._deflate_fallback or self._produced:
                    raise NetFailure("bad_encoding") from None
                # Some servers send raw deflate without the zlib header.
                self._deflate_fallback = True
                self._z = zlib.decompressobj(-zlib.MAX_WBITS)
                try:
                    out = self._z.decompress(chunk, room)
                except zlib.error:
                    raise NetFailure("bad_encoding") from None
            if self._z.unconsumed_tail:
                self._produced = self.limit + 1  # more output pending than allowed: over the cap
                return out
        self._produced += len(out)
        return out


async def _read_limited(response: httpx.Response, limit: int) -> tuple[bytes, bool]:
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    decoder = _BoundedDecoder(encoding, limit)
    raw_cap = 4 * limit + 65536
    raw_seen = 0
    parts: list[bytes] = []
    async for chunk in response.aiter_raw():
        raw_seen += len(chunk)
        parts.append(decoder.feed(chunk))
        if decoder.full or raw_seen > raw_cap:
            body = b"".join(parts)
            return body[:limit], True
    body = b"".join(parts)
    return body[:limit], len(body) > limit


# ---------------------------------------------------------------------------------------- results


class FetchClass(StrEnum):
    LIVE = "live"                    # 2xx HTML page
    REDIRECT_STOPPED = "redirect"    # redirect target not followed (``stop_redirect`` said so)
    UNVERIFIABLE = "unverifiable"    # a server answered, but no readable page: 401/403/other 4xx, non-HTML,
    #                                  TLS verification/protocol failure, or a policy refusal (UNVERIFIABLE_ERRORS)
    TRANSIENT = "transient"          # may clear up: timeouts, 429, 5xx, SERVFAIL, resets, closed TLS handshakes
    FAILED = "failed"                # definitive: NXDOMAIN/NODATA, refused, 404/410, only non-public addresses


@dataclass(slots=True)
class FetchResult:
    url: str
    final_url: str = ""
    status: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    truncated: bool = False
    error: str = ""
    redirects: list[str] = field(default_factory=list)
    #: Redirect target that was not followed because ``stop_redirect`` returned True.
    location: str = ""
    attempts: int = 0
    elapsed_ms: int = 0

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and not self.error

    def _legacy(self) -> legacy_net.Response:
        return legacy_net.Response(url=self.url, status=self.status, final_url=self.final_url,
                                   headers=self.headers, body=self.body)

    @property
    def is_html(self) -> bool:
        return bool(self._legacy().is_html)

    def text(self) -> str:
        return str(self._legacy().text())

    @property
    def fetch_class(self) -> FetchClass:
        if self.location:
            return FetchClass.REDIRECT_STOPPED
        if self.error:
            if self.error in TRANSIENT_ERRORS:
                return FetchClass.TRANSIENT
            if self.error in DEFINITIVE_ERRORS:
                return FetchClass.FAILED
            return FetchClass.UNVERIFIABLE
        if 200 <= self.status < 300:
            return FetchClass.LIVE if self.is_html else FetchClass.UNVERIFIABLE
        if self.status in (404, 410):
            return FetchClass.FAILED
        if self.status == 429 or self.status >= 500:
            return FetchClass.TRANSIENT
        return FetchClass.UNVERIFIABLE

    @property
    def transient(self) -> bool:
        return self.fetch_class is FetchClass.TRANSIENT

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {"url": self.url, "status": self.status, "class": self.fetch_class.value,
                               "attempts": self.attempts, "ms": self.elapsed_ms}
        if self.error:
            out["error"] = self.error
        if self.final_url and self.final_url != self.url:
            out["final_url"] = self.final_url
        if self.redirects:
            out["redirects"] = len(self.redirects)
        if self.location:
            out["location"] = self.location
        if self.truncated:
            out["truncated"] = True
        return out


def _retry_after_s(headers: Mapping[str, str], now: float | None = None) -> float:
    raw = headers.get("retry-after", "").strip()
    if not raw:
        return 0.0
    if raw.isdigit():
        return float(raw)
    try:
        when = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return 0.0
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, when.timestamp() - (now if now is not None else datetime.now(UTC).timestamp()))


def validate_url(url: str) -> str:
    """Empty string when ``url`` may be fetched; else the error code (the engine's own URL rule)."""
    try:
        legacy_net.Fetcher._validate(url)
    except legacy_net.FetchError as exc:
        return str(exc.code)
    return ""


@dataclass(slots=True)
class _Attempt:
    status: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    truncated: bool = False
    error: str = ""

    @property
    def retryable(self) -> bool:
        if self.error in NOT_RETRIED_ERRORS:
            return False
        return self.error in TRANSIENT_ERRORS or self.status == 429 or self.status >= 500


# ----------------------------------------------------------------------------------------- client


@functools.lru_cache(maxsize=1)
def _ssl_context() -> ssl.SSLContext:
    """One verifying TLS context per process (loading the CA bundle is the slow part)."""
    return ssl.create_default_context(cafile=certifi.where())


def _cookie_free_jar() -> CookieJar:
    """The shared client's own jar: its policy accepts no cookie, so nothing is kept between fetches
    (each fetch carries its own short-lived jar instead). Passed as a ``CookieJar``, which httpx uses
    as is; an ``httpx.Cookies`` would be copied into a default jar and lose the policy."""
    return CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))


class SafeHttpClient:
    """SSRF-safe async GET client for untrusted URLs. One instance holds the global HTTP semaphore and
    the DNS gate; share it between concurrent verifications (see :func:`wse.app.verify.service.shared`)."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        resolver: Resolver | None = None,
        concurrency: int | None = None,
        timeout_s: float | None = None,
        total_timeout_s: float | None = None,
        max_retries: int | None = None,
        backoff_base_s: float | None = None,
        max_redirects: int = MAX_REDIRECTS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        user_agent: str = USER_AGENT,
        test_hook: LoopbackTestHook | None = None,
        network_backend: httpcore.AsyncNetworkBackend | None = None,
        rng: random.Random | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        s = settings or get_settings()
        self.concurrency = concurrency or s.http_concurrency
        self.timeout_s = timeout_s or s.http_timeout_s
        self.total_timeout_s = total_timeout_s or max(10.0, 3 * self.timeout_s)
        self.max_retries = s.max_retries if max_retries is None else max(0, max_retries)
        self.backoff_base_s = s.backoff_base_s if backoff_base_s is None else backoff_base_s
        self.max_redirects = max_redirects
        self.max_bytes = max_bytes
        self._rng = rng
        self._sleep = sleep or asyncio.sleep
        if isinstance(resolver, GuardedResolver):
            self.resolver = resolver
        else:
            dns_timeout = min(5.0, max(1.0, self.timeout_s / 2))
            self.resolver = GuardedResolver(
                resolver or AiodnsResolver(timeout_s=dns_timeout / 2, tries=4), concurrency=s.dns_concurrency,
                max_retries=self.max_retries, backoff_base_s=self.backoff_base_s, timeout_s=dns_timeout,
                rng=rng, sleep=sleep)
        self.test_hook = test_hook
        backend = _GuardedBackend(self.resolver, test_hook, network_backend)
        transport = _GuardedTransport(backend, ssl_context=_ssl_context(), max_connections=self.concurrency * 2,
                                      max_keepalive=min(self.concurrency, 16))
        self._client = httpx.AsyncClient(
            transport=transport, timeout=httpx.Timeout(self.timeout_s), follow_redirects=False, trust_env=False,
            cookies=_cookie_free_jar(), headers={"User-Agent": user_agent,
                     "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8,*/*;q=0.5",
                     "Accept-Encoding": "gzip, deflate", "Accept-Language": "en-US,en;q=0.8"})
        self._sem = asyncio.Semaphore(self.concurrency)
        self.stats: dict[str, int] = {"requests": 0, "retries": 0, "errors": 0, "bytes": 0, "in_flight": 0,
                                      "max_in_flight": 0}
        install_log_redaction()

    async def __aenter__(self) -> SafeHttpClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch(self, url: str, *, max_bytes: int | None = None,
                    stop_redirect: Callable[[str], bool] | None = None, retry_timeouts: bool = True) -> FetchResult:
        """GET ``url`` following up to ``max_redirects`` validated redirects.

        Never raises for network problems: the result carries ``error`` (a code from
        :data:`TRANSIENT_ERRORS`, :data:`DEFINITIVE_ERRORS` or :data:`UNVERIFIABLE_ERRORS`) or the
        final ``status``. When ``stop_redirect(next_url)`` is true the redirect is not followed and
        ``location`` is set. Cookies set along the redirect chain are sent back within this fetch only
        (cookie-check redirects work as on a first browser visit) and dropped afterwards.

        ``retry_timeouts=False``: a request that got no answer in ``timeout_s`` is not repeated within this fetch.
        Repeating it at once tripled the wait for a dead host and told nothing new; the caller tries another
        address or comes back minutes later. Quick failures (5xx, 429, resets) are still retried.
        """
        limit = max_bytes or self.max_bytes
        started = time.monotonic()
        deadline = started + self.total_timeout_s
        result = FetchResult(url=url, final_url=url)
        current = url
        jar = httpx.Cookies()
        with redacted_logs():
            for _hop in range(self.max_redirects + 1):
                code = validate_url(current)
                if code:
                    result.error = code
                    break
                attempt = await self._attempt_with_retries(current, limit, deadline, result, jar, retry_timeouts)
                result.final_url = current
                location = attempt.headers.get("location", "")
                if not attempt.error and attempt.status in REDIRECT_STATUSES and location:
                    target = urljoin(current, location.strip())
                    if stop_redirect is not None and stop_redirect(target):
                        result.status, result.headers, result.location = attempt.status, attempt.headers, target
                        break
                    result.redirects.append(current)
                    current = target
                    continue
                result.status, result.headers, result.error = attempt.status, attempt.headers, attempt.error
                result.body, result.truncated = attempt.body, attempt.truncated
                break
            else:
                result.error = "too_many_redirects"
                result.final_url = current
        result.elapsed_ms = int((time.monotonic() - started) * 1000)
        self.stats["errors" if result.error else "requests"] += 1
        self.stats["bytes"] += len(result.body)
        return result

    async def _attempt_with_retries(self, url: str, limit: int, deadline: float, result: FetchResult,
                                    jar: httpx.Cookies, retry_timeouts: bool = True) -> _Attempt:
        attempt = _Attempt(error="deadline_exceeded")
        for number in range(1, self.max_retries + 2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _Attempt(error="deadline_exceeded") if number == 1 else attempt
            result.attempts += 1
            async with self._sem:
                self.stats["in_flight"] += 1
                self.stats["max_in_flight"] = max(self.stats["max_in_flight"], self.stats["in_flight"])
                try:
                    async with asyncio.timeout(min(self.timeout_s, remaining)):
                        attempt = await self._single(url, limit, jar)
                except TimeoutError:
                    attempt = _Attempt(error="timeout")
                finally:
                    self.stats["in_flight"] -= 1
            if not attempt.retryable or number > self.max_retries:
                return attempt
            if not retry_timeouts and attempt.error in TIMEOUT_ERRORS:
                return attempt
            delay = backoff_delay(number, self.backoff_base_s, cap_s=RETRY_SLEEP_CAP_S, rng=self._rng)
            if attempt.status in (429, 503):
                delay = max(delay, min(_retry_after_s(attempt.headers), RETRY_SLEEP_CAP_S))
            if time.monotonic() + delay >= deadline:
                return attempt
            self.stats["retries"] += 1
            await self._sleep(delay)
        return attempt

    async def _single(self, url: str, limit: int, jar: httpx.Cookies) -> _Attempt:
        try:
            request = self._client.build_request("GET", url)
        except (httpx.InvalidURL, httpx.UnsupportedProtocol):
            return _Attempt(error="bad_url")
        jar.set_cookie_header(request)
        try:
            response = await self._client.send(request, stream=True)
        except NetFailure as exc:
            return _Attempt(error=exc.code)
        except (httpx.InvalidURL, httpx.UnsupportedProtocol):
            return _Attempt(error="bad_url")
        except httpx.TimeoutException:
            return _Attempt(error="timeout")
        except httpx.HTTPError:
            return _Attempt(error="connect_error")
        with contextlib.suppress(Exception):  # a malformed Set-Cookie never fails the fetch
            jar.extract_cookies(response)
        headers = {k.lower(): v for k, v in response.headers.items()}
        try:
            if response.status_code in REDIRECT_STATUSES:
                return _Attempt(status=response.status_code, headers=headers)
            body, truncated = await _read_limited(response, limit)
            return _Attempt(status=response.status_code, headers=headers, body=body, truncated=truncated)
        except NetFailure as exc:
            code = "timeout" if exc.code == "connect_timeout" else exc.code
            return _Attempt(status=response.status_code, headers=headers, error=code)
        except httpx.HTTPError:
            return _Attempt(status=response.status_code, headers=headers, error="read_error")
        finally:
            await response.aclose()


def hostname(url: str) -> str:
    try:
        return normalize_host(urlsplit(url).hostname or "")
    except ValueError:
        return ""


__all__ = [
    "DEFINITIVE_DNS", "DEFINITIVE_ERRORS", "NOT_RETRIED_ERRORS", "REDACTED_LOGGERS", "TRANSIENT_DNS",
    "TRANSIENT_ERRORS", "UNVERIFIABLE_ERRORS", "AiodnsResolver", "DnsAnswer", "DnsStatus", "FetchClass",
    "FetchResult", "GuardedResolver", "LoopbackTestHook", "NetFailure", "Resolver", "SafeHttpClient",
    "TIMEOUT_ERRORS",
    "address_allowed", "classify_connect_error", "combine_answers", "hostname", "install_log_redaction",
    "is_public_address", "normalize_host", "redacted_logs", "to_net_failure", "validate_url",
]
