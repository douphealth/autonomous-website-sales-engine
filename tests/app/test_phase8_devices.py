"""Phase 8 device pairing: pairing codes, device keys, the failure limiter, client addresses behind a proxy, the
``pair`` command and the migration. Fully offline (in-process ASGI app, temp SQLite)."""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import math
import re
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request

from api.auth import LOOPBACK_ONLY_MESSAGE, client_ip
from tests.app.conftest import sqlite_url
from tests.app.test_phase6_api import LOOPBACK, REMOTE, TOKEN, UI_ORIGIN, Api, serve
from wse.app import db, devices
from wse.app.cli import build_parser, main, pairing_links, run_cli
from wse.app.devices import (
    ALPHABET,
    CODE_LENGTH,
    MAX_ACTIVE_CODES,
    MAX_FAILURES_TOTAL,
    DeviceKeys,
    PairingLimiter,
    RedeemError,
    clean_device_name,
    client_bucket,
    create_pairing_code,
    digest,
    format_code,
    generate_code,
    normalize_code,
    redeem_code,
)
from wse.app.models import AppEvent, Device, PairingCode, utcnow
from wse.app.settings import Settings, reset_settings_cache

ROOT = Path(__file__).resolve().parents[2]
CODE = re.compile(rf"^[{ALPHABET}]{{4}}-[{ALPHABET}]{{4}}$")
ENGINE = "https://203-0-113-10.sslip.io"
MASTER = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
async def api(settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
              ) -> AsyncIterator[Api]:
    """The app without API_TOKEN (loopback-only, plus paired devices)."""
    async with serve(settings, session_factory, tmp_path) as running:
        yield running


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def peer(n: int) -> tuple[str, int]:
    return (f"198.51.100.{n}", 50000)


async def new_code(sf: async_sessionmaker[AsyncSession], **kw: Any) -> str:
    async with sf() as session:
        return (await create_pairing_code(session, created_by=kw.pop("created_by", "cli"), **kw)).code


async def pair(client: httpx.AsyncClient, code: str, name: str | None = None,
               headers: dict[str, str] | None = None) -> httpx.Response:
    return await client.post("/api/pair", json={"code": code, "name": name}, headers=headers or {})


async def paired_key(api: Api, client: httpx.AsyncClient | None = None, name: str | None = None) -> str:
    response = await pair(client or api.client, await new_code(api.sf), name)
    assert response.status_code == 200, response.text
    key: str = response.json()["token"]
    return key


# ------------------------------------------------------------------------------------------------ codes
def test_code_format_and_normalization() -> None:
    assert len(ALPHABET) == 31 and not set("0O1IL") & set(ALPHABET) and ALPHABET == ALPHABET.upper()
    assert round(8 * math.log2(len(ALPHABET)), 1) == 39.6
    for _ in range(200):
        code = generate_code()
        assert len(code) == 8 and set(code) <= set(ALPHABET)
        assert normalize_code(format_code(code)) == code and CODE.match(format_code(code))
    assert format_code("K7QM4XPA") == "K7QM-4XPA"
    for typed in ("K7QM-4XPA", "k7qm-4xpa", "k7qm4xpa", " K7QM 4XPA ", "K7-QM-4X-PA", "k7qm\t4xpa\n", "K7QM 4XPA"):
        assert normalize_code(typed) == "K7QM4XPA", typed
    for wrong in ("", "K7QM-4XP", "K7QM-4XPAA", "K7QM-4XP0", "K7QM-4XPO", "K7QM-4XP1", "K7QM-4XPI", "K7QM-4XPL",
                  "k7qm-4xpl", "K7QM_4XPA", "K7QM.4XPA", "K7QM-4XPÄ", "wsed_K7QM4XPA"):
        assert normalize_code(wrong) is None, wrong


def test_device_names_are_cleaned() -> None:
    assert clean_device_name("  Chrome on Windows ") == "Chrome on Windows"
    assert clean_device_name("Safari\non\x00 iPhone\x1b[31m") == "Safari on iPhone [31m"
    assert clean_device_name("Evil‮exe.txt") == "Evilexe.txt"  # no right-to-left override tricks
    assert clean_device_name(None) == clean_device_name("") == clean_device_name(" \t\n") == "Browser"
    long = clean_device_name("x" * 59 + " " + "y" * 100)
    assert len(long) <= 60 and long == "x" * 59


async def test_codes_validate_their_source_and_lifetime(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="created_by"):
        await create_pairing_code(session, created_by="api")  # type: ignore[arg-type]
    for ttl in (timedelta(seconds=30), timedelta(minutes=61)):
        with pytest.raises(ValueError, match="between 1 and 60"):
            await create_pairing_code(session, created_by="cli", ttl=ttl)
    now = utcnow()
    issued = await create_pairing_code(session, created_by="cli", ttl=timedelta(minutes=30), now=now)
    assert CODE.match(issued.code) and issued.ttl_s == 1800 and issued.expires_at == now + timedelta(minutes=30)
    rows = list(await session.scalars(select(PairingCode)))
    assert len(rows) == 1 and rows[0].code_hash == digest(normalize_code(issued.code) or "")
    assert rows[0].created_by == "cli" and rows[0].used_at is None


async def test_codes_expire(session_factory: async_sessionmaker[AsyncSession]) -> None:
    start = utcnow()
    code = await new_code(session_factory, now=start)
    async with session_factory() as session:
        with pytest.raises(RedeemError) as expired:
            await redeem_code(session, code, now=start + timedelta(minutes=15))
    assert expired.value.reason == "expired"
    async with session_factory() as session:
        device, key = await redeem_code(session, code, "Phone", now=start + timedelta(minutes=14, seconds=59))
    assert key.startswith("wsed_") and len(key) == 48 and device.name == "Phone"


