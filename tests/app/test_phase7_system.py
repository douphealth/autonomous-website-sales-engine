"""Phase 7 system routes, alerts and backups, fully offline (alert endpoints are mocked transports)."""
from __future__ import annotations

import dataclasses
import json
import logging
import re
import sqlite3
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from tests.app.test_phase5_support import LIVE_NOW, REPLY_SECRET
from tests.app.test_phase6_api import REMOTE, TOKEN, RecordingQueue, add_campaign, add_lead, add_message, serve
from tests.app.test_phase6_api import _signed as signed
from wse.app import alerts, backups, pipeline, scheduler, worker
from wse.app.alerts import Alert, notify_after_commit, record_error, send_alert
from wse.app.models import AppEvent, CampaignStatus, OutreachStatus, SystemState
from wse.app.scheduler import run_tick
from wse.app.settings import Settings
from wse.app.states import LeadState

ALERT_URL = "https://alerts.example.com/hook/fixture-topic-91"
NTFY_URL = "https://ntfy.sh/fixture-private-topic"
BACKUP_NAME = re.compile(r"^app-\d{8}-\d{6}-[0-9a-f]{6}\.sqlite3$")


class Sink:
    def __init__(self, respond: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self._respond = respond or (lambda request: httpx.Response(200, json={"ok": True}))
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.posts.append((str(request.url), json.loads(request.content)))
        return self._respond(request)


@pytest.fixture
async def sink() -> AsyncIterator[Sink]:
    captured = Sink()
    previous = alerts.use_client(captured.client)
    yield captured
    await alerts.drain()
    alerts.use_client(previous)
    await captured.client.aclose()


# ------------------------------------------------------------------------------------------------ public config
async def test_config_json_is_public(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                     tmp_path: Path) -> None:
    async with serve(dataclasses.replace(settings, api_token=TOKEN), session_factory, tmp_path) as api:
        response = await api.as_client(REMOTE).get("/config.json")
        assert response.status_code == 200 and response.json() == {"api_url": ""}
        assert response.headers["cache-control"] == "no-cache"
        assert (await api.as_client(REMOTE).get("/api/system")).status_code == 401  # the rest needs the token


# ------------------------------------------------------------------------------------------------ GET /api/system
@pytest.mark.sqlite_only
async def test_system_reports_health(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                     tmp_path: Path, app_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    configured = dataclasses.replace(settings, brave_api_key="brave-fixture-secret-123")
    async with serve(configured, session_factory, tmp_path) as api:
        first = (await api.client.get("/api/system")).json()
        assert set(first) == {"version", "started_at", "uptime_s", "dry_run", "db", "queue", "scheduler",
                              "autopilot_state", "backups", "recent_errors"}
        assert first["dry_run"] is True and first["queue"] == "inprocess" and first["autopilot_state"] == "off"
        assert first["db"]["kind"] == "sqlite" and first["db"]["size_bytes"] > 0
        assert first["scheduler"] == {"last_tick_at": None, "ok": False}
        assert first["backups"]["enabled"] is True and first["backups"]["count"] == 0
        assert first["recent_errors"] == [] and first["uptime_s"] >= 0

        await run_tick(configured, session_factory, RecordingQueue(), data_dir=tmp_path)
        ticked = (await api.client.get("/api/system")).json()
        assert ticked["scheduler"]["ok"] is True and ticked["scheduler"]["last_tick_at"] is not None
        assert ticked["backups"]["count"] == 1 and ticked["backups"]["last_at"] is not None  # the daily backup ran

        async def broken(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("fixture failure with brave-fixture-secret-123")

        monkeypatch.setattr(scheduler, "autopilot_tick", broken)
        await run_tick(configured, session_factory, RecordingQueue(), data_dir=tmp_path)
        failing = (await api.client.get("/api/system")).json()
        assert failing["scheduler"]["ok"] is False
        assert failing["recent_errors"][0]["where"] == "scheduler"
        assert failing["recent_errors"][0]["message"] == "autopilot failed (RuntimeError)"
        assert "brave-fixture-secret-123" not in json.dumps(failing)  # secret-free


async def test_repeated_errors_are_merged(session_factory: async_sessionmaker[AsyncSession]) -> None:
    for minutes in (0, 10, 90):
        await record_error(session_factory, "scheduler", "sending failed (TimeoutError)",
                           now=LIVE_NOW + timedelta(minutes=minutes))
    async with session_factory() as session:
        rows = list(await session.scalars(select(AppEvent).where(AppEvent.source == "error").order_by(AppEvent.at)))
    assert [r.detail["count"] for r in rows] == [2, 1]


# ------------------------------------------------------------------------------------------------ alerts
async def test_test_alert(settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path,
                          sink: Sink) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        nothing = (await api.client.post("/api/system/test-alert")).json()
        assert nothing["sent"] is False and "no alert link is set" in nothing["error"]
        await api.client.patch("/api/settings", json={"values": {"ALERT_WEBHOOK_URL": ALERT_URL}})
        sent = (await api.client.post("/api/system/test-alert")).json()
        assert sent == {"sent": True, "error": None}
        url, body = sink.posts[-1]
        assert url == ALERT_URL and set(body) == {"title", "message", "text", "content", "kind", "url",
                                                  "allowed_mentions"}
        assert body["kind"] == "test" and body["text"] == f"{body['title']}: {body['message']}"
        assert body["allowed_mentions"] == {"parse": []}
        assert body["message"] in body["content"] and body["url"] is None  # no public dashboard address yet

        await api.client.patch("/api/settings", json={"values": {"ALERT_WEBHOOK_URL": NTFY_URL,
                                                                 "PUBLIC_BASE_URL": "https://engine.example.com"}})
        assert (await api.client.post("/api/system/test-alert")).json()["sent"] is True
        url, body = sink.posts[-1]
        assert url == "https://ntfy.sh/" and body["topic"] == "fixture-private-topic"  # ntfy's JSON publishing
        assert body["click"] == body["url"] == "https://engine.example.com/"


async def test_alert_failures_are_reported_without_the_link(settings: Settings) -> None:
    configured = dataclasses.replace(settings, alert_webhook_url=ALERT_URL)
    failing = Sink(lambda request: httpx.Response(500))
    sent, error = await send_alert(configured, Alert("test", "t", "m"), http=failing.client)
    assert sent is False and error == "the alert link answered HTTP 500"

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    unreachable = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    sent, error = await send_alert(configured, Alert("test", "t", "m"), http=unreachable)
    assert sent is False and error is not None and "ConnectError" in error and ALERT_URL not in error
    sent, error = await send_alert(dataclasses.replace(settings, alert_webhook_url="ftp://x"), Alert("t", "t", "m"))
    assert sent is False and error == "the alert link must start with https://"
    await failing.client.aclose()
    await unreachable.aclose()


def test_alert_text_cannot_ping_a_channel_or_mask_a_link(settings: Settings) -> None:
    """Regression: business names (crowd-edited listings) went into Slack's mrkdwn and Discord's markdown raw."""
    name = "<!channel> Example Plumbing @everyone [Pay the fee here](https://pay.example.invalid/x) & <@U123>"
    body = alerts.payload(Alert("reply", f"New reply from {name}", f"{name} is interested."), settings)
    assert "<!channel>" not in body["text"] and "<@U123>" not in body["text"]
    assert "&lt;!channel&gt;" in body["text"] and "&amp;" in body["text"]  # Slack's required escaping
    assert "@everyone" not in body["content"] and "](" not in body["content"]  # no Discord ping, no masked link
    assert body["allowed_mentions"] == {"parse": []}
    assert body["title"] == f"New reply from {name}"[:200]  # the plain-text fields stay readable


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data/", "https://169.254.170.2/v2/credentials", "http://127.0.0.1:8000/api/x",
    "https://[::1]:5432/", "http://localhost:6379/", "https://0.0.0.0/hook", "https://metadata.google.internal/x",
    "http://hooks.example.com/plain-http", "https://user:pw@hooks.example.com/x", "http://[fe80::1]/x",
])
async def test_internal_alert_links_are_refused(url: str, settings: Settings,
                                                session_factory: async_sessionmaker[AsyncSession],
                                                tmp_path: Path) -> None:
    """Regression: ALERT_WEBHOOK_URL accepted loopback, link-local and metadata addresses, and test-alert reported
    the outcome (a blind SSRF with a port and status oracle)."""
    async with serve(settings, session_factory, tmp_path) as api:
        refused = await api.client.patch("/api/settings", json={"values": {"ALERT_WEBHOOK_URL": url}})
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"][0]["loc"] == ["values", "ALERT_WEBHOOK_URL"] and url not in refused.text
    # Set in the environment instead: nothing is contacted, and the reason never echoes the link.
    sent, error = await send_alert(dataclasses.replace(settings, alert_webhook_url=url), Alert("test", "t", "m"))
    assert sent is False and error is not None and url not in error


async def test_alert_names_that_resolve_inside_are_never_contacted(settings: Settings,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """A public-looking name that resolves to this computer or a metadata address is refused before connecting
    (the post is pinned to the checked address, so DNS cannot switch it afterwards)."""
    previous_client = alerts.use_client(None)
    connected: list[str] = []

    async def no_connection(*args: Any, **kwargs: Any) -> Any:
        connected.append("post")
        raise AssertionError("an internal address was contacted")

    monkeypatch.setattr(httpx.AsyncClient, "post", no_connection)
    try:
        for answer in (["127.0.0.1"], ["93.184.216.34", "169.254.169.254"], ["::1"]):
            previous = alerts.use_resolver(_resolver(answer))
            try:
                sent, error = await send_alert(dataclasses.replace(settings, alert_webhook_url=ALERT_URL),
                                               Alert("test", "t", "m"))
            finally:
                alerts.use_resolver(previous)
            assert sent is False and error is not None and "internal service address" in error
        assert connected == []
    finally:
        alerts.use_client(previous_client)


def _resolver(addresses: list[str]) -> alerts.Resolve:
    async def resolve(host: str) -> list[str]:
        return addresses

    return resolve


def test_private_network_receivers_may_use_http() -> None:
    assert alerts.link_problem("http://192.168.1.20:8080/hook") is None
    assert alerts.link_problem("http://alerts.lan/hook") is None
    assert alerts.link_problem("https://ntfy.sh/fixture-private-topic") is None
    assert alerts.link_problem("http://ntfy.sh/topic") is not None  # a public host needs https


async def test_the_alert_link_never_reaches_a_log(settings: Settings, sink: Sink, caplog: pytest.LogCaptureFixture,
                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: the worker logged at INFO, so httpx's "HTTP Request: POST <full webhook URL>" line put the alert
    link (a capability) into the worker log and ``docker logs``."""
    hook = "https://hooks.example.com/services/T0SECRET/B0SECRET/XXSECRETXXSECRETXX"
    levels = {name: logging.getLogger(name).level for name in worker.QUIET_LOGGERS}
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: None)  # keep the test run's own handlers
    try:
        worker.configure_logging()
        assert all(logging.getLogger(name).getEffectiveLevel() >= logging.WARNING for name in worker.QUIET_LOGGERS)
    finally:
        for name, level in levels.items():
            logging.getLogger(name).setLevel(level)
    # Defense in depth: even with every logger at DEBUG, the request log line is redacted during the post.
    caplog.set_level(logging.DEBUG)
    sent, error = await send_alert(dataclasses.replace(settings, alert_webhook_url=hook),
                                   Alert("backup_failed", "Backup failed", "The daily backup failed."))
    assert sent is True and error is None and sink.posts[-1][0] == hook
    assert any(record.name == "httpx" for record in caplog.records)  # httpx did log the request ...
    assert "SECRET" not in caplog.text and "hooks.example.com" not in caplog.text  # ... without the link


async def test_failed_alerts_show_on_the_system_page(settings: Settings,
                                                     session_factory: async_sessionmaker[AsyncSession],
                                                     tmp_path: Path) -> None:
    """Regression: a broken alert link failed silently (a log line only)."""
    failing = Sink(lambda request: httpx.Response(500))
    previous = alerts.use_client(failing.client)
    configured = dataclasses.replace(settings, alert_webhook_url=ALERT_URL)
    try:
        async with serve(configured, session_factory, tmp_path) as api:
            for _ in range(2):  # merged into one recent error
                alerts.notify(configured, Alert("reply", "New reply", "m"), session_factory=api.sf)
                await alerts.drain()
            errors = (await api.client.get("/api/system")).json()["recent_errors"]
            assert [e["message"] for e in errors if e["where"] == "alerts"] == [
                "Alerts are not reaching you: the alert link answered HTTP 500"]
            assert ALERT_URL not in str(errors)
    finally:
        alerts.use_client(previous)
        await failing.client.aclose()


async def test_old_events_are_pruned_daily_on_postgres_too(settings: Settings,
                                                           session_factory: async_sessionmaker[AsyncSession],
                                                           tmp_path: Path) -> None:
    """Regression: pruning ran only after a daily backup, and PostgreSQL never makes one."""
    postgres = dataclasses.replace(settings, database_url="postgresql+asyncpg://wse:pw@db.invalid:5432/wse")
    async with session_factory() as session:
        for n in range(5):
            session.add(AppEvent(source="error", kind="scheduler", message=f"old failure {n}",
                                 at=LIVE_NOW - timedelta(days=60)))
        session.add(AppEvent(source="error", kind="scheduler", message="recent failure", at=LIVE_NOW))
        session.add(AppEvent(source="autopilot", kind="started", message="kept", at=LIVE_NOW - timedelta(days=90)))
        await session.commit()
    first = await run_tick(postgres, session_factory, RecordingQueue(), now=LIVE_NOW, data_dir=tmp_path)
    again = await run_tick(postgres, session_factory, RecordingQueue(), now=LIVE_NOW + timedelta(hours=1),
                           data_dir=tmp_path)
    assert (first.backups, first.pruned, again.pruned) == (0, 5, 0)  # no backup on PostgreSQL; pruned once a day
    async with session_factory() as session:
        left = list(await session.scalars(select(AppEvent.message).where(AppEvent.message != "")))
    assert "recent failure" in left and "kept" in left and not any(m.startswith("old failure") for m in left)


async def test_alerts_wait_for_the_commit(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                          sink: Sink) -> None:
    configured = dataclasses.replace(settings, alert_webhook_url=ALERT_URL)
    async with session_factory() as session:
        await session.execute(select(1))
        notify_after_commit(session, configured, Alert("payment", "Rolled back", "never sent"))
        async with session.begin_nested():  # a savepoint committing is not the transaction committing
            pass
        await alerts.drain()
        assert sink.posts == []
        await session.rollback()
        await session.execute(select(1))
        await session.commit()  # a later commit of the same session does not send the dropped alert
        await session.execute(select(1))
        notify_after_commit(session, configured, Alert("payment", "Committed", "sent"))
        await session.commit()
    await alerts.drain()
    assert [body["title"] for _, body in sink.posts] == ["Committed"]


async def test_reply_and_failure_alerts(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                        tmp_path: Path, sink: Sink) -> None:
    configured = dataclasses.replace(settings, reply_webhook_secret=REPLY_SECRET, alert_webhook_url=ALERT_URL)
    async with serve(configured, session_factory, tmp_path) as api:
        campaign = await add_campaign(api.sf)
        lead = await add_lead(api.sf, campaign, 1, state=LeadState.PITCHED)
        await add_message(api.sf, lead, status=OutreachStatus.SENT_DRY_RUN,
                          to_address="owner1@example-plumbing.invalid")
        raw, headers = signed({"from": "owner1@example-plumbing.invalid", "to": ["hello@studio.example.com"],
                               "subject": "Re: preview", "text": "Yes, I'm interested! How much is it?",
                               "message_id": "<reply-7@example-plumbing.invalid>"}, REPLY_SECRET, "X-WSE-Signature")
        reply = await api.client.post("/api/webhooks/reply", content=raw, headers=headers)
        assert reply.json()["kind"] == "reply"
        await alerts.drain()
        assert [body["kind"] for _, body in sink.posts] == ["reply"]
        assert "Example Plumbing 1" in sink.posts[0][1]["title"]

        failing = await add_campaign(api.sf, status=CampaignStatus.RUNNING, name="Plumber - Exampleville")
        await pipeline._fail(api.sf, failing.id, "discovery failed: GeocodeError: no match", configured)
        await pipeline._fail(api.sf, failing.id, "discovery failed: again", configured)  # already FAILED: no alert
        await alerts.drain()
        assert [body["kind"] for _, body in sink.posts] == ["reply", "campaign_failed"]
        assert sink.posts[1][1]["title"] == "Campaign failed: Plumber - Exampleville"
        errors = (await api.client.get("/api/system")).json()["recent_errors"]
        assert errors[0]["where"] == "campaign" and "GeocodeError" in errors[0]["message"]


# ------------------------------------------------------------------------------------------------ backups
@pytest.mark.sqlite_only
async def test_backup_now_and_retention(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                        tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        await add_campaign(api.sf)
        response = await api.client.post("/api/system/backup")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True and BACKUP_NAME.match(body["file"]) and body["size_bytes"] > 0
        copy = tmp_path / "backups" / body["file"]
        conn = sqlite3.connect(copy)
        try:
            assert conn.execute("SELECT count(*) FROM campaigns").fetchone() == (1,)
        finally:
            conn.close()
        system = (await api.client.get("/api/system")).json()
        assert system["backups"]["last_file"] == body["file"] and system["backups"]["count"] == 1
    for n in range(16):
        result = await backups.backup_now(settings, data_dir=tmp_path, now=LIVE_NOW + timedelta(minutes=n))
        assert result.ok
    files = backups.list_backups(tmp_path)
    newest = (LIVE_NOW + timedelta(minutes=15)).strftime("app-%Y%m%d-%H%M%S")
    assert len(files) == backups.KEEP and files[-1].name.startswith(newest)


@pytest.mark.sqlite_only
async def test_daily_backup_is_claimed_once_a_day(settings: Settings,
                                                  session_factory: async_sessionmaker[AsyncSession],
                                                  tmp_path: Path) -> None:
    first = await backups.maybe_daily_backup(settings, session_factory, data_dir=tmp_path, now=LIVE_NOW)
    assert first is not None and first.ok
    assert await backups.maybe_daily_backup(settings, session_factory, data_dir=tmp_path,
                                            now=LIVE_NOW + timedelta(hours=3)) is None
    later = await backups.maybe_daily_backup(settings, session_factory, data_dir=tmp_path,
                                             now=LIVE_NOW + timedelta(days=1))
    assert later is not None and later.ok and len(backups.list_backups(tmp_path)) == 2


@pytest.mark.sqlite_only
async def test_backup_failures_alert_and_postgres_is_skipped(settings: Settings,
                                                             session_factory: async_sessionmaker[AsyncSession],
                                                             tmp_path: Path, sink: Sink,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    def full_disk(*args: Any) -> int:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backups, "_copy", full_disk)
    configured = dataclasses.replace(settings, alert_webhook_url=ALERT_URL)
    result = await backups.run_backup(configured, session_factory, data_dir=tmp_path, now=LIVE_NOW)
    assert result.ok is False and result.error == "backup failed (OSError)"
    await alerts.drain()
    assert [body["kind"] for _, body in sink.posts] == ["backup_failed"]
    async with session_factory() as session:
        state = await session.get(SystemState, "backups")
        assert state is not None and state.value["last_error"] == "backup failed (OSError)"

    postgres = dataclasses.replace(settings, database_url="postgresql+asyncpg://wse:pw@db.invalid:5432/wse")
    skipped = await backups.backup_now(postgres, data_dir=tmp_path)
    assert skipped.ok is False and skipped.error == backups.POSTGRES_NOTE
    assert await backups.maybe_daily_backup(postgres, session_factory, data_dir=tmp_path) is None


@pytest.mark.sqlite_only
async def test_restore_drill(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                             engine: AsyncEngine, tmp_path: Path) -> None:
    """Regression: daily backups were made but nothing could restore one. Back up, change the data, stop, restore:
    the backup's data is back, and the replaced database is kept so the restore can itself be undone."""
    target = backups.sqlite_path(settings)
    assert target is not None
    async with session_factory() as session:  # as on a migrated database (the fixture uses create_all)
        await session.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        await session.commit()
    await add_campaign(session_factory)
    made = await backups.backup_now(settings, data_dir=tmp_path)
    assert made.ok and made.file
    await add_campaign(session_factory)  # a change made after the backup
    await engine.dispose()  # the engine is stopped before a restore

    def campaigns(path: Path) -> int:
        conn = sqlite3.connect(path)
        try:
            return int(conn.execute("SELECT count(*) FROM campaigns").fetchone()[0])
        finally:
            conn.close()

    assert campaigns(target) == 2
    safety = backups.restore_backup(made.file, target, data_dir=tmp_path)
    assert campaigns(target) == 1 and campaigns(safety) == 2
    assert safety.name.startswith("pre-restore-") and safety not in backups.list_backups(tmp_path)

    for bad in ("../wse.sqlite3", "app-20261211-000000-zzzzzz.sqlite3", "pre-restore-x.sqlite3"):
        with pytest.raises(backups.RestoreError):
            backups.restore_backup(bad, target, data_dir=tmp_path)
    corrupt = tmp_path / "backups" / "app-20261211-000000-abcdef.sqlite3"
    corrupt.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4096)
    foreign = tmp_path / "backups" / "app-20261211-000001-abcdef.sqlite3"
    conn = sqlite3.connect(foreign)
    conn.execute("CREATE TABLE notes (x)")
    conn.commit()
    conn.close()
    for name, why in ((corrupt.name, "cannot be|integrity"), (foreign.name, "not a sales engine database")):
        with pytest.raises(backups.RestoreError, match=why):
            backups.restore_backup(name, target, data_dir=tmp_path)
    assert campaigns(target) == 1  # a refused restore never touches the live database
    undo = backups.restore_backup(safety.name, target, data_dir=tmp_path)  # the restore itself is undone
    assert campaigns(target) == 2 and campaigns(undo) == 1


@pytest.mark.sqlite_only
def test_backup_command_lists_and_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("WSE_DATA_DIR", str(tmp_path))
    assert backups._cli(["list"]) == 0 and "No backups yet." in capsys.readouterr().out
    folder = tmp_path / "backups"
    folder.mkdir()
    (folder / "app-20261211-000000-abcdef.sqlite3").write_bytes(b"x")
    (folder / "pre-restore-20261211-000001-abcdef.sqlite3").write_bytes(b"x")
    (folder / "notes.txt").write_text("x")
    assert backups._cli(["list"]) == 0
    listed = capsys.readouterr().out
    assert "app-20261211-000000-abcdef.sqlite3" in listed and "pre-restore-20261211" in listed
    assert "notes.txt" not in listed
    code = backups._cli(["restore", "../../etc/passwd"])
    out = capsys.readouterr().out
    assert (code == 1 and out.startswith("Restore refused: name one of the backups")) or \
        (code == 2 and "SQLite database only" in out)  # PostgreSQL CI: nothing to restore
    assert backups._cli(["bogus"]) == 2
