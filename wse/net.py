"""Safe, polite HTTP fetcher.

* Only http/https on default ports, no credentials in URLs.
* Every hostname (including each redirect hop) must resolve exclusively to
  public addresses; the socket connects to the validated IP (no second lookup)
  while TLS verifies the certificate for the hostname.
* RFC 9309 robots.txt: 4xx = unrestricted, 5xx/unreachable = full disallow,
  crawl-delay honored (hosts asking for > 30 s are skipped).
* Bounded redirects, bounded (decompressed) body size, per-host interval,
  one retry on transient network errors, response cache with status TTLs,
  per-call latency/bytes accounting into the store.
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import sqlite3
import ssl
import threading
import time
import zlib
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import urljoin, urlsplit

from . import config
from .robots import RobotsPolicy

REDIRECTS = {301, 302, 303, 307, 308}
MAX_REDIRECTS = 5
TOTAL_DEADLINE_S = 20  # per request, including slow-trickle bodies (enforced by a socket watchdog)
GET_BUDGET_S = 90      # whole get(): robots, every redirect hop, retries and polite waits


@dataclass
class Response:
    url: str
    status: int = 0
    final_url: str = ""
    headers: dict = field(default_factory=dict)
    body: bytes = b""
    elapsed_ms: int = 0          # server time of the final request (excludes robots and politeness waits)
    total_ms: int = 0            # wall time including robots checks, waits and redirects
    redirects: list = field(default_factory=list)
    error: str = ""
    truncated: bool = False
    from_cache: bool = False

    @property
    def ok(self) -> bool:
        return self.status == 200 and not self.error

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "").lower()

    @property
    def is_html(self) -> bool:
        ct = self.content_type
        return "html" in ct or (not ct and self.body.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")))

    def text(self) -> str:
        charset = "utf-8"
        ct = self.content_type
        if "charset=" in ct:
            charset = ct.split("charset=", 1)[1].split(";")[0].strip().strip('"') or "utf-8"
        try:
            return self.body.decode(charset, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


CACHE_SCHEMA = """CREATE TABLE IF NOT EXISTS fetch_cache(
    url TEXT PRIMARY KEY, fetched_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
    status INTEGER, final_url TEXT, content_type TEXT, body BLOB, headers TEXT, error TEXT,
    elapsed_ms INTEGER, redirects TEXT)"""


class FetchError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class CircuitBreaker:
    """Opens after ``threshold`` consecutive failures; half-opens after ``cooldown_s``."""

    def __init__(self, threshold: int = 5, cooldown_s: float = 300):
        self.threshold, self.cooldown_s = threshold, cooldown_s
        self.failures = 0
        self.opened_at = 0.0
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.failures < self.threshold:
                return True
            return time.monotonic() - self.opened_at >= self.cooldown_s

    def success(self) -> None:
        with self.lock:
            self.failures = 0

    def failure(self) -> None:
        with self.lock:
            self.failures += 1
            if self.failures >= self.threshold:
                self.opened_at = time.monotonic()

    @property
    def open(self) -> bool:
        return not self.allow()


def resolve_public(host: str, port: int) -> str:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        raise FetchError("dns_error") from None
    addrs = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global or ip.is_multicast:
            raise FetchError("non_public_address")  # rebinding/SSRF defense: refuse mixed answers
        addrs.append(ip)
    if not addrs:
        raise FetchError("dns_error")
    v4 = [a for a in addrs if a.version == 4]
    return str((v4 or addrs)[0])


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host: str, ip: str, port: int, timeout: float):
        super().__init__(host, port=port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self) -> None:
        raw = socket.create_connection((self._ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host: str, ip: str, port: int, timeout: float):
        super().__init__(host, port=port, timeout=timeout)
        self._ip = ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


def _read_body(resp: http.client.HTTPResponse, limit: int, deadline: float | None = None) -> tuple[bytes, bool]:
    encoding = (resp.getheader("Content-Encoding") or "identity").lower().strip()
    cap = limit + 1 if encoding == "identity" else min(limit, 4_000_000) + 1
    chunks, size = [], 0
    while size < cap:
        chunk = resp.read(min(65536, cap - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
        if deadline is not None and time.monotonic() > deadline:
            raise FetchError("timeout")
    raw = b"".join(chunks)
    if encoding in ("gzip", "x-gzip", "deflate"):
        wbits = 16 + zlib.MAX_WBITS if "gzip" in encoding else zlib.MAX_WBITS
        try:
            d = zlib.decompressobj(wbits)
            body = d.decompress(raw, limit + 1)
        except zlib.error:
            try:
                body = zlib.decompressobj(-zlib.MAX_WBITS).decompress(raw, limit + 1)
            except zlib.error:
                raise FetchError("bad_encoding") from None
    elif encoding in ("identity", ""):
        body = raw
    else:
        raise FetchError("unsupported_encoding")
    truncated = len(body) > limit
    return body[:limit], truncated


class Fetcher:
    def __init__(self, store=None, *, timeout: float | None = None, max_bytes: int | None = None,
                 per_host_interval: float | None = None, cache_ttl_s: int = 7 * 86400,
                 transport: Callable[..., Response] | None = None, user_agent: str = config.USER_AGENT):
        fetch_cfg = config.settings()["fetch"]
        self.store = store
        self.timeout = timeout or fetch_cfg["timeout_s"]
        self.max_bytes = max_bytes or fetch_cfg["max_html_bytes"]
        self.interval = per_host_interval if per_host_interval is not None else fetch_cfg["per_host_interval_s"]
        self.cache_ttl_s = cache_ttl_s
        self.user_agent = user_agent
        self.transport = transport or self._transport
        self._host_lock = threading.Lock()
        self._host_next: dict[str, float] = {}
        self._host_delay: dict[str, float] = {}
        self._robots: dict[str, RobotsPolicy | str | bool | None] = {}
        self._budget = threading.local()
        self._robots_lock = threading.Lock()
        self.stats = {"requests": 0, "cache_hits": 0, "robots_blocked": 0, "errors": 0, "bytes": 0}
        self._stats_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._cache = self._open_cache() if store is not None else None

    def _open_cache(self) -> sqlite3.Connection:
        """Page cache lives in its own SQLite file so large bodies never contend
        with the evidence store's writers."""
        if getattr(self.store, "path", None) is None:
            con = sqlite3.connect(":memory:", check_same_thread=False)
        else:
            from .privacy import private_file
            path = private_file(self.store.path.with_name("cache.sqlite3"))
            con = sqlite3.connect(path, timeout=30, check_same_thread=False)
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=OFF")
        con.row_factory = sqlite3.Row
        con.execute(CACHE_SCHEMA)
        return con

    # ------------------------------------------------------------------ public
    def get(self, url: str, *, max_bytes: int | None = None, use_cache: bool = True,
            check_robots: bool = True) -> Response:
        limit = max_bytes or self.max_bytes
        if use_cache:
            cached = self._cache_get(url)
            if cached and cached.truncated and limit > len(cached.body):
                cached = None  # stored at a smaller size limit: refetch rather than return a partial page
            if cached:
                self._bump("cache_hits")
                return cached
        response = Response(url=url)
        chain: list[str] = []
        current = url
        start = time.monotonic()
        outer = getattr(self._budget, "deadline", None)
        self._budget.deadline = min(outer or float("inf"), start + GET_BUDGET_S)
        try:
            for _ in range(MAX_REDIRECTS + 1):
                parts = self._validate(current)
                if check_robots:
                    self.check_robots(current)
                status, headers, body, truncated, server_ms = self._attempt(parts, current, limit)
                if status in REDIRECTS and headers.get("location"):
                    chain.append(current)
                    current = urljoin(current, headers["location"])
                    continue
                response.elapsed_ms = server_ms
                response.status, response.headers, response.body = status, headers, body
                response.truncated, response.final_url = truncated, current
                break
            else:
                raise FetchError("too_many_redirects")
        except FetchError as exc:
            response.error = exc.code
            response.final_url = current
        finally:
            self._budget.deadline = outer
        response.redirects = chain
        response.total_ms = int((time.monotonic() - start) * 1000)
        self._bump("errors" if response.error else "requests")
        self._bump("bytes", len(response.body))
        if self.store is not None:
            self.store.record_call("web", "GET", response.error or str(response.status),
                                   latency_ms=response.elapsed_ms or response.total_ms, nbytes=len(response.body))
        if use_cache and response.error != "robots_disallowed":
            self._cache_put(url, response)
        return response

    def allowed(self, url: str) -> bool:
        try:
            self.check_robots(url)
            return True
        except FetchError:
            return False

    def check_robots(self, url: str) -> None:
        """Raise FetchError('robots_disallowed') for an explicit disallow, or the
        underlying network code when robots.txt itself is unreachable (RFC 9309:
        unreachable robots means complete disallow, so the page is not fetched)."""
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.hostname}"
        with self._robots_lock:
            known = origin in self._robots
            parser = self._robots.get(origin)
        if not known:
            parser = self._load_robots(origin)
            with self._robots_lock:
                self._robots[origin] = parser
        if parser is True:
            return
        if isinstance(parser, str):
            raise FetchError(parser)
        if parser is None or parser is False or not parser.can_fetch(url):
            self._bump("robots_blocked")
            raise FetchError("robots_disallowed")

    # ---------------------------------------------------------------- internals
    def _bump(self, key: str, amount: int = 1) -> None:
        with self._stats_lock:
            self.stats[key] += amount

    @staticmethod
    def _validate(url: str):
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            raise FetchError("bad_url") from None
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise FetchError("bad_url")
        if port not in (None, 80, 443):
            raise FetchError("nonstandard_port")
        return parts

    def _load_robots(self, origin: str):
        robots_url = origin + "/robots.txt"
        resp = Response(url=robots_url)
        current = robots_url
        try:
            for _ in range(MAX_REDIRECTS + 1):
                parts = self._validate(current)
                status, headers, body, _, _ = self._attempt(parts, current, 512_000)
                if status in REDIRECTS and headers.get("location"):
                    current = urljoin(current, headers["location"])
                    continue
                resp.status, resp.body, resp.headers = status, body, headers
                break
        except FetchError as exc:
            resp.error = exc.code
        if resp.error:
            # DNS/TLS/address failures would fail the page fetch identically: surface
            # that code. Timeouts/resets: robots undefined -> complete disallow.
            if resp.error in ("dns_error", "non_public_address", "tls_invalid_certificate", "tls_error",
                              "bad_url", "nonstandard_port"):
                return resp.error
            return "robots_unreachable"
        if 400 <= resp.status < 500 and resp.status != 429:
            return True
        if resp.status != 200:
            return "robots_unreachable"
        parser = RobotsPolicy(resp.text(), self.user_agent.split("/")[0])
        delay = parser.crawl_delay()
        if delay:
            try:
                delay = float(delay)
            except (TypeError, ValueError):
                delay = 0
            if delay > 30:
                return False
            host = urlsplit(origin).hostname or ""
            with self._host_lock:
                self._host_delay[host] = max(self.interval, delay)
        return parser

    def _wait_for_host(self, host: str) -> None:
        while True:
            with self._host_lock:
                now = time.monotonic()
                ready = self._host_next.get(host, 0.0)
                if now >= ready:
                    self._host_next[host] = now + self._host_delay.get(host, self.interval)
                    return
                wait = ready - now
            time.sleep(min(wait, 5))

    def _attempt(self, parts, url: str, limit: int):
        last: FetchError | None = None
        for attempt in range(2):
            try:
                self._wait_for_host(parts.hostname)
                started = time.monotonic()
                result = self.transport(parts, url, limit)
                return (*result, int((time.monotonic() - started) * 1000))
            except FetchError as exc:
                last = exc
                if exc.code != "connection_error" or attempt:  # timeouts are not retried
                    raise
                time.sleep(1.5)
        raise last or FetchError("connection_error")

    def _transport(self, parts, url: str, limit: int):
        try:
            host = parts.hostname.encode("idna").decode("ascii")
        except UnicodeError:
            raise FetchError("bad_url") from None
        https = parts.scheme == "https"
        port = parts.port or (443 if https else 80)
        ip = resolve_public(host, port)
        cls = _PinnedHTTPS if https else _PinnedHTTP
        deadline = min(time.monotonic() + TOTAL_DEADLINE_S, getattr(self._budget, "deadline", float("inf")))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise FetchError("timeout")
        conn = cls(host, ip, port, self.timeout)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        fired = threading.Event()

        def _kill() -> None:  # a slow-trickling server cannot outlive the deadline
            fired.set()
            sock = getattr(conn, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        watchdog = threading.Timer(remaining, _kill)
        watchdog.daemon = True
        watchdog.start()
        try:
            conn.request("GET", path, headers={
                "User-Agent": self.user_agent, "Accept": "text/html,application/xhtml+xml,text/plain;q=0.8,*/*;q=0.5",
                "Accept-Encoding": "gzip, deflate", "Accept-Language": "en-US,en;q=0.8", "Connection": "close"})
            resp = conn.getresponse()
            headers = {k.lower(): v for k, v in resp.getheaders()}
            body, truncated = (b"", False) if resp.status in REDIRECTS else _read_body(resp, limit, deadline)
            if fired.is_set():
                raise FetchError("timeout")
            return resp.status, headers, body, truncated
        except FetchError:
            raise
        except Exception as exc:  # noqa: BLE001 - classify, never leak transport exceptions
            if fired.is_set():
                raise FetchError("timeout") from None
            if isinstance(exc, ssl.SSLCertVerificationError):
                raise FetchError("tls_invalid_certificate") from None
            if isinstance(exc, ssl.SSLError):
                raise FetchError("tls_error") from None
            if isinstance(exc, (socket.timeout, TimeoutError)):
                raise FetchError("timeout") from None
            if isinstance(exc, (ConnectionError, OSError, http.client.HTTPException)):
                raise FetchError("connection_error") from None
            raise
        finally:
            watchdog.cancel()
            conn.close()

    # ------------------------------------------------------------------- cache
    def _cache_get(self, url: str) -> Response | None:
        if self._cache is None:
            return None
        with self._cache_lock:
            row = self._cache.execute("SELECT * FROM fetch_cache WHERE url=? AND expires_at>?",
                                      (url, int(time.time()))).fetchone()
        if not row:
            return None
        import json
        body = zlib.decompress(row["body"]) if row["body"] else b""
        return Response(url=url, status=row["status"] or 0, final_url=row["final_url"] or url,
                        headers=json.loads(row["headers"] or "{}"), body=body,
                        elapsed_ms=row["elapsed_ms"] or 0, redirects=json.loads(row["redirects"] or "[]"),
                        error=row["error"] or "", from_cache=True,
                        truncated=json.loads(row["headers"] or "{}").get("x-wse-truncated") == "1")

    def _cache_put(self, url: str, r: Response) -> None:
        if self._cache is None:
            return
        import json
        ttl = self.cache_ttl_s if r.status == 200 else (6 * 3600 if r.error in ("timeout", "connection_error") else 86400)
        keep = {k: v for k, v in r.headers.items() if k in ("content-type", "server", "x-powered-by",
                                                             "strict-transport-security", "location")}
        if r.truncated:
            keep["x-wse-truncated"] = "1"
        body = zlib.compress(r.body, 6) if r.body and (r.is_html or "text/plain" in r.content_type) else b""
        now = int(time.time())
        with self._cache_lock, self._cache:
            self._cache.execute("INSERT OR REPLACE INTO fetch_cache VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                  (url, now, now + ttl, r.status, r.final_url, r.content_type, body,
                                   json.dumps(keep), r.error or None, r.elapsed_ms, json.dumps(r.redirects)))