async def test_at_most_five_open_codes(session_factory: async_sessionmaker[AsyncSession]) -> None:
    start = utcnow()
    codes = [await new_code(session_factory, now=start + timedelta(seconds=n)) for n in range(6)]
    later = start + timedelta(seconds=10)
    async with session_factory() as session:
        open_now = await session.scalar(select(sa.func.count()).select_from(PairingCode).where(
            PairingCode.used_at.is_(None), PairingCode.expires_at > later))
    assert open_now == 5
    async with session_factory() as session:
        with pytest.raises(RedeemError) as oldest:
            await redeem_code(session, codes[0], now=later)
    assert oldest.value.reason == "expired"  # the sixth code expired the oldest
    for code in codes[1:]:
        async with session_factory() as session:
            await redeem_code(session, code, now=later)


async def test_codes_work_once_even_when_redeemed_at_the_same_time(
        session_factory: async_sessionmaker[AsyncSession]) -> None:
    code = await new_code(session_factory)

    async def attempt() -> str:
        async with session_factory() as session:
            try:
                await redeem_code(session, code, "racer")
            except RedeemError as exc:
                return exc.reason
            return "won"

    for _ in range(3):  # several rounds: the outcome must not depend on scheduling luck
        results = sorted(await asyncio.gather(attempt(), attempt(), attempt()))
        assert results == ["used", "used", "won"]
        code = await new_code(session_factory)
    results = sorted(await asyncio.gather(attempt(), attempt()))
    assert results == ["used", "won"]
    async with session_factory() as session:
        assert await session.scalar(select(sa.func.count()).select_from(Device)) == 4  # one winner per code


# ------------------------------------------------------------------------------------------------ HTTP: pairing
async def test_pairing_gives_a_device_key_that_opens_the_api(settings: Settings,
                                                             session_factory: async_sessionmaker[AsyncSession],
                                                             tmp_path: Path) -> None:
    async with serve(dataclasses.replace(settings, api_token=TOKEN), session_factory, tmp_path) as api:
        created = await api.client.post("/api/devices/pairing-code", json={}, headers=MASTER)
        assert created.status_code == 201, created.text
        body = created.json()
        assert set(body) == {"code", "expires_at", "ttl_s"} and CODE.match(body["code"]) and body["ttl_s"] == 900
        assert created.headers["cache-control"] == "no-store"
        remote = api.as_client(REMOTE)
        typed = body["code"].replace("-", " ").lower()
        paired = await pair(remote, typed, "Chrome on Windows\r\n")  # no token: the code is the credential
        assert paired.status_code == 200, paired.text
        out = paired.json()
        assert set(out) == {"token", "device"} and set(out["device"]) == {"id", "name", "created_at"}
        key = out["token"]
        assert key.startswith("wsed_") and len(key) == 48 and key != TOKEN
        assert out["device"]["name"] == "Chrome on Windows" and paired.headers["cache-control"] == "no-store"
        assert (await remote.get("/api/campaigns", headers=bearer(key))).json() == {"items": []}
        assert (await remote.post("/api/campaigns", headers=bearer(key),
                                  json={"region": "-83.1,39.9,-82.9,40.1", "profession": "plumber"})).status_code == 201
        assert (await remote.get("/api/campaigns", headers=bearer(key + "x"))).status_code == 401
        assert (await remote.get("/api/campaigns", headers=bearer("wsed_" + "A" * 43))).status_code == 401
        assert (await pair(remote, body["code"])).json()["reason"] == "used"
        async with api.sf() as session:
            stored = (await session.scalars(select(Device))).one()
            codes = list(await session.scalars(select(PairingCode)))
        assert stored.token_hash == digest(key) and key not in json.dumps([stored.name, stored.token_hash])
        assert [c.code_hash for c in codes] == [digest(normalize_code(body["code"]) or "")]


