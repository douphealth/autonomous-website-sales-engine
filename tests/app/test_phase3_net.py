"""Phase 3 network layer: SSRF guards, redirects, caps, retries, outcome classes and concurrency bounds."""
from __future__ import annotations

import asyncio
import errno
import gzip
import logging
import ssl
from collections.abc import AsyncIterator, Iterable
from typing import Any

import httpcore
import pytest

from tests.app.test_phase3_support import FakeResolver, LocalWeb, Route, connect_error, make_client
from wse import net as legacy_net
from wse.app.settings import Settings
from wse.app.verify import net
from wse.app.verify.net import (
    DnsAnswer,
    DnsStatus,
    FetchClass,
    FetchResult,
    GuardedResolver,
    LoopbackTestHook,
    SafeHttpClient,
    classify_connect_error,
    combine_answers,
    is_public_address,
)


@pytest.fixture
async def web() -> AsyncIterator[LocalWeb]:
    server = LocalWeb()
    await server.start()
    yield server
    await server.stop()


# --------------------------------------------------------------------------------- address policy


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.5", "172.16.3.4", "192.168.1.10", "169.254.169.254", "100.64.0.1",
    "0.0.0.0",  # noqa: S104 - an address the policy must refuse; nothing binds to it
    "224.0.0.1", "::1", "::", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:169.254.169.254",
    "2002:7f00:1::", "64:ff9b::a9fe:a9fe", "not-an-ip",
])
def test_non_public_addresses_are_refused(address: str) -> None:
    assert not is_public_address(address)


@pytest.mark.parametrize("address", ["8.8.8.8", "93.184.216.34", "2606:4700::1111", "1.1.1.1"])
def test_public_addresses_are_allowed(address: str) -> None:
    assert is_public_address(address)


@pytest.mark.parametrize("address", ["8.8.8.8", "127.0.0.1", "10.1.2.3", "169.254.169.254", "::1", "2606:4700::1111",
                                     "224.0.0.1", "100.64.0.1"])
def test_policy_agrees_with_the_engine(address: str) -> None:
    try:
        legacy_net.resolve_public(address, 80)
        engine_public = True
    except legacy_net.FetchError:
        engine_public = False
    assert is_public_address(address) == engine_public


def test_loopback_hook_is_test_only(monkeypatch: pytest.MonkeyPatch) -> None:
    hook = LoopbackTestHook(hosts=frozenset({"Acme.TEST."}))
    assert hook.allows("acme.test", "127.0.0.1")
    assert not hook.allows("other.test", "127.0.0.1")
    assert not hook.allows("acme.test", "10.0.0.1")  # only loopback, never other private ranges
    monkeypatch.delenv("PYTEST_CURRENT_TEST")
    with pytest.raises(RuntimeError, match="pytest"):
        LoopbackTestHook(hosts=frozenset({"acme.test"}))


# ------------------------------------------------------------------------------------------- SSRF


@pytest.mark.parametrize(("location", "code", "cls"), [
    ("http://127.0.0.1/", "blocked_address", FetchClass.UNVERIFIABLE),
    ("http://169.254.169.254/latest/meta-data/", "blocked_address", FetchClass.UNVERIFIABLE),
    ("http://10.0.0.5/admin", "blocked_address", FetchClass.UNVERIFIABLE),
    ("http://192.168.1.10/", "blocked_address", FetchClass.UNVERIFIABLE),
    ("http://[::1]/", "blocked_address", FetchClass.UNVERIFIABLE),
    ("http://[::ffff:127.0.0.1]/", "blocked_address", FetchClass.UNVERIFIABLE),
    ("http://internal.test/", "blocked_address", FetchClass.UNVERIFIABLE),   # resolves to a private address
    ("http://rebind.test/", "blocked_address", FetchClass.UNVERIFIABLE),     # loopback, but not an allowed test host
    # One public and one private address: refused as a whole, but browsers may reach the public one, so
    # the refusal is this client's policy, not evidence that the site is down.
    ("http://mixed.test/", "blocked_mixed_address", FetchClass.UNVERIFIABLE),
])
async def test_redirects_to_private_targets_are_refused(settings: Settings, web: LocalWeb, location: str,
                                                        code: str, cls: FetchClass) -> None:
    web.redirect("acme.test", location)
    resolver = FakeResolver({"internal.test": ("192.168.1.10",), "rebind.test": ("127.0.0.1",),
                             "mixed.test": ("93.184.216.34", "10.0.0.1")})
    async with make_client(settings, web, resolver) as client:
        result = await client.fetch("http://acme.test/")
    assert result.error == code
    assert result.fetch_class is cls
    assert result.redirects == ["http://acme.test/"]
    assert web.requests == [("acme.test", "/")]  # nothing else was ever contacted


