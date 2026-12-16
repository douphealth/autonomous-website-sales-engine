"""Phase 7 dashboard settings: layering, encryption at rest, write-only secrets, validation, the go-live gate, audit
rows, hot reload (API requests, other processes and jobs) and the setup checklist. Fully offline; fixture values only.
"""
from __future__ import annotations

import dataclasses
import logging
import os
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.app.test_phase6_api import TOKEN, serve
from wse import privacy
from wse.app import pipeline
from wse.app.alerts import record_alert_outcome
from wse.app.models import AppEvent, AppSetting
from wse.app.queue import JobContext
from wse.app.settings import (
    DASHBOARD_KEYS,
    DASHBOARD_SECRET_KEYS,
    LOCKED_KEYS,
    SECRET_FIELDS,
    Settings,
    apply_dashboard_values,
    parse_dashboard_value,
)
from wse.app.settings_store import (
    GROUPS,
    KEY_FILE_NAME,
    SecretKeyUnavailable,
    SettingsStore,
    derive_key,
    effective_settings,
    forget_cached_keys,
    secret_box,
)

BRAVE = "brave-fixture-key-7c1e"
SMTP_SECRET = "smtp-fixture-password-55"
ALERT_URL = "https://alerts.example.com/hook/fixture-topic-3b9"
BUSINESS = {"OPERATOR_BUSINESS_NAME": "Fixture Web Studio", "OPERATOR_SENDER_NAME": "Alex Fixture",
            "OPERATOR_POSTAL_ADDRESS": "100 Example Ave, Exampleville, OH 43215",
            "OPERATOR_REPLY_EMAIL": "hello@studio.example.com"}
GROUP_ORDER = ["business", "sending", "leads", "payments", "ai", "alerts", "safety", "advanced"]
SETUP_ORDER = ["business", "engine_online", "email", "better_leads", "payments", "booking", "ai", "alerts",
               "autopilot", "go_live"]


@pytest.fixture(autouse=True)
def _fresh_keys() -> Any:
    forget_cached_keys()
    yield
    forget_cached_keys()


def field_map(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f["key"]: f for group in doc["groups"] for f in group["fields"]}


# ------------------------------------------------------------------------------------------------ settings parsing
def test_new_settings_are_secret_and_parsed() -> None:
    s = Settings.from_env({"WSE_DOTENV": "", "ALERT_WEBHOOK_URL": ALERT_URL,
                           "SECRET_KEY": "k" * 4 + "0123456789abcdef"})
    assert s.alert_webhook_url == ALERT_URL and s.secret_key is not None
    assert {"alert_webhook_url", "secret_key"} <= SECRET_FIELDS
    assert ALERT_URL not in repr(s) and s.redacted()["alert_webhook_url"] == "<set>"
    for weak in ("short", "aaaaaaaaaaaaaaaaaaaaaaaa", "has a space 0123456789abc"):
        with pytest.raises(ValueError, match="SECRET_KEY") as refused:
            Settings.from_env({"WSE_DOTENV": "", "SECRET_KEY": weak})
        assert weak not in str(refused.value)


def test_dashboard_keys_and_layering(settings: Settings) -> None:
    assert set(DASHBOARD_KEYS) & LOCKED_KEYS == set()
    assert DASHBOARD_SECRET_KEYS <= set(DASHBOARD_KEYS)
    assert [g.key for g in GROUPS] == GROUP_ORDER
    assert parse_dashboard_value("DRY_RUN", "off") is False and parse_dashboard_value("SMTP_PORT", "465") == 465
    with pytest.raises(ValueError, match="DAILY_SEND_CAP"):
        parse_dashboard_value("DAILY_SEND_CAP", "-1")
    with pytest.raises(KeyError):
        parse_dashboard_value("DATABASE_URL", "sqlite://")
    layered = apply_dashboard_values(settings, {"PUBLIC_BASE_URL": "https://engine.example.com/", "DRY_RUN": "true",
                                                "BRAVE_API_KEY": BRAVE, "OPERATOR_SENDER_NAME": "  "})
    assert layered.public_base_url == "https://engine.example.com"
    assert layered.preview_base_url == "https://engine.example.com/preview/"  # derived like from_env does
    assert layered.brave_api_key == BRAVE and layered.operator_sender_name is None
    explicit = dataclasses.replace(settings, preview_base_url="https://cdn.example.com/p/")
    assert apply_dashboard_values(explicit, {"PUBLIC_BASE_URL": "https://e.example.com"}).preview_base_url == (
        "https://cdn.example.com/p/")
    assert apply_dashboard_values(settings, {}) is settings