async def test_pairing_answers(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                               tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        remote = api.as_client(REMOTE)
        for code in ("K7QM-4XP0", "nonsense", "K7QM-4XPA"):  # malformed, and well-formed but unknown
            wrong = await pair(remote, code)
            assert wrong.status_code == 400 and wrong.json()["reason"] == "invalid", wrong.text
            assert wrong.json()["detail"] and code not in wrong.text
        expired_code = await new_code(api.sf, now=utcnow() - timedelta(minutes=16))
        expired = await pair(remote, expired_code)
        assert expired.status_code == 410 and expired.json()["reason"] == "expired"
        nameless = await pair(remote, await new_code(api.sf))
        assert nameless.status_code == 200 and nameless.json()["device"]["name"] == "Browser"
        for body in ({"code": "K" * 33}, {"code": "K7QM-4XPA", "extra": 1}, {"code": 12345678}, {}):
            assert (await remote.post("/api/pair", json=body)).status_code == 422, body


async def test_health_reports_pairing(api: Api) -> None:
    health = await api.as_client(REMOTE).get("/api/health")
    assert health.status_code == 200 and health.json()["pairing"] is True


async def test_pairing_is_refused_from_a_disallowed_origin(settings: Settings,
                                                           session_factory: async_sessionmaker[AsyncSession],
                                                           tmp_path: Path) -> None:
    configured = dataclasses.replace(settings, api_token=TOKEN, cors_origins=(UI_ORIGIN,))
    async with serve(configured, session_factory, tmp_path) as api:
        remote = api.as_client(REMOTE)
        code = await new_code(api.sf)
        for _ in range(6):  # refused before the code is looked at: nothing is used up or counted
            evil = await pair(remote, code, headers={"Origin": "https://evil.example"})
            assert evil.status_code == 403 and "CORS_ORIGINS" in evil.json()["detail"]
        preflight = await remote.options("/api/pair", headers={
            "Origin": UI_ORIGIN, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type"})
        assert preflight.status_code == 204 and preflight.headers["access-control-allow-origin"] == UI_ORIGIN
        good = await pair(remote, code, headers={"Origin": UI_ORIGIN})
        assert good.status_code == 200 and good.headers["access-control-allow-origin"] == UI_ORIGIN
        revoke = await remote.options("/api/devices/x", headers={
            "Origin": UI_ORIGIN, "Access-Control-Request-Method": "DELETE",
            "Access-Control-Request-Headers": "authorization"})
        assert revoke.status_code == 204  # the hosted dashboard can revoke devices
        key = good.json()["token"]
        evil_code = await remote.post("/api/devices/pairing-code", headers={**bearer(key),
                                                                           "Origin": "https://evil.example"})
        assert evil_code.status_code == 403


async def test_concurrent_redeems_over_http_have_one_winner(api: Api) -> None:
    code = await new_code(api.sf)
    first, second = api.as_client(peer(1)), api.as_client(peer(2))
    answers = await asyncio.gather(pair(first, code), pair(second, code))
    assert sorted(a.status_code for a in answers) == [200, 410]
    assert [a.json()["reason"] for a in answers if a.status_code == 410] == ["used"]


# ------------------------------------------------------------------------------------------------ failure limiter
def test_limiter_counts_failures_per_address_and_in_total() -> None:
    now = [1000.0]
    limiter = PairingLimiter(clock=lambda: now[0])
    for _ in range(5):
        assert limiter.retry_after("a") == 0
        limiter.failure("a")
        now[0] += 10
    assert limiter.retry_after("a") == 900 - 50 and limiter.retry_after("b") == 0
    now[0] += 900 - 50 - 1
    assert limiter.retry_after("a") == 1
    now[0] += 1
    assert limiter.retry_after("a") == 0  # the oldest failure left the window
    stamp = limiter.failure("a")
    limiter.forgive("a", stamp)  # a success takes its provisional failure back
    assert limiter.retry_after("a") == 0

    fresh = PairingLimiter(total=20, clock=lambda: now[0])  # a small total cap, to see it work
    for n in range(20):
        assert fresh.retry_after(f"ip{n % 5}") == 0
        fresh.failure(f"ip{n % 5}")
    assert fresh.retry_after("someone-new") == 900  # 20 failures in total lock everyone
    now[0] += 901
    assert fresh.retry_after("someone-new") == 0


def test_strangers_cannot_cheaply_lock_pairing_for_everyone() -> None:
    now = [1000.0]
    limiter = PairingLimiter(clock=lambda: now[0])
    for n in range(20):  # four addresses used to be enough to lock everyone out
        limiter.failure(f"198.51.100.{n % 4}")
    assert limiter.retry_after("203.0.113.7") == 0
    # One IPv6 host rotating through the addresses of its /64 counts as one client.
    for n in range(1, 6):
        assert limiter.retry_after(f"2001:db8:1:2::{n:x}") == 0
        limiter.failure(f"2001:db8:1:2::{n:x}")
    assert limiter.retry_after("2001:db8:1:2:ffff:ffff:ffff:ffff") == 900
    assert limiter.retry_after("2001:db8:1:3::1") == 0  # the next /64 is someone else
    stamp = limiter.failure("2001:db8:1:3::1")
    limiter.forgive("2001:db8:1:3::99", stamp)  # forgiven by network too
    assert limiter.retry_after("2001:db8:1:3::1") == 0 and len(limiter._all) == 25
    assert client_bucket("2001:db8:1:2:3:4:5:6") == "2001:db8:1:2::/64"
    assert client_bucket("::ffff:198.51.100.7") == "198.51.100.7" and client_bucket("::1") == "::/64"
    assert client_bucket("198.51.100.7") == "198.51.100.7" and client_bucket("testclient") == "testclient"
    # The shared cap still makes guessing hopeless: every guess allowed in a window, against every open code.
    assert MAX_FAILURES_TOTAL >= 1000
    assert MAX_FAILURES_TOTAL * MAX_ACTIVE_CODES / len(ALPHABET) ** CODE_LENGTH < 1e-8
    full = PairingLimiter(clock=lambda: now[0])
    for n in range(MAX_FAILURES_TOTAL):
        full.failure(f"10.0.{n // 250}.{n % 250}")
    assert full.retry_after("203.0.113.7") == 900


async def test_wrong_codes_lock_the_address_then_everyone(api: Api) -> None:
    api.app.state.wse.pair_limiter = PairingLimiter(total=20)  # a small total cap, to reach it over HTTP
    attacker = api.as_client(peer(9))
    for _ in range(5):
        assert (await pair(attacker, "K7QM-4XPA")).status_code == 400
    locked = await pair(attacker, "K7QM-4XPA")
    assert locked.status_code == 429 and locked.json()["reason"] == "locked"
    assert 0 < int(locked.headers["retry-after"]) <= 900 and "minute" in locked.json()["detail"]
    code = await new_code(api.sf)
    assert (await pair(attacker, code)).status_code == 429  # even a right code, while locked
    assert (await pair(api.as_client(peer(10)), code)).status_code == 200  # others are not affected

    # Successes are not counted: four failures and a success leave room for exactly one more failure.
    owner = api.as_client(peer(11))
    for _ in range(4):
        assert (await pair(owner, "K7QM-4XPB")).status_code == 400
    assert (await pair(owner, await new_code(api.sf))).status_code == 200
    assert (await pair(owner, "K7QM-4XPB")).status_code == 400
    assert (await pair(owner, "K7QM-4XPB")).status_code == 429
    busy = api.as_client(peer(12))
    for _ in range(6):
        assert (await pair(busy, await new_code(api.sf))).status_code == 200  # successes alone never lock

    # 20 failures in total (from anywhere) lock everyone: 10 so far, 10 more from addresses still under 5 each.
    for n in range(10):
        assert (await pair(api.as_client(peer(20 + n % 4)), "K7QM-4XPC")).status_code == 400
    newcomer = await pair(api.as_client(peer(40)), await new_code(api.sf))
    assert newcomer.status_code == 429 and newcomer.json()["reason"] == "locked"


async def test_signed_in_callers_are_never_locked_out_of_pairing(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    async with serve(dataclasses.replace(settings, api_token=TOKEN), session_factory, tmp_path) as api:
        limiter = api.app.state.wse.pair_limiter = PairingLimiter(total=20)
        remote = api.as_client(REMOTE)
        for _ in range(6):  # a signed-in caller can make codes itself: its wrong codes are answered, never counted
            wrong = await pair(remote, "K7QM-4XPD", headers=MASTER)
            assert wrong.status_code == 400 and wrong.json()["reason"] == "invalid"
        assert limiter.retry_after(REMOTE[0]) == 0
        for n in range(20):  # strangers lock pairing for everyone
            assert (await pair(api.as_client(peer(20 + n % 4)), "K7QM-4XPC")).status_code == 400
        assert (await pair(api.as_client(peer(40)), await new_code(api.sf))).status_code == 429
        # "Use a device key on this browser" (signed in with the main key: make a code, redeem it) still works.
        made = await remote.post("/api/devices/pairing-code", json={}, headers=MASTER)
        swapped = await pair(remote, made.json()["code"], "Chrome on Windows", headers=MASTER)
        assert swapped.status_code == 200, swapped.text
        device_key = swapped.json()["token"]
        assert (await pair(remote, await new_code(api.sf), headers=bearer(device_key))).status_code == 200
        # A wrong key, or a revoked one, is no way around the lock.
        for other in ("wsed_" + "B" * 43, "not-the-token"):
            assert (await pair(remote, await new_code(api.sf), headers=bearer(other))).status_code == 429
        device_id = swapped.json()["device"]["id"]
        assert (await remote.delete(f"/api/devices/{device_id}", headers=MASTER)).status_code == 204
        assert (await pair(remote, await new_code(api.sf), headers=bearer(device_key))).status_code == 429
    async with serve(settings, session_factory, tmp_path) as api:  # no API_TOKEN: this machine is let in
        api.app.state.wse.pair_limiter = PairingLimiter(total=20)
        for n in range(20):
            assert (await pair(api.as_client(peer(20 + n % 4)), "K7QM-4XPC")).status_code == 400
        assert (await pair(api.as_client(REMOTE), await new_code(api.sf))).status_code == 429
        assert (await pair(api.client, await new_code(api.sf))).status_code == 200


# ------------------------------------------------------------------------------------------------ client address
def _request(peer_host: str, *forwarded: str) -> Request:
    headers = [(b"x-forwarded-for", value.encode()) for value in forwarded]
    return Request({"type": "http", "method": "POST", "path": "/api/pair", "query_string": b"", "headers": headers,
                    "client": (peer_host, 50000)})


def test_client_ip_believes_only_trusted_proxies(settings: Settings) -> None:
    plain = settings
    proxied = dataclasses.replace(settings, trusted_proxies=("127.0.0.1/32", "172.16.0.0/12"))
    assert client_ip(_request("172.18.0.5", "198.51.100.7"), plain) == "172.18.0.5"  # nothing trusted
    assert client_ip(_request("172.18.0.5", "203.0.113.9, 198.51.100.7"), proxied) == "198.51.100.7"  # rightmost
    assert client_ip(_request("172.18.0.5", "198.51.100.7, not-an-ip"), proxied) == "198.51.100.7"
    assert client_ip(_request("172.18.0.5", "203.0.113.9", "198.51.100.8"), proxied) == "198.51.100.8"
    assert client_ip(_request("172.18.0.5", "[2001:db8::7]"), proxied) == "2001:db8::7"
    assert client_ip(_request("172.18.0.5"), proxied) == "172.18.0.5"  # no header: the peer
    assert client_ip(_request("172.18.0.5", "garbage"), proxied) == "172.18.0.5"
    assert client_ip(_request("::ffff:172.18.0.5", "198.51.100.7"), proxied) == "198.51.100.7"  # mapped IPv4
    # A spoofed header from a peer that is not a trusted proxy is ignored.
    assert client_ip(_request("203.0.113.50", "10.9.9.9"), proxied) == "203.0.113.50"
    assert client_ip(_request("::1", "198.51.100.7"), proxied) == "::1"  # 127.0.0.1/32 does not cover ::1
    assert client_ip(_request("testclient", "198.51.100.7"), proxied) == "testclient"


def test_trusted_proxies_setting() -> None:
    parsed = Settings.from_env({"WSE_DOTENV": "", "TRUSTED_PROXIES": " 127.0.0.1, 10.0.0.0/8,172.16.0.0/12 ,"
                                                                     "10.0.0.0/8,fd00::/8, 192.168.1.7/16"})
    assert parsed.trusted_proxies == ("127.0.0.1/32", "10.0.0.0/8", "172.16.0.0/12", "fd00::/8", "192.168.0.0/16")
    assert Settings.from_env({"WSE_DOTENV": ""}).trusted_proxies == ()
    for bad in ("10.0.0.0/33", "proxy.local", "10.0.0.256", "*"):
        with pytest.raises(ValueError, match="TRUSTED_PROXIES"):
            Settings.from_env({"WSE_DOTENV": "", "TRUSTED_PROXIES": bad})


async def test_the_limiter_keys_on_the_real_client_behind_a_trusted_proxy(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    configured = dataclasses.replace(settings, api_token=TOKEN, trusted_proxies=("127.0.0.1/32",))
    async with serve(configured, session_factory, tmp_path) as api:
        proxy = api.client  # the loopback peer plays the reverse proxy
        for _ in range(5):
            assert (await pair(proxy, "K7QM-4XPA", headers={"X-Forwarded-For": "198.51.100.1"})).status_code == 400
        assert (await pair(proxy, "K7QM-4XPA", headers={"X-Forwarded-For": "198.51.100.1"})).status_code == 429
        other = await pair(proxy, await new_code(api.sf), headers={"X-Forwarded-For": "198.51.100.2"})
        assert other.status_code == 200  # another client behind the same proxy is not locked out
        # A client that is not a trusted proxy cannot pick a new address per try.
        direct = api.as_client(REMOTE)
        for n in range(5):
            assert (await pair(direct, "K7QM-4XPA", headers={"X-Forwarded-For": f"10.0.0.{n}"})).status_code == 400
        assert (await pair(direct, "K7QM-4XPA", headers={"X-Forwarded-For": "10.0.0.99"})).status_code == 429
        # Forwarding headers still turn the loopback rule off (trusting a proxy never grants loopback access).
    async with serve(dataclasses.replace(configured, api_token=None), session_factory, tmp_path) as api:
        forwarded = await api.client.get("/api/campaigns", headers={"X-Forwarded-For": "127.0.0.1"})
        assert forwarded.status_code == 403 and forwarded.json()["detail"] == LOOPBACK_ONLY_MESSAGE


# ------------------------------------------------------------------------------------------------ device auth
async def test_device_keys_without_an_api_token(api: Api) -> None:
    remote = api.as_client(REMOTE)
    assert (await remote.get("/api/campaigns")).json()["detail"] == LOOPBACK_ONLY_MESSAGE  # 403 as before
    created = await api.client.post("/api/devices/pairing-code")  # the loopback owner makes a code
    assert created.status_code == 201
    paired = await pair(remote, created.json()["code"], "Phone")
    key = paired.json()["token"]
    assert (await remote.get("/api/campaigns", headers=bearer(key))).status_code == 200  # an explicit grant
    listed = (await remote.get("/api/devices", headers=bearer(key))).json()
    assert listed["auth"] == "device" and [d["current"] for d in listed["devices"]] == [True]
    unknown = await remote.get("/api/campaigns", headers=bearer("wsed_" + "B" * 43))
    assert unknown.status_code == 401 and unknown.headers["www-authenticate"] == "Bearer"
    assert (await remote.get("/api/campaigns", headers=bearer("not-a-device-key"))).status_code == 401
    loopback = (await api.client.get("/api/devices")).json()
    assert loopback["auth"] == "loopback" and [d["current"] for d in loopback["devices"]] == [False]


async def test_device_keys_with_an_api_token(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                             tmp_path: Path) -> None:
    async with serve(dataclasses.replace(settings, api_token=TOKEN), session_factory, tmp_path) as api:
        remote = api.as_client(REMOTE)
        start = utcnow()
        keys: list[str] = []
        for n, name in enumerate(("Laptop", "Phone")):  # explicit times: Windows clocks tick in ~15 ms steps
            async with api.sf() as session:
                keys.append((await redeem_code(session, await new_code(api.sf), name,
                                               now=start + timedelta(seconds=n)))[1])
        first, second = keys
        as_first = (await remote.get("/api/devices", headers=bearer(first))).json()
        assert as_first["auth"] == "device"
        assert [(d["name"], d["current"]) for d in as_first["devices"]] == [("Phone", False), ("Laptop", True)]
        assert set(as_first["devices"][0]) == {"id", "name", "created_at", "last_used_at", "current"}
        as_master = (await remote.get("/api/devices", headers=MASTER)).json()
        assert as_master["auth"] == "master" and not any(d["current"] for d in as_master["devices"])
        assert (await remote.get("/api/devices", headers=bearer(second))).json()["devices"][0]["current"] is True
        assert (await api.client.get("/api/devices")).status_code == 401  # loopback needs a key once API_TOKEN is set


async def test_pairing_code_and_device_routes_need_auth(settings: Settings,
                                                       session_factory: async_sessionmaker[AsyncSession],
                                                       tmp_path: Path) -> None:
    async with serve(dataclasses.replace(settings, api_token=TOKEN), session_factory, tmp_path) as api:
        for client in (api.client, api.as_client(REMOTE)):
            assert (await client.post("/api/devices/pairing-code", json={})).status_code == 401
            assert (await client.get("/api/devices")).status_code == 401
            assert (await client.delete("/api/devices/" + "0" * 32)).status_code == 401
        async with api.sf() as session:
            assert await session.scalar(select(sa.func.count()).select_from(PairingCode)) == 0
    async with serve(settings, session_factory, tmp_path) as api:
        remote = api.as_client(REMOTE)
        assert (await remote.post("/api/devices/pairing-code", json={})).status_code == 403
        assert (await remote.get("/api/devices")).status_code == 403


async def test_revocation_takes_effect_at_once(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                               tmp_path: Path) -> None:
    async with serve(dataclasses.replace(settings, api_token=TOKEN), session_factory, tmp_path) as api:
        remote = api.as_client(REMOTE)
        key = await paired_key(api, remote, "Old phone")
        keep = await paired_key(api, remote, "Laptop")
        assert (await remote.get("/api/campaigns", headers=bearer(key))).status_code == 200  # now cached
        devices_now = (await remote.get("/api/devices", headers=MASTER)).json()["devices"]
        old_id = next(d["id"] for d in devices_now if d["name"] == "Old phone")
        revoked = await remote.delete(f"/api/devices/{old_id}", headers=MASTER)
        assert revoked.status_code == 204 and revoked.content == b""
        assert (await remote.get("/api/campaigns", headers=bearer(key))).status_code == 401
        assert (await remote.delete(f"/api/devices/{old_id}", headers=MASTER)).status_code == 404
        assert (await remote.delete("/api/devices/" + "f" * 32, headers=MASTER)).status_code == 404
        listed = (await remote.get("/api/devices", headers=bearer(keep))).json()["devices"]
        assert [d["name"] for d in listed] == ["Laptop"]  # revoked devices are not listed
        own_id = listed[0]["id"]
        assert (await remote.delete(f"/api/devices/{own_id}", headers=bearer(keep))).status_code == 204
        assert (await remote.get("/api/devices", headers=bearer(keep))).status_code == 401


async def test_device_key_answers_are_reused_for_ten_seconds_at_most(
        session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        code = (await create_pairing_code(session, created_by="cli")).code
    async with session_factory() as session:
        device, key = await redeem_code(session, code)
    tick = [0.0]
    keys = DeviceKeys(clock=lambda: tick[0])
    start = utcnow()
    assert await keys.authenticate(session_factory, key, now=start) == device.id
    assert await keys.authenticate(session_factory, "wsed_" + "C" * 43, now=start) is None
    assert await keys.authenticate(session_factory, "plain-token", now=start) is None
    async with session_factory() as session:  # revoked by another process: this one does not know yet
        await devices.revoke_device(session, device.id)
    tick[0] = 9.9
    assert await keys.authenticate(session_factory, key, now=start) == device.id
    tick[0] = 10.0
    assert await keys.authenticate(session_factory, key, now=start) is None


class _PausingSessions:
    """A session factory whose first session after :meth:`arm` pauses as it closes (the database has answered, the
    answer is not used yet) until :meth:`release`: a request's key lookup caught in flight."""

    def __init__(self, inner: async_sessionmaker[AsyncSession]) -> None:
        self.inner = inner
        self.armed = False
        self.paused = asyncio.Event()
        self._go = asyncio.Event()

    def arm(self) -> None:
        self.armed = True
        self.paused.clear()
        self._go.clear()

    def release(self) -> None:
        self._go.set()

    @contextlib.asynccontextmanager
    async def __call__(self) -> AsyncIterator[AsyncSession]:
        pause, self.armed = self.armed, False
        async with self.inner() as session:
            yield session
        if pause:
            self.paused.set()
            await self._go.wait()


@pytest.mark.parametrize("cached", [False, True], ids=["first-check", "expired-answer"])
async def test_a_revocation_during_a_key_lookup_is_not_undone(
        session_factory: async_sessionmaker[AsyncSession], cached: bool) -> None:
    paired: dict[str, tuple[str, str]] = {}
    for name in ("Stolen phone", "Laptop", "Tablet"):
        code = await new_code(session_factory)
        async with session_factory() as session:
            device, key = await redeem_code(session, code, name)
        paired[name] = (device.id, key)
    (stolen_id, stolen), (laptop_id, laptop), (tablet_id, _) = paired.values()
    tick = [0.0]
    keys = DeviceKeys(clock=lambda: tick[0])
    start = utcnow()
    if cached:
        assert await keys.authenticate(session_factory, stolen, now=start) == stolen_id
        assert await keys.authenticate(session_factory, laptop, now=start) == laptop_id
        tick[0] = 10.0  # both answers expired: the next check reads the database again
    slow = _PausingSessions(session_factory)
    sessions = cast(async_sessionmaker[AsyncSession], slow)

    # The stolen phone's request has read "active" when the owner revokes it (revoke, then forget: the route).
    slow.arm()
    lookup = asyncio.create_task(keys.authenticate(sessions, stolen, now=start))
    await slow.paused.wait()
    async with session_factory() as session:
        assert await devices.revoke_device(session, stolen_id)
    keys.forget(stolen_id)
    slow.release()
    assert await lookup is None  # read again: revoked
    assert digest(stolen) not in keys._known  # nothing cached to let the key back in for 10 seconds
    assert await keys.authenticate(session_factory, stolen, now=start) is None

    # Another device's check that overlaps a revocation of someone else is still let in (and cached).
    slow.arm()
    lookup = asyncio.create_task(keys.authenticate(sessions, laptop, now=start))
    await slow.paused.wait()
    async with session_factory() as session:
        assert await devices.revoke_device(session, tablet_id)
    keys.forget(tablet_id)
    slow.release()
    assert await lookup == laptop_id
    assert keys._known[digest(laptop)].device_id == laptop_id


async def test_last_use_is_written_at_most_every_five_minutes(
        session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        code = (await create_pairing_code(session, created_by="cli")).code
    async with session_factory() as session:
        device, key = await redeem_code(session, code)
    tick = [0.0]
    keys = DeviceKeys(clock=lambda: tick[0])
    start = utcnow()

    async def last_used() -> Any:
        async with session_factory() as session:
            return await session.scalar(select(Device.last_used_at).where(Device.id == device.id))

    assert await last_used() is None
    await keys.authenticate(session_factory, key, now=start)
    assert await last_used() == start
    tick[0] = 60.0  # past the cache: read again from the database
    await keys.authenticate(session_factory, key, now=start + timedelta(minutes=4))
    assert await last_used() == start
    await keys.authenticate(session_factory, key, now=start + timedelta(minutes=5, seconds=1))
    assert await last_used() == start + timedelta(minutes=5, seconds=1)


# ------------------------------------------------------------------------------------------------ audit
async def test_audit_rows_never_hold_codes_keys_or_hashes(settings: Settings,
                                                          session_factory: async_sessionmaker[AsyncSession],
                                                          tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    async with serve(dataclasses.replace(settings, api_token=TOKEN), session_factory, tmp_path) as api:
        code = (await api.client.post("/api/devices/pairing-code", headers=MASTER)).json()["code"]
        cli_code = await new_code(api.sf)
        paired = (await pair(api.as_client(REMOTE), code, "Tablet")).json()
        key, device_id = paired["token"], paired["device"]["id"]
        assert (await api.client.delete(f"/api/devices/{device_id}", headers=MASTER)).status_code == 204
        async with api.sf() as session:
            rows = list(await session.scalars(select(AppEvent).where(AppEvent.source == "audit")))
    assert sorted(r.kind for r in rows) == ["device_paired", "device_revoked", "pairing_code", "pairing_code"]
    by_source = {r.detail["source"]: r for r in rows if r.kind == "pairing_code"}
    assert set(by_source) == {"cli", "dashboard"} and by_source["dashboard"].detail["auth"] == "master"
    assert next(r for r in rows if r.kind == "device_paired").detail == {"device_id": device_id, "name": "Tablet"}
    assert next(r for r in rows if r.kind == "device_revoked").detail["device_id"] == device_id
    secrets: set[str] = set()
    for value in (code, cli_code):
        normal = normalize_code(value) or ""
        secrets |= {value, normal, digest(normal)}
    secrets |= {key, digest(key), key[5:]}
    # The app's own log lines (aiosqlite's DEBUG tracing of SQL parameters is the driver's, off by default).
    logged = "\n".join(r.getMessage() for r in caplog.records if r.name.split(".")[0] in ("wse", "api"))
    assert "pairing code created" in logged and f"device {device_id} paired" in logged
    text = json.dumps([[r.message, r.keys, r.detail] for r in rows]) + logged
    assert not [s for s in secrets if s in text]


# ------------------------------------------------------------------------------------------------ CLI
@pytest.fixture
def cli_settings(settings: Settings) -> Settings:
    return dataclasses.replace(settings, api_token=TOKEN, public_base_url=ENGINE,
                               cors_origins=(UI_ORIGIN, "http://localhost:5173", ENGINE))


async def _redeem_with_fresh_engine(settings: Settings, code: str) -> str:
    engine = db.create_engine_for(settings)
    try:
        async with db.session_factory(engine=engine)() as session:
            device, _ = await redeem_code(session, code)
        return device.id
    finally:
        await engine.dispose()


@pytest.mark.sqlite_only
async def test_pair_command_prints_a_code_and_links(cli_settings: Settings) -> None:
    lines: list[str] = []
    assert await run_cli(["pair"], out=lines.append, settings=cli_settings) == 0
    text = "\n".join(lines)
    match = re.match(r"^Pairing code: (\S+) \(valid 15 minutes, works once\)$", lines[0])
    assert match and CODE.match(match.group(1)), lines
    code = match.group(1)
    assert lines[1] == "Enter it on your dashboard's connect screen."
    assert f"  {ENGINE}/#/connect?code={code}" in lines
    assert f"  {UI_ORIGIN}/#/connect?engine={quote(ENGINE, safe='')}&code={code}" in lines
    assert "localhost:5173" not in text and text.count("#/connect") == 2  # https dashboards only, no duplicate
    assert TOKEN not in text and "API_TOKEN" not in text
    assert await _redeem_with_fresh_engine(cli_settings, code)

    one: list[str] = []
    assert await run_cli(["pair", "--minutes", "1"], out=one.append, settings=cli_settings) == 0
    assert one[0].endswith("(valid 1 minute, works once)")


@pytest.mark.sqlite_only
async def test_pair_command_json(cli_settings: Settings) -> None:
    lines: list[str] = []
    before = utcnow()
    assert await run_cli(["pair", "--json", "--minutes", "5"], out=lines.append, settings=cli_settings) == 0
    assert len(lines) == 1 and TOKEN not in lines[0]
    out = json.loads(lines[0])
    assert set(out) == {"code", "expires_at", "links"} and CODE.match(out["code"])
    expires = datetime.fromisoformat(out["expires_at"])
    assert timedelta(minutes=5) <= expires - before <= timedelta(minutes=5, seconds=30)
    assert out["links"] == [f"{ENGINE}/#/connect?code={out['code']}",
                            f"{UI_ORIGIN}/#/connect?engine={quote(ENGINE, safe='')}&code={out['code']}"]


async def test_pair_links_never_follow_a_public_base_url_set_from_the_dashboard(
        cli_settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Any paired device may edit dashboard settings: had a stolen device key set PUBLIC_BASE_URL to its own site,
    every code the server prints afterwards (even after the device is revoked) would be handed to that site."""
    phish = "https://engine-help.example"
    async with serve(cli_settings, session_factory, tmp_path) as api:
        remote = api.as_client(REMOTE)
        stolen = (await pair(remote, await new_code(api.sf), "Stolen phone")).json()
        changed = await remote.patch("/api/settings", json={"values": {"PUBLIC_BASE_URL": phish}},
                                     headers=bearer(stolen["token"]))
        assert changed.status_code == 200, changed.text

    async def check() -> None:
        lines: list[str] = []
        assert await run_cli(["pair"], out=lines.append, settings=cli_settings) == 0
        code = lines[0].split()[2]
        links = [line.strip() for line in lines if "#/connect" in line]
        assert links == [f"{ENGINE}/#/connect?code={code}",
                         f"{UI_ORIGIN}/#/connect?engine={quote(ENGINE, safe='')}&code={code}"]
        note = lines[-1]  # said, not hidden: a change nobody made gets noticed
        assert note.startswith("Note: PUBLIC_BASE_URL was changed on the dashboard to " + phish)
        assert ENGINE in note and "revoke" in note
        printed: list[str] = []
        assert await run_cli(["pair", "--json"], out=printed.append, settings=cli_settings) == 0
        doc = json.loads(printed[0])
        assert doc["links"] == [f"{ENGINE}/#/connect?code={doc['code']}",
                                f"{UI_ORIGIN}/#/connect?engine={quote(ENGINE, safe='')}&code={doc['code']}"]
        assert doc["dashboard_public_base_url_ignored"] == phish
        assert "engine-help" not in json.dumps(doc["links"]) + "\n".join(lines[:-1])

    await check()
    async with serve(cli_settings, session_factory, tmp_path) as api:  # the owner revokes the stolen phone
        revoked = await api.client.delete(f"/api/devices/{stolen['device']['id']}", headers=MASTER)
        assert revoked.status_code == 204
    await check()


def test_pairing_links_need_a_safe_engine_address(settings: Settings) -> None:
    local = dataclasses.replace(settings, public_base_url="http://localhost:8000", cors_origins=(UI_ORIGIN,))
    assert pairing_links(local, "K7QM-4XPA") == [
        "http://localhost:8000/#/connect?code=K7QM-4XPA",
        f"{UI_ORIGIN}/#/connect?engine=http%3A%2F%2Flocalhost%3A8000&code=K7QM-4XPA"]
    loop6 = dataclasses.replace(settings, public_base_url="http://[::1]:8000")
    assert pairing_links(loop6, "K7QM-4XPA") == ["http://[::1]:8000/#/connect?code=K7QM-4XPA"]
    plain = dataclasses.replace(settings, public_base_url="http://203.0.113.10:8000", cors_origins=(UI_ORIGIN,))
    assert pairing_links(plain, "K7QM-4XPA") == []


@pytest.mark.sqlite_only
async def test_pair_command_without_a_safe_address_still_gives_the_code(settings: Settings) -> None:
    plain = dataclasses.replace(settings, public_base_url="http://203.0.113.10:8000")
    lines: list[str] = []
    assert await run_cli(["pair"], out=lines.append, settings=plain) == 0
    assert lines[0].startswith("Pairing code: ") and "#/connect" not in "\n".join(lines)
    assert "PUBLIC_BASE_URL" in lines[-1]


@pytest.mark.parametrize("argv", [["pair", "--minutes", "0"], ["pair", "--minutes", "61"],
                                  ["pair", "--minutes", "ten"], ["pair", "--code", "K7QM4XPA"]])
def test_pair_command_rejects_bad_arguments(argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as parsed:
        build_parser().parse_args(argv)
    assert parsed.value.code == 2
    with pytest.raises(SystemExit) as ran:
        main(argv)
    assert ran.value.code == 2
    capsys.readouterr()


@pytest.mark.sqlite_only
def test_pair_command_from_main_exits_zero(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
                                           ) -> None:
    monkeypatch.setenv("API_TOKEN", TOKEN)
    monkeypatch.setenv("PUBLIC_BASE_URL", ENGINE)
    reset_settings_cache()
    assert main(["pair", "--json"]) == 0
    printed = capsys.readouterr().out
    assert TOKEN not in printed and CODE.match(json.loads(printed)["code"])


# ------------------------------------------------------------------------------------------------ migration
@pytest.fixture
def migrated_db(app_env: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Config, Path]]:
    db_file = app_env / "migrated-devices.sqlite3"
    monkeypatch.setenv("DATABASE_URL", sqlite_url(db_file))
    reset_settings_cache()
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.attributes["configure_logger"] = False
    yield cfg, db_file
    reset_settings_cache()


def test_migration_upgrades_and_downgrades_on_sqlite(migrated_db: tuple[Config, Path]) -> None:
    cfg, db_file = migrated_db
    command.upgrade(cfg, "head")
    engine = sa.create_engine("sqlite:///" + db_file.as_posix())
    try:
        insp = sa.inspect(engine)
        assert {"devices", "pairing_codes"} <= set(insp.get_table_names())
        assert [c["name"] for c in insp.get_columns("devices")] == [
            "id", "name", "token_hash", "created_at", "last_used_at", "revoked_at"]
        assert [c["name"] for c in insp.get_columns("pairing_codes")] == [
            "id", "code_hash", "created_by", "created_at", "expires_at", "used_at"]
        assert {u["name"] for u in insp.get_unique_constraints("devices")} == {"uq_devices_token_hash"}
        assert {u["name"] for u in insp.get_unique_constraints("pairing_codes")} == {"uq_pairing_codes_code_hash"}
        with engine.connect() as conn:
            assert conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == "0003"
        command.downgrade(cfg, "0002")
        insp = sa.inspect(engine)
        assert not {"devices", "pairing_codes"} & set(insp.get_table_names())
        assert "app_events" in insp.get_table_names()  # earlier revisions stay
        with engine.connect() as conn:
            assert conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == "0002"
        command.upgrade(cfg, "head")
        assert {"devices", "pairing_codes"} <= set(sa.inspect(engine).get_table_names())
    finally:
        engine.dispose()


async def test_the_api_works_on_a_migrated_database(migrated_db: tuple[Config, Path], tmp_path: Path) -> None:
    cfg, db_file = migrated_db
    await asyncio.to_thread(command.upgrade, cfg, "head")
    settings = Settings.from_env({"WSE_DOTENV": "", "DATABASE_URL": sqlite_url(db_file), "API_TOKEN": TOKEN})
    engine = db.create_engine_for(settings)
    try:
        async with serve(settings, db.session_factory(engine=engine), tmp_path) as api:
            key = await paired_key(api, api.as_client(LOOPBACK))
            assert (await api.as_client(REMOTE).get("/api/devices", headers=bearer(key))).status_code == 200
    finally:
        await engine.dispose()