@pytest.mark.parametrize(("location", "code"), [
    ("http://acme.test:8080/", "nonstandard_port"),
    ("file:///etc/passwd", "bad_url"),
    ("http://user:secret@acme.test/", "bad_url"),
    ("gopher://acme.test/", "bad_url"),
])
async def test_redirects_to_bad_urls_are_refused(settings: Settings, web: LocalWeb, location: str, code: str) -> None:
    web.redirect("acme.test", location)
    async with make_client(settings, web, FakeResolver()) as client:
        result = await client.fetch("http://acme.test/")
    assert result.error == code
    # Refused by this client's own rules after a server answered: unverifiable, never "broken".
    assert result.fetch_class is FetchClass.UNVERIFIABLE
    assert web.hits("acme.test") == 1


async def test_loopback_is_refused_without_the_test_hook(settings: Settings, web: LocalWeb) -> None:
    web.page("acme.test", "<html><title>x</title></html>")
    resolver = FakeResolver({"acme.test": ("127.0.0.1",)})
    async with SafeHttpClient(settings, resolver=resolver, max_retries=0) as client:
        result = await client.fetch("http://acme.test/")
        literal = await client.fetch(f"http://127.0.0.1:{web.port}/")
    assert result.error == "blocked_address"
    assert literal.error == "nonstandard_port"
    assert web.requests == []


async def test_ip_literals_are_refused_even_with_the_hook(settings: Settings, web: LocalWeb) -> None:
    web.page("acme.test", "<html><title>x</title></html>")
    async with make_client(settings, web, FakeResolver()) as client:
        result = await client.fetch("http://127.0.0.1/")
    assert result.error == "blocked_address"
    assert web.requests == []


# ------------------------------------------------------------------------------- fetch behaviour


async def test_follows_safe_redirects_and_reads_html(settings: Settings, web: LocalWeb) -> None:
    web.redirect("acme.test", "http://www.acme.test/home", status=301)
    web.page("www.acme.test", "<html><title>Acme</title><body>hi</body></html>", path="/home")
    async with make_client(settings, web, FakeResolver()) as client:
        result = await client.fetch("http://acme.test/")
    assert result.ok and result.is_html
    assert result.final_url == "http://www.acme.test/home"
    assert result.redirects == ["http://acme.test/"]
    assert "Acme" in result.text()
    assert result.fetch_class is FetchClass.LIVE


async def test_stop_redirect_leaves_the_target_unfetched(settings: Settings, web: LocalWeb) -> None:
    web.redirect("acme.test", "https://www.facebook.com/acme")
    async with make_client(settings, web, FakeResolver()) as client:
        result = await client.fetch("http://acme.test/", stop_redirect=lambda url: "facebook.com" in url)
    assert result.location == "https://www.facebook.com/acme"
    assert result.fetch_class is FetchClass.REDIRECT_STOPPED


async def test_redirect_loops_are_capped(settings: Settings, web: LocalWeb) -> None:
    web.redirect("acme.test", "/b", path="/a")
    web.redirect("acme.test", "/a", path="/b")
    async with make_client(settings, web, FakeResolver(), max_redirects=3) as client:
        result = await client.fetch("http://acme.test/a")
    assert result.error == "too_many_redirects"
    assert result.fetch_class is FetchClass.UNVERIFIABLE  # browsers follow up to 20 hops; we stop at 5
    assert web.hits("acme.test") == 4