# ------------------------------------------------------------------------------------------------ encryption
def test_key_file_is_created_owner_only_and_round_trips(settings: Settings, tmp_path: Path) -> None:
    data = tmp_path / "keydir"
    box = secret_box(settings, data)
    key_file = data / KEY_FILE_NAME
    assert key_file.is_file() and privacy.is_private(key_file)
    token = box.encrypt(BRAVE)
    assert BRAVE not in token and box.decrypt(token) == BRAVE
    forget_cached_keys()
    assert secret_box(settings, data).decrypt(token) == BRAVE  # the same key is read back
    # SECRET_KEY wins over the file, and a different key cannot read the old values.
    env_box = secret_box(dataclasses.replace(settings, secret_key="env-secret-fixture-0123456789"), data)
    assert env_box.source == "env" and derive_key("env-secret-fixture-0123456789") != key_file.read_bytes().strip()
    with pytest.raises(InvalidToken):
        env_box.decrypt(token)


def test_the_key_is_written_only_into_a_private_file(settings: Settings, tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: the key bytes were written before the file was made private (Windows ignores the 0o600 mode, so
    the file briefly carried the data directory's inherited permissions)."""
    real_restrict, real_private = privacy.restrict, privacy.is_private
    seen: list[tuple[str, int]] = []

    def restrict(path: Path) -> None:
        target = Path(path)
        seen.append((target.name, target.stat().st_size if target.is_file() else -1))
        real_restrict(target)

    monkeypatch.setattr(privacy, "restrict", restrict)
    box = secret_box(settings, tmp_path / "fresh")
    assert box.decrypt(box.encrypt(BRAVE)) == BRAVE
    assert seen and all(size <= 0 for _, size in seen), seen  # empty (or a folder) whenever it was restricted
    assert real_private(tmp_path / "fresh" / KEY_FILE_NAME)
    assert [p.name for p in (tmp_path / "fresh").iterdir()] == [KEY_FILE_NAME]  # no staging left behind


@pytest.mark.parametrize("problem", ["not_owned", "not_private"])
async def test_a_planted_key_file_is_refused(problem: str, settings: Settings,
                                             session_factory: async_sessionmaker[AsyncSession], tmp_path: Path,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: an existing secret.key was adopted whoever created it, so a key planted by another account
    would encrypt every secret saved later."""
    planted = Fernet.generate_key()
    (tmp_path / KEY_FILE_NAME).write_bytes(planted + b"\n")
    if problem == "not_owned":
        if os.name == "nt":
            monkeypatch.setattr(privacy, "owned_by_current_user", lambda path: False)
        else:
            other_account = int(getattr(os, "getuid")()) + 1  # noqa: B009 - POSIX only (mypy runs on Windows too)
            monkeypatch.setattr(os, "geteuid", lambda: other_account)
    elif os.name == "nt":
        monkeypatch.setattr(privacy, "is_private", lambda path: False)
    else:
        os.chmod(tmp_path / KEY_FILE_NAME, 0o644)
    with pytest.raises(SecretKeyUnavailable, match="another account" if problem == "not_owned" else "other accounts"):
        secret_box(settings, tmp_path)
    forget_cached_keys()
    async with serve(settings, session_factory, tmp_path) as api:
        refused = await api.client.patch("/api/settings", json={"values": {"RESEND_API_KEY": "re_fixture_key"}})
        assert refused.status_code == 422 and "secret.key" in refused.json()["detail"][0]["msg"]
        assert (await api.client.get("/api/settings")).json()["encryption"]["ready"] is False
    async with session_factory() as session:
        assert list(await session.scalars(select(AppSetting))) == []  # nothing was encrypted with the planted key
    assert (tmp_path / KEY_FILE_NAME).read_bytes().strip() == planted  # left for the owner to inspect


# ------------------------------------------------------------------------------------------------ the API
async def test_settings_document_shape(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                       tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        response = await api.client.get("/api/settings")
        assert response.status_code == 200, response.text
        doc = response.json()
        assert [g["key"] for g in doc["groups"]] == GROUP_ORDER
        assert [g["title"] for g in doc["groups"]][:2] == ["Your business", "Sending email"]
        fields = field_map(doc)
        assert set(fields) == set(DASHBOARD_KEYS)
        assert {g["key"]: [f["key"] for f in g["fields"]] for g in doc["groups"]}["safety"] == [
            "DRY_RUN", "REQUIRE_APPROVAL", "DAILY_SEND_CAP"]
        for key, spec in fields.items():
            assert set(spec) == {"key", "label", "type", "value", "configured", "source", "help", "placeholder",
                                 "options", "required_for"}
            if key in DASHBOARD_SECRET_KEYS:
                assert spec["type"] == "secret" and spec["value"] is None
        assert fields["DRY_RUN"] == {**fields["DRY_RUN"], "value": True, "source": "default", "type": "bool"}
        assert fields["LLM_PROVIDER"]["options"][0] == {"value": "auto", "label": "Automatic"}
        assert doc["encryption"] == {"ready": True, "key_source": "file"}
        assert not (tmp_path / KEY_FILE_NAME).exists()  # created on first use, not by reading the page


async def test_save_secrets_and_business_details(settings: Settings,
                                                 session_factory: async_sessionmaker[AsyncSession], tmp_path: Path,
                                                 caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    async with serve(settings, session_factory, tmp_path) as api:
        response = await api.client.patch("/api/settings", json={"values": {
            **BUSINESS, "BRAVE_API_KEY": BRAVE, "SMTP_PASSWORD": SMTP_SECRET, "ALERT_WEBHOOK_URL": ALERT_URL,
            "DAILY_SEND_CAP": 10, "REQUIRE_APPROVAL": True}})
        assert response.status_code == 200, response.text
        fields = field_map(response.json())
        assert fields["BRAVE_API_KEY"] == {**fields["BRAVE_API_KEY"], "value": None, "configured": True,
                                           "source": "dashboard"}
        assert fields["OPERATOR_BUSINESS_NAME"]["value"] == "Fixture Web Studio"
        assert fields["DAILY_SEND_CAP"]["value"] == 10 and fields["DAILY_SEND_CAP"]["source"] == "dashboard"
        assert fields["SERPER_API_KEY"]["configured"] is False
        assert (tmp_path / KEY_FILE_NAME).is_file() and privacy.is_private(tmp_path / KEY_FILE_NAME)

        everything = response.text + (await api.client.get("/api/settings")).text
        everything += (await api.client.get("/api/config")).text + (await api.client.get("/api/setup")).text
        async with session_factory() as session:
            rows = {row.key: row for row in await session.scalars(select(AppSetting))}
            audits = list(await session.scalars(select(AppEvent).where(AppEvent.source == "audit")))
        for secret in (BRAVE, SMTP_SECRET, ALERT_URL):
            assert secret not in everything and secret not in caplog.text  # never returned, never logged
            assert all(secret not in row.value for row in rows.values())  # encrypted at rest
            assert all(secret not in (a.message + repr(a.detail) + repr(a.keys)) for a in audits)
        assert rows["BRAVE_API_KEY"].is_secret and not rows["OPERATOR_BUSINESS_NAME"].is_secret
        assert rows["OPERATOR_BUSINESS_NAME"].value == "Fixture Web Studio"
        assert len(audits) == 1 and audits[0].keys == sorted(
            [*BUSINESS, "BRAVE_API_KEY", "SMTP_PASSWORD", "ALERT_WEBHOOK_URL", "DAILY_SEND_CAP", "REQUIRE_APPROVAL"])
        assert "Fixture Web Studio" not in audits[0].message  # keys only, never values

        # Saving the same plain value again writes nothing new; null removes a value.
        again = await api.client.patch("/api/settings",
                                       json={"values": {"OPERATOR_BUSINESS_NAME": "Fixture Web Studio"}})
        assert again.status_code == 200
        removed = await api.client.patch("/api/settings",
                                         json={"values": {"BRAVE_API_KEY": None, "DAILY_SEND_CAP": ""}})
        fields = field_map(removed.json())
        assert fields["BRAVE_API_KEY"]["configured"] is False and fields["BRAVE_API_KEY"]["source"] == "default"
        assert fields["DAILY_SEND_CAP"] == {**fields["DAILY_SEND_CAP"], "value": 25, "source": "default"}
        async with session_factory() as session:
            audits = list(await session.scalars(select(AppEvent).where(AppEvent.source == "audit")
                                                .order_by(AppEvent.at)))
        assert [a.keys for a in audits] == [audits[0].keys, ["BRAVE_API_KEY", "DAILY_SEND_CAP"]]
        assert audits[1].detail["removed"] == ["BRAVE_API_KEY", "DAILY_SEND_CAP"]


async def test_environment_values_show_their_source(settings: Settings,
                                                    session_factory: async_sessionmaker[AsyncSession],
                                                    tmp_path: Path) -> None:
    configured = dataclasses.replace(settings, serper_api_key="serper-env-fixture", operator_sender_name="Env Name")
    async with serve(configured, session_factory, tmp_path) as api:
        fields = field_map((await api.client.get("/api/settings")).json())
        assert fields["SERPER_API_KEY"] == {**fields["SERPER_API_KEY"], "configured": True, "source": "environment",
                                            "value": None}
        assert fields["OPERATOR_SENDER_NAME"]["value"] == "Env Name"
        # The dashboard wins over the environment, and removing it falls back to the environment's value.
        over = await api.client.patch("/api/settings", json={"values": {"OPERATOR_SENDER_NAME": "Dash Name"}})
        assert field_map(over.json())["OPERATOR_SENDER_NAME"]["value"] == "Dash Name"
        back = await api.client.patch("/api/settings", json={"values": {"OPERATOR_SENDER_NAME": None}})
        assert field_map(back.json())["OPERATOR_SENDER_NAME"] == {
            **field_map(back.json())["OPERATOR_SENDER_NAME"], "value": "Env Name", "source": "environment"}


@pytest.mark.parametrize(("values", "key", "fragment"), [
    ({"NOPE": "x"}, "NOPE", "is not a setting"),
    ({"API_TOKEN": TOKEN}, "API_TOKEN", "environment"),
    ({"DATABASE_URL": "sqlite://"}, "DATABASE_URL", "environment"),
    ({"CORS_ORIGINS": "https://x.example.com"}, "CORS_ORIGINS", "environment"),
    ({"SECRET_KEY": "x" * 40}, "SECRET_KEY", "environment"),
    ({"DRY_RUN": "maybe"}, "DRY_RUN", "DRY_RUN"),
    ({"DRY_RUN": 1}, "DRY_RUN", "not a number"),
    ({"DAILY_SEND_CAP": "lots"}, "DAILY_SEND_CAP", "integer"),
    ({"DAILY_SEND_CAP": 2.5}, "DAILY_SEND_CAP", "whole number"),
    ({"SMTP_PORT": 70000}, "SMTP_PORT", "65535"),
    ({"PUBLIC_BASE_URL": "engine.example.com"}, "PUBLIC_BASE_URL", "https://"),
    ({"STRIPE_PAYMENT_LINK": "http://buy.example.com/x"}, "STRIPE_PAYMENT_LINK", "https://"),
    ({"ALERT_WEBHOOK_URL": "ntfy.sh/topic"}, "ALERT_WEBHOOK_URL", "https://"),
    ({"OPERATOR_REPLY_EMAIL": "not an email"}, "OPERATOR_REPLY_EMAIL", "email address"),
    ({"OPERATOR_BUSINESS_NAME": True}, "OPERATOR_BUSINESS_NAME", "text"),
    ({"OPERATOR_BUSINESS_NAME": "line one\nline two"}, "OPERATOR_BUSINESS_NAME", "single line"),
    ({"LLM_PROVIDER": "gemini"}, "LLM_PROVIDER", "LLM_PROVIDER"),
    ({"OPERATOR_POSTAL_ADDRESS": "x" * 2001}, "OPERATOR_POSTAL_ADDRESS", "2000"),
])
async def test_invalid_values_are_refused_with_422(values: dict[str, Any], key: str, fragment: str,
                                                   settings: Settings,
                                                   session_factory: async_sessionmaker[AsyncSession],
                                                   tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        response = await api.client.patch("/api/settings", json={"values": {**values, "OPERATOR_SENDER_NAME": "Ok"}})
        assert response.status_code == 422, response.text
        detail = response.json()["detail"]
        assert [e["loc"] for e in detail] == [["values", key]]
        assert fragment in detail[0]["msg"]
        async with session_factory() as session:  # nothing of a refused request is saved
            assert list(await session.scalars(select(AppSetting))) == []


async def test_secret_values_are_never_echoed_in_errors(settings: Settings,
                                                        session_factory: async_sessionmaker[AsyncSession],
                                                        tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        response = await api.client.patch("/api/settings", json={"values": {"BRAVE_API_KEY": BRAVE + "\x01"}})
        assert response.status_code == 422 and BRAVE not in response.text
        assert (await api.client.patch("/api/settings", json={"other": {}})).status_code == 422


async def test_going_live_needs_every_blocker_cleared(settings: Settings,
                                                      session_factory: async_sessionmaker[AsyncSession],
                                                      tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        refused = await api.client.patch("/api/settings", json={"values": {"DRY_RUN": False}})
        assert refused.status_code == 409, refused.text
        body = refused.json()
        assert body["detail"] and any("OPERATOR_BUSINESS_NAME" in b for b in body["blockers"])
        assert not any(b.startswith("DRY_RUN") for b in body["blockers"])
        assert (await api.client.get("/api/config")).json()["dry_run"] is True
        # Everything live sending needs, applied in the same request: allowed.
        ready = await api.client.patch("/api/settings", json={"values": {
            **BUSINESS, "SMTP_HOST": "smtp.example.com", "IMAP_HOST": "imap.example.com",
            "REPLY_WEBHOOK_SECRET": "fixture-reply-secret-0042",
            "PUBLIC_BASE_URL": "https://engine.example.com", "DRY_RUN": False}})
        assert ready.status_code == 200, ready.text
        assert field_map(ready.json())["DRY_RUN"]["value"] is False
        config = (await api.client.get("/api/config")).json()
        assert config["dry_run"] is False and config["live_ready"] is True
        # Back to practice mode is always allowed; going live again with a blocker is not.
        assert (await api.client.patch("/api/settings", json={"values": {"DRY_RUN": True}})).status_code == 200
        blocked = await api.client.patch("/api/settings", json={"values": {
            "DRY_RUN": False, "PUBLIC_BASE_URL": "http://localhost:8000"}})
        assert blocked.status_code == 409 and any("PUBLIC_BASE_URL" in b for b in blocked.json()["blockers"])
        assert (await api.client.get("/api/config")).json()["dry_run"] is True


async def test_environment_live_is_also_checked_when_a_dashboard_value_is_removed(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    env_live = dataclasses.replace(settings, dry_run=False)
    async with serve(env_live, session_factory, tmp_path) as api:
        assert (await api.client.patch("/api/settings", json={"values": {"DRY_RUN": True}})).status_code == 200
        removal = await api.client.patch("/api/settings", json={"values": {"DRY_RUN": None}})
        assert removal.status_code == 409  # removing it would turn practice mode off with blockers open


# ------------------------------------------------------------------------------------------------ hot reload
async def test_changes_apply_without_a_restart(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                               tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        before = (await api.client.get("/api/config")).json()
        assert before["providers"]["brave"] is False
        setup = {i["key"]: i for i in (await api.client.get("/api/setup")).json()["items"]}
        assert setup["better_leads"]["status"] == "optional" and setup["business"]["status"] == "todo"

        saved = await api.client.patch("/api/settings", json={"values": {**BUSINESS, "BRAVE_API_KEY": BRAVE}})
        assert saved.status_code == 200
        after = (await api.client.get("/api/config")).json()
        assert after["providers"]["brave"] is True  # the same process sees it at once
        setup = {i["key"]: i for i in (await api.client.get("/api/setup")).json()["items"]}
        assert setup["better_leads"]["status"] == "done" and setup["business"]["status"] == "done"
        assert not any("OPERATOR_BUSINESS_NAME" in b for b in after["live_blockers"])

        # Another API process on the same database follows within its refresh interval.
        clock = [100.0]
        other = SettingsStore(settings, session_factory, data_dir=tmp_path, clock=lambda: clock[0])
        await other.maybe_refresh()
        assert other.current().brave_api_key == BRAVE
        await api.client.patch("/api/settings", json={"values": {"OPERATOR_SENDER_NAME": "Changed Name"}})
        clock[0] += 0.5
        assert (await other.maybe_refresh()).operator_sender_name == "Alex Fixture"  # still within 2 s
        clock[0] += 2.0
        assert (await other.maybe_refresh()).operator_sender_name == "Changed Name"

        # Jobs (in-process queue or the ARQ worker) read the values when they start.
        effective = await effective_settings(session_factory, settings, data_dir=tmp_path)
        assert effective.brave_api_key == BRAVE and effective.operator_business_name == "Fixture Web Studio"
        seen: list[Settings] = []

        async def fake_run(s: Settings, *args: Any, **kwargs: Any) -> pipeline.RunReport:
            seen.append(s)
            return pipeline.RunReport("0" * 32, status="missing")

        monkeypatch.setattr(pipeline, "run_campaign", fake_run)
        monkeypatch.setenv("WSE_DATA_DIR", str(tmp_path))
        ctx = JobContext(settings=settings, session_factory=session_factory, queue=api.queue)
        await pipeline.campaign_run(ctx, "0" * 32)
        assert seen[0].brave_api_key == BRAVE and seen[0].operator_sender_name == "Changed Name"


async def test_unreadable_secrets_count_as_missing(settings: Settings,
                                                   session_factory: async_sessionmaker[AsyncSession],
                                                   tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        await api.client.patch("/api/settings", json={"values": {"BRAVE_API_KEY": BRAVE, **BUSINESS}})
    (tmp_path / KEY_FILE_NAME).unlink()  # the key is lost (for example not restored with a backup)
    forget_cached_keys()
    async with serve(settings, session_factory, tmp_path) as api:
        fields = field_map((await api.client.get("/api/settings")).json())
        assert fields["BRAVE_API_KEY"]["configured"] is False
        assert fields["OPERATOR_BUSINESS_NAME"]["value"] == "Fixture Web Studio"  # plain values are unaffected
        errors = (await api.client.get("/api/system")).json()["recent_errors"]
        assert any("BRAVE_API_KEY" in e["message"] and e["where"] == "settings" for e in errors)
        assert BRAVE not in str(errors)
        # Entering it again works with a new key.
        assert (await api.client.patch("/api/settings", json={"values": {"BRAVE_API_KEY": BRAVE}})).status_code == 200
        assert field_map((await api.client.get("/api/settings")).json())["BRAVE_API_KEY"]["configured"] is True


# ------------------------------------------------------------------------------------------------ setup checklist
async def test_resend_alone_cannot_send_pitches(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                               tmp_path: Path) -> None:
    """Regression: the checklist called Resend the easiest way to send pitches and a Resend key cleared the go-live
    check, but Resend's policy forbids cold outreach (https://resend.com/legal/acceptable-use)."""
    async with serve(settings, session_factory, tmp_path) as api:
        await api.client.patch("/api/settings", json={"values": {
            **BUSINESS, "RESEND_API_KEY": "re_fixture_key",
            "REPLY_WEBHOOK_SECRET": "whsec_Zml4dHVyZS1yZXNlbmQtc2lnbmluZy1zZWNyZXQ=",
            "PUBLIC_BASE_URL": "https://engine.example.com"}})
        doc = (await api.client.get("/api/setup")).json()
        email = {i["key"]: i for i in doc["items"]}["email"]
        assert email["status"] == "todo" and "forbid cold email" in email["why"]
        assert "SMTP" in email["how"] and "Easiest: create a free Resend" not in email["how"]
        assert doc["live_ready"] is False and any("SMTP_HOST" in b for b in doc["live_blockers"])


async def test_setup_checklist(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                               tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        doc = (await api.client.get("/api/setup")).json()
        assert [i["key"] for i in doc["items"]] == SETUP_ORDER
        items = {i["key"]: i for i in doc["items"]}
        assert items["business"]["title"] == "Tell us about your business"
        assert items["engine_online"]["status"] == "warning" and "localhost" in items["engine_online"]["why"]
        assert items["email"]["status"] == "todo" and items["payments"]["status"] == "todo"
        assert "free checks" in items["better_leads"]["why"]
        assert items["alerts"]["status"] == "optional" and "ntfy" in items["alerts"]["how"]
        assert items["autopilot"]["status"] == "todo" and items["go_live"]["status"] == "todo"
        assert doc["live_ready"] is False and doc["live_blockers"]
        # The four optional steps not started are left out of the count (regression: they were counted, so a
        # finished engine showed "6 of 10" and a permanent "4 steps left" badge).
        assert doc["done"] == 0 and doc["total"] == 6 and doc["score"] == 0
        for item in doc["items"]:
            assert set(item) == {"key", "title", "status", "why", "how", "settings", "link"}
            assert set(item["settings"]) <= set(DASHBOARD_KEYS)
            assert item["link"] is None or item["link"].startswith("https://")
            # Regression: the texts sent the owner to a "Settings" page that does not exist.
            assert "Open Settings" not in item["how"] and "into Settings" not in item["how"]
            assert "(Settings" not in item["how"] and "in Settings," not in item["how"]

        await api.client.patch("/api/settings", json={"values": {
            **BUSINESS, "RESEND_API_KEY": "re_fixture_key", "REPLY_WEBHOOK_SECRET": "fixture-reply-secret-0042",
            "SMTP_HOST": "smtp.example.com", "SMTP_USER": "owner@studio.example.com",
            "SMTP_PASSWORD": "fixture-smtp-password", "IMAP_HOST": "imap.example.com",
            "PUBLIC_BASE_URL": "https://engine.example.com", "STRIPE_PAYMENT_LINK": "https://buy.stripe.com/test_x",
            "ALERT_WEBHOOK_URL": ALERT_URL}})
        await api.client.patch("/api/autopilot", json={"enabled": True, "regions": ["Austin, TX"],
                                                       "professions": ["plumber"]})
        doc = (await api.client.get("/api/setup")).json()
        items = {i["key"]: i for i in doc["items"]}
        assert items["business"]["status"] == "done" and items["engine_online"]["status"] == "done"
        assert items["alerts"]["status"] == "done"
        # Regression: a generated reply secret makes every Resend webhook call fail, so bounces, complaints and
        # unsubscribe replies never reached the engine; the step now says how to connect Resend's webhook.
        assert items["email"]["status"] == "warning" and "whsec_" in items["email"]["why"]
        assert "https://engine.example.com/api/webhooks/reply" in items["email"]["how"]
        assert "email.bounced" in items["email"]["how"] and "REPLY_WEBHOOK_SECRET" in items["email"]["settings"]
        assert items["payments"]["status"] == "warning"  # no webhook secret yet: payments are not recorded
        assert items["autopilot"]["status"] == "done"
        assert doc["live_ready"] is True and doc["live_blockers"] == []
        assert items["go_live"]["status"] == "todo" and "Practice mode (dry run)" in items["go_live"]["how"]
        assert doc["done"] == 4 and doc["total"] == 7 and doc["score"] == 57  # alerts started: now counted
        await api.client.patch("/api/settings", json={"values": {
            "REPLY_WEBHOOK_SECRET": "whsec_Zml4dHVyZS1yZXNlbmQtc2lnbmluZy1zZWNyZXQ=",
            "STRIPE_WEBHOOK_SECRET": "whsec_fixture_stripe", "DRY_RUN": False}})
        doc = (await api.client.get("/api/setup")).json()
        items = {i["key"]: i for i in doc["items"]}
        assert items["email"]["status"] == "done" and items["go_live"]["status"] == "done"
        assert doc["score"] == 100 and doc["done"] == doc["total"] == 7  # nothing left: no badge


async def test_setup_warns_about_an_unused_search_key_and_failing_alerts(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession], tmp_path: Path) -> None:
    """Regression: with the default autopilot budget ($0) a saved Brave key is never used, yet Setup said done;
    alerts that stopped arriving were invisible."""
    async with serve(settings, session_factory, tmp_path) as api:
        await api.client.patch("/api/settings", json={"values": {"BRAVE_API_KEY": BRAVE,
                                                                 "ALERT_WEBHOOK_URL": ALERT_URL}})
        await api.client.patch("/api/autopilot", json={"enabled": True, "regions": ["78701"],
                                                       "professions": ["plumber"]})
        items = {i["key"]: i for i in (await api.client.get("/api/setup")).json()["items"]}
        assert items["better_leads"]["status"] == "warning" and "budget" in items["better_leads"]["why"]
        await api.client.patch("/api/autopilot", json={"paid_budget_usd_per_day": 1})
        items = {i["key"]: i for i in (await api.client.get("/api/setup")).json()["items"]}
        assert items["better_leads"]["status"] == "done"

        await record_alert_outcome(session_factory, False, "the alert link answered HTTP 410")
        doc = (await api.client.get("/api/setup")).json()
        items = {i["key"]: i for i in doc["items"]}
        assert items["alerts"]["status"] == "warning" and "HTTP 410" in items["alerts"]["why"]
        assert doc["total"] - doc["done"] >= 1 and ALERT_URL not in str(doc)
        await record_alert_outcome(session_factory, True, None)  # a test alert got through
        items = {i["key"]: i for i in (await api.client.get("/api/setup")).json()["items"]}
        assert items["alerts"]["status"] == "done"


async def test_the_safety_switch_has_one_name(settings: Settings, session_factory: async_sessionmaker[AsyncSession],
                                              tmp_path: Path) -> None:
    async with serve(settings, session_factory, tmp_path) as api:
        fields = field_map((await api.client.get("/api/settings")).json())
        assert fields["DRY_RUN"]["label"] == "Practice mode (dry run)"
        blockers = (await api.client.get("/api/setup")).json()
        go_live = next(i for i in blockers["items"] if i["key"] == "go_live")
        assert "Practice mode (dry run)" in go_live["how"] and "whsec_" in go_live["how"]