async def test_cookies_last_for_one_fetch_only(settings: Settings, web: LocalWeb) -> None:
    async def cookie_check(host: str, path: str) -> Route:
        # A cookie-check redirect: set a cookie, send the visitor back, serve the page once it returns.
        if "visited=1" in web.request_headers[-1].get("cookie", ""):
            return Route(body="<html><title>Welcome</title></html>")
        return Route(status=302, headers={"Location": "/", "Set-Cookie": "visited=1; Path=/"})

    web.add("acme.test", "/", cookie_check)
    for i in range(20):
        web.add(f"s{i}.test", "/", Route(body="<html>ok</html>", headers={"Set-Cookie": f"sid=abc{i}; Path=/"}))
    async with make_client(settings, web, FakeResolver()) as client:
        first = await client.fetch("http://acme.test/")
        second = await client.fetch("http://acme.test/")
        for i in range(20):
            await client.fetch(f"http://s{i}.test/")
        assert len(client._client.cookies.jar) == 0  # the shared client keeps nothing between sites
    assert first.ok and first.redirects == ["http://acme.test/"]
    assert second.redirects == ["http://acme.test/"]  # a new fetch starts without the old cookie
    assert not any("cookie" in h for h in web.request_headers[-20:])


async def test_httpcore_debug_logs_never_name_the_host(settings: Settings, web: LocalWeb,
                                                       caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    web.page("acme.test", "<html><title>Acme</title></html>")
    async with make_client(settings, web, FakeResolver()) as client:
        result = await client.fetch("http://acme.test/")
    assert result.ok
    assert any(r.name.startswith("httpcore") for r in caplog.records)  # the trace logs did run
    assert not [r for r in caplog.records if "acme" in r.getMessage()]


async def test_body_is_capped(settings: Settings, web: LocalWeb) -> None:
    web.page("acme.test", "<html>" + "x" * 300_000 + "</html>")
    async with make_client(settings, web, FakeResolver(), max_bytes=10_000) as client:
        result = await client.fetch("http://acme.test/")
    assert result.truncated
    assert len(result.body) == 10_000


async def test_gzip_bomb_is_capped_on_decoded_bytes(settings: Settings, web: LocalWeb) -> None:
    bomb = gzip.compress(b"<html>" + b"\0" * 20_000_000, compresslevel=9)
    assert len(bomb) < 100_000
    web.add("acme.test", "/", Route(body=bomb, headers={"Content-Encoding": "gzip"}))
    async with make_client(settings, web, FakeResolver(), max_bytes=50_000) as client:
        result = await client.fetch("http://acme.test/")
    assert result.truncated
    assert len(result.body) == 50_000
    assert result.body.startswith(b"<html>")


async def test_gzip_body_is_decoded(settings: Settings, web: LocalWeb) -> None:
    web.add("acme.test", "/", Route(body=gzip.compress(b"<html><title>Zipped</title></html>"),
                                    headers={"Content-Encoding": "gzip"}))
    async with make_client(settings, web, FakeResolver()) as client:
        result = await client.fetch("http://acme.test/")
    assert result.ok and "Zipped" in result.text()


async def test_per_request_deadline_cuts_slow_trickle(settings: Settings, web: LocalWeb) -> None:
    web.add("acme.test", "/", Route(chunks=[b"<html>", b"a", b"b", b"c"], chunk_delay_s=0.4))
    async with make_client(settings, web, FakeResolver(), timeout_s=0.5) as client:
        result = await client.fetch("http://acme.test/")
    assert result.error == "timeout"
    assert result.fetch_class is FetchClass.TRANSIENT


async def test_total_deadline_bounds_retries(settings: Settings, web: LocalWeb) -> None:
    web.add("acme.test", "/", Route(delay_s=1.0))
    async with make_client(settings, web, FakeResolver(), timeout_s=0.3, total_timeout_s=0.5, max_retries=5) as client:
        result = await client.fetch("http://acme.test/")
    assert result.error in ("timeout", "deadline_exceeded")
    assert result.attempts <= 2


# --------------------------------------------------------------------------------------- retries


async def test_retries_5xx_then_succeeds(settings: Settings, web: LocalWeb) -> None:
    web.add("acme.test", "/", [Route(status=503), Route(status=502), Route(body="<html><title>ok</title></html>")])
    async with make_client(settings, web, FakeResolver(), max_retries=3) as client:
        result = await client.fetch("http://acme.test/")
        assert client.stats["retries"] == 2
    assert result.ok
    assert result.attempts == 3


async def test_429_honours_retry_after(settings: Settings, web: LocalWeb) -> None:
    sleeps: list[float] = []

    async def record(seconds: float) -> None:
        sleeps.append(seconds)

    web.add("acme.test", "/", [Route(status=429, headers={"Retry-After": "2"}), Route(body="<html>ok</html>")])
    async with make_client(settings, web, FakeResolver(), max_retries=2, sleep=record,
                           total_timeout_s=30.0) as client:
        result = await client.fetch("http://acme.test/")
    assert result.ok
    assert sleeps and sleeps[0] >= 2.0


async def test_exhausted_5xx_is_transient(settings: Settings, web: LocalWeb) -> None:
    web.add("acme.test", "/", Route(status=503))
    async with make_client(settings, web, FakeResolver(), max_retries=2) as client:
        result = await client.fetch("http://acme.test/")
    assert result.status == 503
    assert result.attempts == 3
    assert result.fetch_class is FetchClass.TRANSIENT


@pytest.mark.parametrize(("status", "cls"), [(404, FetchClass.FAILED), (410, FetchClass.FAILED),
                                             (403, FetchClass.UNVERIFIABLE), (401, FetchClass.UNVERIFIABLE),
                                             (500, FetchClass.TRANSIENT), (429, FetchClass.TRANSIENT)])
async def test_status_classes(settings: Settings, web: LocalWeb, status: int, cls: FetchClass) -> None:
    web.add("acme.test", "/", Route(status=status, body="nope"))
    async with make_client(settings, web, FakeResolver()) as client:
        result = await client.fetch("http://acme.test/")
    assert result.fetch_class is cls


async def test_non_html_200_is_unverifiable(settings: Settings, web: LocalWeb) -> None:
    web.add("acme.test", "/", Route(body=b"\x89PNG", content_type="image/png"))
    async with make_client(settings, web, FakeResolver()) as client:
        result = await client.fetch("http://acme.test/")
    assert result.fetch_class is FetchClass.UNVERIFIABLE


# ---------------------------------------------------------------------------- DNS and connect codes


async def test_dns_outcomes_are_classified(settings: Settings) -> None:
    resolver = FakeResolver({"gone.test": DnsStatus.NXDOMAIN, "empty.test": DnsStatus.NODATA,
                             "flaky.test": DnsStatus.SERVFAIL, "slow.test": DnsStatus.TIMEOUT})
    async with make_client(settings, None, resolver, max_retries=2) as client:
        gone = await client.fetch("http://gone.test/")
        empty = await client.fetch("http://empty.test/")
        flaky = await client.fetch("http://flaky.test/")
        slow = await client.fetch("http://slow.test/")
    assert (gone.error, gone.fetch_class) == ("dns_nxdomain", FetchClass.FAILED)
    assert (empty.error, empty.fetch_class) == ("dns_nodata", FetchClass.FAILED)
    assert (flaky.error, flaky.fetch_class) == ("dns_servfail", FetchClass.TRANSIENT)
    assert (slow.error, slow.fetch_class) == ("dns_timeout", FetchClass.TRANSIENT)
    # Definitive answers are looked up once and cached; transient ones are retried by the resolver.
    assert resolver.calls.count("gone.test") == 1
    assert resolver.calls.count("flaky.test") >= 3


async def test_dns_recovers_after_transient_failure(settings: Settings) -> None:
    resolver = FakeResolver({"flaky.test": [DnsStatus.SERVFAIL, ("93.184.216.34",)]})
    guarded = GuardedResolver(resolver, concurrency=4, max_retries=2, backoff_base_s=0.0)
    answer = await guarded.resolve("Flaky.Test.")
    assert answer == DnsAnswer(DnsStatus.OK, ("93.184.216.34",))
    assert guarded.stats["retries"] == 1


def test_combine_a_and_aaaa() -> None:
    ok4 = DnsAnswer(DnsStatus.OK, ("93.184.216.34",))
    assert combine_answers(ok4, DnsAnswer(DnsStatus.SERVFAIL)) == ok4
    assert combine_answers(DnsAnswer(DnsStatus.NXDOMAIN), DnsAnswer(DnsStatus.NXDOMAIN)).status is DnsStatus.NXDOMAIN
    assert combine_answers(DnsAnswer(DnsStatus.NODATA), DnsAnswer(DnsStatus.NODATA)).status is DnsStatus.NODATA
    assert combine_answers(DnsAnswer(DnsStatus.NODATA), DnsAnswer(DnsStatus.TIMEOUT)).status is DnsStatus.TIMEOUT


async def test_aiodns_errors_map_to_statuses() -> None:
    from aiodns import error as ares

    class StubChannel:
        def __init__(self, code: int | None) -> None:
            self.code = code

        async def query_dns(self, host: str, qtype: str) -> Any:
            if self.code is not None:
                raise ares.DNSError(self.code, "stub")

            class Record:
                def __init__(self, addr: str) -> None:
                    self.data = type("D", (), {"addr": addr})()

            return type("R", (), {"answer": [Record("93.184.216.34")] if qtype == "A" else []})()

    cases = {ares.ARES_ENOTFOUND: DnsStatus.NXDOMAIN, ares.ARES_ENODATA: DnsStatus.NODATA,
             ares.ARES_ESERVFAIL: DnsStatus.SERVFAIL, ares.ARES_ETIMEOUT: DnsStatus.TIMEOUT,
             ares.ARES_EREFUSED: DnsStatus.ERROR, ares.ARES_EBADNAME: DnsStatus.BADNAME}
    for code, status in cases.items():
        resolver = net.AiodnsResolver()
        resolver._resolver = StubChannel(code)
        assert (await resolver.resolve("x.test")).status is status
    resolver = net.AiodnsResolver()
    resolver._resolver = StubChannel(None)
    assert await resolver.resolve("x.test") == DnsAnswer(DnsStatus.OK, ("93.184.216.34",))


_connect_error = connect_error


def test_connect_errors_are_classified() -> None:
    assert classify_connect_error(_connect_error(ConnectionRefusedError(errno.ECONNREFUSED, "refused"))) == \
        "connection_refused"
    assert classify_connect_error(_connect_error(OSError("All connection attempts failed"))) == "connect_error"
    group = ExceptionGroup("attempts", [ConnectionRefusedError(errno.ECONNREFUSED, "refused")])
    assert classify_connect_error(_connect_error(group)) == "connection_refused"
    assert classify_connect_error(_connect_error(ssl.SSLCertVerificationError("bad cert"))) == \
        "tls_invalid_certificate"
    assert classify_connect_error(_connect_error(ssl.SSLError("handshake"))) == "tls_error"
    # The server closing or resetting the handshake (overload, connection limits, a WAF) is transient.
    assert classify_connect_error(_connect_error(ssl.SSLEOFError(8, "EOF occurred in violation of protocol"))) == \
        "tls_handshake_eof"
    assert classify_connect_error(ssl.SSLEOFError(8, "EOF")) == "tls_handshake_eof"
    assert classify_connect_error(_connect_error(ssl.SSLZeroReturnError(6, "closed"))) == "tls_handshake_eof"
    assert classify_connect_error(_connect_error(ConnectionResetError(errno.ECONNRESET, "reset"))) == \
        "connection_reset"


@pytest.mark.parametrize(("code", "cls"), [
    ("tls_invalid_certificate", FetchClass.UNVERIFIABLE), ("tls_error", FetchClass.UNVERIFIABLE),
    ("tls_handshake_eof", FetchClass.TRANSIENT), ("connection_reset", FetchClass.TRANSIENT),
    ("nonstandard_port", FetchClass.UNVERIFIABLE), ("too_many_redirects", FetchClass.UNVERIFIABLE),
    ("bad_url", FetchClass.UNVERIFIABLE), ("blocked_mixed_address", FetchClass.UNVERIFIABLE),
    ("dns_nxdomain", FetchClass.FAILED), ("connection_refused", FetchClass.FAILED),
    ("blocked_address", FetchClass.UNVERIFIABLE),
])
def test_only_world_facts_are_definitive(code: str, cls: FetchClass) -> None:
    assert FetchResult(url="https://acme.test/", error=code).fetch_class is cls
    assert not (net.DEFINITIVE_ERRORS & (net.TRANSIENT_ERRORS | net.UNVERIFIABLE_ERRORS))
    assert not ({"tls_error", "tls_invalid_certificate"} & net.DEFINITIVE_ERRORS)


class RefusingBackend(httpcore.AsyncNetworkBackend):
    """Stands in for the socket layer: every connect is refused (a real refused loopback connect costs
    about two seconds on Windows)."""

    def __init__(self) -> None:
        self.targets: list[tuple[str, int]] = []

    async def connect_tcp(self, host: str, port: int, timeout: float | None = None,  # noqa: ASYNC109
                          local_address: str | None = None,
                          socket_options: Iterable[Any] | None = None) -> httpcore.AsyncNetworkStream:
        self.targets.append((host, port))
        raise _connect_error(ConnectionRefusedError(errno.ECONNREFUSED, "refused"))

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(0)


async def test_connection_refused_is_definitive(settings: Settings) -> None:
    backend = RefusingBackend()
    resolver = FakeResolver({"down.test": ("93.184.216.34",)})
    async with make_client(settings, None, resolver, network_backend=backend, max_retries=2) as client:
        result = await client.fetch("http://down.test/")
    assert result.error == "connection_refused"
    assert result.fetch_class is FetchClass.FAILED
    assert result.attempts == 1  # definitive: no retry
    assert backend.targets == [("93.184.216.34", 80)]  # connected to the validated address


async def test_tls_handshake_closed_by_the_server_is_transient(settings: Settings, web: LocalWeb) -> None:
    # The server reads the ClientHello and closes the connection: a real SSLEOFError on this stack.
    web.https = "eof"
    web.page("acme.test", "<html>ok</html>")
    async with make_client(settings, web, FakeResolver(), max_retries=2) as client:
        result = await client.fetch("https://acme.test/")
    assert result.error == "tls_handshake_eof"
    assert result.fetch_class is FetchClass.TRANSIENT
    assert result.attempts == 1  # not retried in place: the probe moves on to http, the lead retries later
    assert web.tls_hellos == 1


async def test_certificate_verification_failure_is_unverifiable(settings: Settings, web: LocalWeb) -> None:
    # An incomplete chain: browsers fetch the missing intermediate (AIA), OpenSSL does not.
    web.https = "bad_cert"
    web.page("acme.test", "<html>ok</html>")
    async with make_client(settings, web, FakeResolver(), max_retries=2) as client:
        result = await client.fetch("https://acme.test/")
    assert result.error == "tls_invalid_certificate"
    assert result.fetch_class is FetchClass.UNVERIFIABLE
    assert result.attempts == 1


async def test_port_443_refused_is_definitive(settings: Settings, web: LocalWeb) -> None:
    web.page("acme.test", "<html>ok</html>")  # an http-only site: nothing listens on 443
    async with make_client(settings, web, FakeResolver()) as client:
        result = await client.fetch("https://acme.test/")
    assert (result.error, result.fetch_class) == ("connection_refused", FetchClass.FAILED)
    assert web.requests == []


# ----------------------------------------------------------------------------------- concurrency


async def test_http_semaphore_bounds_in_flight_requests(settings: Settings, web: LocalWeb) -> None:
    for i in range(12):
        web.add(f"site{i}.test", "/", Route(body="<html>ok</html>", delay_s=0.15))
    async with make_client(settings, web, FakeResolver(), concurrency=3) as client:
        results = await asyncio.gather(*(client.fetch(f"http://site{i}.test/") for i in range(12)))
        assert client.stats["max_in_flight"] == 3
    assert all(r.ok for r in results)
    assert web.max_active == 3  # the server never saw more than the bound at once


async def test_dns_semaphore_bounds_lookups() -> None:
    fake = FakeResolver({f"h{i}.test": ("93.184.216.34",) for i in range(20)}, delay_s=0.05)
    guarded = GuardedResolver(fake, concurrency=4, max_retries=0)
    answers = await asyncio.gather(*(guarded.resolve(f"h{i}.test") for i in range(20)))
    assert all(a.status is DnsStatus.OK for a in answers)
    assert fake.max_active == 4
    assert guarded.stats["max_in_flight"] == 4


async def test_concurrent_lookups_of_one_name_share_a_query() -> None:
    fake = FakeResolver({"same.test": ("93.184.216.34",)}, delay_s=0.05)
    guarded = GuardedResolver(fake, concurrency=8, max_retries=0)
    answers = await asyncio.gather(*(guarded.resolve("same.test") for _ in range(10)))
    assert len({a.addresses for a in answers}) == 1
    assert fake.calls == ["same.test"]


async def test_settings_drive_the_bounds(settings: Settings) -> None:
    async with SafeHttpClient(settings, resolver=FakeResolver()) as client:
        assert client.concurrency == settings.http_concurrency
        assert client.resolver.concurrency == settings.dns_concurrency
        assert client.max_retries == settings.max_retries
        assert client.timeout_s == settings.http_timeout_s
        assert client.test_hook is None
