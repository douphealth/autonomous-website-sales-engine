"""Phase 1: settings, models, lead state machine, job queues, worker adapter and migrations.

Synthetic data only (see tests/app/factories.py). No network: Redis and PostgreSQL are replaced by
a fake ARQ pool and offline SQL rendering.
"""
from __future__ import annotations

import asyncio
import dataclasses
import io
import itertools
import logging
import os
import random
import unittest
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from arq.constants import job_key_prefix, result_key_prefix
from arq.worker import Function, Retry
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from wse import config as legacy_config
from wse.app import queue as q
from wse.app.models import (
    NAMING_CONVENTION,
    Base,
    BusinessLead,
    Campaign,
    CampaignStatus,
    Channel,
    ConversionEvent,
    ConversionKind,
    GeocodeCache,
    LeadTransition,
    OutreachMessage,
    OutreachStatus,
    PreviewSite,
    StrEnumType,
    Suppression,
    SuppressionKind,
    UTCDateTime,
    VerificationEvidence,
    WebsiteStatus,
)
from wse.app.settings import (
    DEFAULT_USER_AGENT,
    SECRET_FIELDS,
    Settings,
    get_settings,
    mask_url_password,
    parse_dotenv,
    reset_settings_cache,
)
from wse.app.states import (
    ALLOWED,
    SELF_LOOPS,
    TERMINAL,
    InvalidTransition,
    LeadState,
    ReasonCode,
    can_transition,
    is_terminal,
    transition,
)

from .conftest import sqlite_url
from .factories import make_campaign, make_lead

ROOT = Path(__file__).resolve().parents[2]
S = LeadState
R = ReasonCode
NO_DOTENV = {"WSE_DOTENV": ""}
ARQ_JOB_KEY: str = job_key_prefix
ARQ_RESULT_KEY: str = result_key_prefix


async def wait_until(predicate: Callable[[], bool], within_s: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within_s
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)


def current(lead: BusinessLead) -> BusinessLead:
    """Read attributes through a call so mypy does not carry narrowing across awaits that refresh the lead."""
    return lead


# --------------------------------------------------------------------------------------------
# settings
# --------------------------------------------------------------------------------------------
@pytest.mark.sqlite_only
def test_settings_defaults(app_env: Path) -> None:
    s = get_settings()
    assert s.dry_run is True
    assert s.require_approval is True
    assert (s.http_concurrency, s.dns_concurrency, s.worker_concurrency) == (32, 64, 8)
    assert (s.http_timeout_s, s.max_retries, s.backoff_base_s, s.daily_send_cap) == (8.0, 3, 0.5, 25)
    assert s.public_base_url == "http://localhost:8000"
    assert s.preview_base_url == "http://localhost:8000/preview/"
    assert s.nominatim_url == "https://nominatim.openstreetmap.org"
    assert s.nominatim_user_agent == DEFAULT_USER_AGENT == "wse-campaign-app/1.0 (self-hosted)"
    assert "@" not in s.nominatim_user_agent
    assert s.overture_release == legacy_config.OVERTURE_RELEASE
    assert s.redis_url is None
    assert s.llm_provider == "auto" and s.llm_model is None
    assert s.smtp_port == 587
    assert all(getattr(s, name) is None for name in SECRET_FIELDS)
    assert s.database_url == sqlite_url(app_env / "app.sqlite3")
    assert s.is_sqlite


def test_settings_cache_and_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    first = get_settings()
    assert get_settings() is first
    monkeypatch.setenv("DAILY_SEND_CAP", "3")
    assert get_settings().daily_send_cap == 25  # cached until reset
    reset_settings_cache()
    assert get_settings().daily_send_cap == 3


def test_default_database_url_follows_wse_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL")
    target = tmp_path / "elsewhere"
    s = Settings.from_env({**NO_DOTENV, "WSE_DATA_DIR": str(target)})
    assert s.database_url == sqlite_url(target / "app.sqlite3")
    monkeypatch.setenv("WSE_DATA_DIR", str(target))
    reset_settings_cache()
    assert get_settings().database_url == sqlite_url(target / "app.sqlite3")


@pytest.mark.parametrize(("raw", "expected"), [
    ("1", True), ("true", True), ("TRUE", True), ("yes", True), (" on ", True),
    ("0", False), ("false", False), ("No", False), ("OFF", False),
])
def test_boolean_parsing(raw: str, expected: bool) -> None:
    s = Settings.from_env({**NO_DOTENV, "DRY_RUN": raw, "REQUIRE_APPROVAL": raw})
    assert s.dry_run is expected
    assert s.require_approval is expected


def test_empty_values_fall_back_to_defaults() -> None:
    s = Settings.from_env({**NO_DOTENV, "DRY_RUN": "", "HTTP_CONCURRENCY": "  ", "OPENAI_API_KEY": "",
                           "REDIS_URL": ""})
    assert s.dry_run is True
    assert s.http_concurrency == 32
    assert s.openai_api_key is None
    assert s.redis_url is None


@pytest.mark.parametrize(("env", "name"), [
    ({"DRY_RUN": "maybe"}, "DRY_RUN"),
    ({"REQUIRE_APPROVAL": "2"}, "REQUIRE_APPROVAL"),
    ({"HTTP_CONCURRENCY": "0"}, "HTTP_CONCURRENCY"),
    ({"WORKER_CONCURRENCY": "many"}, "WORKER_CONCURRENCY"),
    ({"HTTP_TIMEOUT_S": "fast"}, "HTTP_TIMEOUT_S"),
    ({"HTTP_TIMEOUT_S": "nan"}, "HTTP_TIMEOUT_S"),
    ({"MAX_RETRIES": "-1"}, "MAX_RETRIES"),
    ({"LLM_PROVIDER": "other"}, "LLM_PROVIDER"),
    ({"PUBLIC_BASE_URL": "localhost:8000"}, "PUBLIC_BASE_URL"),
    ({"SMTP_PORT": "70000"}, "SMTP_PORT"),
])
def test_invalid_values_name_the_variable(env: dict[str, str], name: str) -> None:
    with pytest.raises(ValueError, match=name):
        Settings.from_env({**NO_DOTENV, **env})


def test_overrides_and_derived_urls() -> None:
    s = Settings.from_env({
        **NO_DOTENV, "PUBLIC_BASE_URL": "https://app.example.test/", "HTTP_CONCURRENCY": "5",
        "BACKOFF_BASE_S": "0.25", "MAX_RETRIES": "0", "LLM_PROVIDER": "Anthropic", "LLM_MODEL": "model-x",
        "REDIS_URL": "redis://localhost:6379/0", "DATABASE_URL": "postgresql+asyncpg://wse@db.invalid/wse",
        "OVERTURE_RELEASE": "2026-01-01.0", "NOMINATIM_URL": "https://geo.example.test/",
    })
    assert s.public_base_url == "https://app.example.test"
    assert s.preview_base_url == "https://app.example.test/preview/"
    assert s.http_concurrency == 5 and s.backoff_base_s == 0.25 and s.max_retries == 0
    assert s.llm_provider == "anthropic" and s.llm_model == "model-x"
    assert s.redis_url == "redis://localhost:6379/0"
    assert not s.is_sqlite
    assert s.overture_release == "2026-01-01.0"
    assert s.nominatim_url == "https://geo.example.test"
    explicit = Settings.from_env({**NO_DOTENV, "PREVIEW_BASE_URL": "https://preview.example.test/p/"})
    assert explicit.preview_base_url == "https://preview.example.test/p/"


def test_settings_are_frozen() -> None:
    s = Settings.from_env(NO_DOTENV)
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.dry_run = False  # type: ignore[misc]


def test_dotenv_file_is_layered_under_the_environment(tmp_path: Path) -> None:
    env_file = tmp_path / "fixture.env"
    env_file.write_text(
        "# fixture settings\n"
        "export DAILY_SEND_CAP=7\n"
        'OPERATOR_BUSINESS_NAME="Example Web Studio"\n'
        "OPERATOR_SENDER_NAME='Sam Example'\n"
        "LLM_MODEL=model-x # trailing comment\n"
        "this line is not an assignment\n"
        "HTTP_CONCURRENCY=4\n"
        "DRY_RUN=false\n",
        encoding="utf-8",
    )
    s = Settings.from_env({"WSE_DOTENV": str(env_file), "HTTP_CONCURRENCY": "9"})
    assert s.daily_send_cap == 7
    assert s.operator_business_name == "Example Web Studio"
    assert s.operator_sender_name == "Sam Example"
    assert s.llm_model == "model-x"
    assert s.http_concurrency == 9  # the environment wins over the file
    assert s.dry_run is False
    assert Settings.from_env({}, dotenv_path=env_file).daily_send_cap == 7
    assert Settings.from_env(NO_DOTENV).daily_send_cap == 25  # WSE_DOTENV="" reads no file
    assert Settings.from_env({"WSE_DOTENV": str(tmp_path / "missing.env")}).daily_send_cap == 25


def test_parse_dotenv_quoting_and_escapes() -> None:
    parsed = parse_dotenv(
        'A="line1\\nline2 \\"q\\""\n'
        "B='raw\\n # kept'\n"
        "C=plain#not-a-comment\n"
        "1BAD=x\n"
        "=novalue\n"
        "  export   D = spaced  \n"
    )
    assert parsed == {"A": 'line1\nline2 "q"', "B": "raw\\n # kept", "C": "plain#not-a-comment", "D": "spaced"}


SECRET_ENV = {name.upper(): f"sentinel-{name.replace('_', '-')}-{i:02d}"
              for i, name in enumerate(sorted(SECRET_FIELDS))}


def test_secrets_never_appear_in_repr() -> None:
    s = Settings.from_env({
        **NO_DOTENV, **SECRET_ENV,
        "DATABASE_URL": "postgresql+asyncpg://wse:db-sentinel-pw@db.example.test:5432/wse",
        "REDIS_URL": "redis://:redis-sentinel-pw@cache.example.test:6379/0",
    })
    shown = repr(s) + str(s) + repr(s.redacted()) + f"{s}"
    for value in SECRET_ENV.values():
        assert value not in shown
    assert "db-sentinel-pw" not in shown and "redis-sentinel-pw" not in shown
    for name, value in SECRET_ENV.items():
        assert getattr(s, name.lower()) == value  # still available to the code that needs it
    red = s.redacted()
    assert red["stripe_secret_key"] == "<set>"
    assert red["database_url"] == "postgresql+asyncpg://wse:***@db.example.test:5432/wse"
    assert red["redis_url"] == "redis://:***@cache.example.test:6379/0"
    assert red["dry_run"] is True
    # Every credential-looking field is registered as secret and hidden from repr.
    for f in dataclasses.fields(Settings):
        if any(word in f.name for word in ("key", "token", "secret", "password", "auth")):
            assert f.name in SECRET_FIELDS, f.name
        if f.name in SECRET_FIELDS:
            assert f.repr is False, f.name


def test_mask_url_password() -> None:
    assert mask_url_password("postgresql://u:p@h:5432/d") == "postgresql://u:***@h:5432/d"
    assert mask_url_password("postgresql://u@h/d") == "postgresql://u@h/d"
    assert mask_url_password("postgresql://h:5432/d?sslmode=require") == "postgresql://h:5432/d?sslmode=require"
    assert mask_url_password("redis://localhost:6379/0") == "redis://localhost:6379/0"
    assert mask_url_password("sqlite+aiosqlite:///C:/x/app.sqlite3") == "sqlite+aiosqlite:///C:/x/app.sqlite3"
    assert mask_url_password("sqlite+aiosqlite:///C:/a@b/app.sqlite3") == "sqlite+aiosqlite:///C:/a@b/app.sqlite3"
    assert mask_url_password("postgresql://u:p@[::1]:5432/d") == "postgresql://u:***@[::1]:5432/d"


@pytest.mark.parametrize(("url", "masked"), [
    # Regression: urllib ends the host part at the first / # ?, so these passwords were left in clear text.
    ("postgresql+asyncpg://wse:Ab/9xQ@db.example.test:5432/wse", "postgresql+asyncpg://wse:***@db.example.test:5432/wse"),
    ("postgresql+asyncpg://wse:pa#ss@db.example.test/wse", "postgresql+asyncpg://wse:***@db.example.test/wse"),
    ("postgresql+asyncpg://wse:Q7?r=t@db.example.test/wse?ssl=require",
     "postgresql+asyncpg://wse:***@db.example.test/wse?ssl=require"),
    ("redis://:s3cr?t@cache.example.test:6379/0", "redis://:***@cache.example.test:6379/0"),
    ("rediss://default:k9/q#z@cache.example.test:6380/1", "rediss://default:***@cache.example.test:6380/1"),
    ("redis://:Zq@W8@cache.example.test:6379/0", "redis://:***@cache.example.test:6379/0"),
])
def test_redacted_masks_passwords_with_url_delimiters(url: str, masked: str) -> None:
    from urllib.parse import urlsplit

    red = Settings.from_env({**NO_DOTENV, "DATABASE_URL": url, "REDIS_URL": url}).redacted()
    assert red["database_url"] == red["redis_url"] == masked
    # Neither reading of the password (SQLAlchemy's for DATABASE_URL, urllib's for redis-py) survives.
    readings = {sa.make_url(url).password, urlsplit(url).password} - {None, ""}
    assert readings
    for password in readings:
        assert password is not None and password not in masked.replace("***", "")


def test_dotenv_with_byte_order_mark(tmp_path: Path) -> None:
    env_file = tmp_path / "bom.env"
    env_file.write_bytes("\ufeffDRY_RUN=false\r\nDAILY_SEND_CAP=7\r\n".encode())
    s = Settings.from_env({}, dotenv_path=env_file)
    assert s.dry_run is False  # the first line used to be dropped (key read as '\ufeffDRY_RUN')
    assert s.daily_send_cap == 7
    assert parse_dotenv("\ufeffA=1\nB=2") == {"A": "1", "B": "2"}


def test_dotenv_quoted_values_may_carry_inline_comments() -> None:
    parsed = parse_dotenv(
        'OPERATOR_BUSINESS_NAME="Example Web Studio" # legal name\n'
        "OPERATOR_SENDER_NAME='Sam Example'\t# shown in From\n"
        'HASH="value # with hash" # comment\n'
        'ESC="say \\"hi\\" # still inside"   #c\n'
        'EMPTY="" # nothing\n'
        'UNTERMINATED="abc # comment\n'
        'TRAILING="a"b\n'
        "TAB=plain\t# comment\n"
    )
    assert parsed == {
        "OPERATOR_BUSINESS_NAME": "Example Web Studio",
        "OPERATOR_SENDER_NAME": "Sam Example",
        "HASH": "value # with hash",
        "ESC": 'say "hi" # still inside',
        "EMPTY": "",
        "UNTERMINATED": '"abc',
        "TRAILING": '"a"b',
        "TAB": "plain",
    }


# --------------------------------------------------------------------------------------------
# models
# --------------------------------------------------------------------------------------------
@pytest.mark.sqlite_only
async def test_sqlite_connections_use_wal_foreign_keys_and_busy_timeout(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        assert (await conn.execute(sa.text("PRAGMA journal_mode"))).scalar() == "wal"
        assert (await conn.execute(sa.text("PRAGMA foreign_keys"))).scalar() == 1
        assert (await conn.execute(sa.text("PRAGMA busy_timeout"))).scalar() == 30000


async def test_init_models_creates_every_table(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        names = await conn.run_sync(lambda c: set(sa.inspect(c).get_table_names()))
    assert names == set(Base.metadata.tables)
    assert names == {"campaigns", "business_leads", "lead_transitions", "verification_evidence", "preview_sites",
                     "outreach_messages", "conversion_events", "suppressions", "geocode_cache",
                     # Phase 7: dashboard settings, state documents, the app's event log and autopilot runs
                     "app_settings", "system_state", "app_events", "autopilot_runs",
                     # Phase 8: paired devices and their one-time pairing codes
                     "devices", "pairing_codes", "spend_ledger", "orders",
                     # the cross-campaign business registry
                     "businesses", "business_keys"}


async def test_models_round_trip(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as s:
        campaign = make_campaign()
        lead = make_lead(campaign, 1, website_status=WebsiteStatus.NO_SITE, confidence_score=88, commercial_score=40,
                         socials=["https://social.example.test/fixture"])
        s.add_all([campaign, lead])
        await s.flush()
        s.add_all([
            VerificationEvidence(lead_id=lead.id, kind="dns", source="fixture", subject="exampleplumbing1.invalid",
                                 outcome="NXDOMAIN", detail={"rcode": 3}, latency_ms=12, cost_usd=0.0),
            PreviewSite(lead_id=lead.id, slug=lead.slug, version=1, template="trades-v1",
                        files={"index.html": "<!doctype html><title>Fixture</title>"}, qa_passed=True,
                        qa_report={"lighthouse": 100}),
            OutreachMessage(lead_id=lead.id, campaign_id=campaign.id, channel=Channel.EMAIL,
                            to_address="owner1@example-plumbing.invalid", subject="Fixture", body="Hello",
                            idempotency_key=f"{lead.id}:email:1"),
            ConversionEvent(lead_id=lead.id, campaign_id=campaign.id, kind=ConversionKind.REPLY, source="fixture",
                            external_id="evt-fixture-1", intent="interested", payload={"text": "sounds good"}),
            Suppression(kind=SuppressionKind.EMAIL, value="optout@example.invalid", reason="fixture"),
            GeocodeCache(query="exampleville oh", label="Exampleville, Ohio", min_lon=-83.1, min_lat=39.9,
                         max_lon=-82.9, max_lat=40.1, raw=[{"place_id": 1}]),
        ])
        await s.commit()
        campaign_id, lead_id = campaign.id, lead.id

    async with session_factory() as s:
        got = await s.get(Campaign, campaign_id)
        assert got is not None
        assert len(got.id) == 32 and int(got.id, 16) >= 0
        assert got.status is CampaignStatus.CREATED and got.dry_run is True
        assert got.limits == {"max_leads": 50}
        assert got.bbox == (-83.10, 39.90, -82.90, 40.10)
        assert got.created_at.tzinfo is UTC and got.updated_at.tzinfo is UTC
        assert got.started_at is None
        stmt = (sa.select(BusinessLead).where(BusinessLead.id == lead_id)
                .options(selectinload(BusinessLead.evidence), selectinload(BusinessLead.previews),
                         selectinload(BusinessLead.messages), selectinload(BusinessLead.campaign)))
        lead = (await s.execute(stmt)).scalar_one()
        assert lead.state is LeadState.DISCOVERED
        assert lead.website_status is WebsiteStatus.NO_SITE
        assert (lead.confidence_score, lead.commercial_score, lead.retry_count) == (88, 40, 0)
        assert lead.socials == ["https://social.example.test/fixture"]
        assert lead.provenance == {"source": "fixture"}
        assert lead.state_changed_at.tzinfo is UTC
        assert lead.campaign.id == campaign_id
        assert lead.evidence[0].detail == {"rcode": 3}
        assert lead.previews[0].files["index.html"].startswith("<!doctype html>")
        message = lead.messages[0]
        assert message.channel is Channel.EMAIL and message.status is OutreachStatus.QUEUED
        assert message.dry_run is True and message.touch == 1
        event = (await s.execute(sa.select(ConversionEvent))).scalar_one()
        assert event.kind is ConversionKind.REPLY and event.payload == {"text": "sounds good"}
        assert (await s.execute(sa.select(Suppression))).scalar_one().kind is SuppressionKind.EMAIL
        geo = await s.get(GeocodeCache, "exampleville oh")
        assert geo is not None and geo.raw == [{"place_id": 1}] and geo.fetched_at.tzinfo is UTC
        # The stored enum values are the plain strings of the contract.
        raw = (await s.execute(sa.text("SELECT state, website_status FROM business_leads"))).one()
        assert tuple(raw) == ("DISCOVERED", "NO_SITE")
        raw_channel = (await s.execute(sa.text("SELECT channel, status FROM outreach_messages"))).one()
        assert tuple(raw_channel) == ("email", "QUEUED")


async def test_datetimes_are_utc_aware_and_comparable_in_sql(session_factory: async_sessionmaker[AsyncSession]
                                                              ) -> None:
    plus_two = timezone(timedelta(hours=2))
    async with session_factory() as s:
        campaign = make_campaign()
        early = make_lead(campaign, 1, next_attempt_at=datetime(2030, 1, 1, 12, 0, tzinfo=plus_two))  # 10:00 UTC
        naive = make_lead(campaign, 2, next_attempt_at=datetime(2030, 1, 1, 11, 0))  # naive = UTC
        late = make_lead(campaign, 3, next_attempt_at=datetime(2030, 1, 1, 13, 0, tzinfo=UTC))
        s.add_all([campaign, early, naive, late])
        await s.commit()
    async with session_factory() as s:
        due = (await s.execute(
            sa.select(BusinessLead).where(BusinessLead.next_attempt_at <= datetime(2030, 1, 1, 11, 30, tzinfo=UTC))
            .order_by(BusinessLead.next_attempt_at))).scalars().all()
        assert [lead.dedupe_key for lead in due] == ["fixture:1", "fixture:2"]
        assert due[0].next_attempt_at == datetime(2030, 1, 1, 10, 0, tzinfo=UTC)
        assert due[0].next_attempt_at is not None and due[0].next_attempt_at.tzinfo is UTC


@pytest.mark.parametrize("case", ["dedupe_key", "slug", "foreign_key", "score_range", "suppression",
                                  "idempotency_key", "external_id", "preview_version"])
async def test_constraints_are_enforced(session_factory: async_sessionmaker[AsyncSession], case: str) -> None:
    async with session_factory() as s:
        campaign = make_campaign()
        lead = make_lead(campaign, 1)
        s.add_all([campaign, lead])
        await s.commit()

    async with session_factory() as s:
        bad: list[Any]
        if case == "dedupe_key":
            bad = [make_lead(campaign, 2, dedupe_key=lead.dedupe_key)]
        elif case == "slug":
            bad = [make_lead(campaign, 2, slug=lead.slug)]
        elif case == "foreign_key":
            bad = [make_lead(make_campaign(), 2)]  # campaign never inserted
        elif case == "score_range":
            bad = [make_lead(campaign, 2, confidence_score=101)]
        elif case == "suppression":
            bad = [Suppression(kind=SuppressionKind.DOMAIN, value="example.invalid"),
                   Suppression(kind=SuppressionKind.DOMAIN, value="example.invalid")]
        elif case == "idempotency_key":
            message = {"lead_id": lead.id, "campaign_id": campaign.id, "channel": Channel.EMAIL,
                       "to_address": "a@x.invalid", "body": "b", "idempotency_key": "same"}
            bad = [OutreachMessage(**message), OutreachMessage(**message, touch=2)]
        elif case == "external_id":
            bad = [ConversionEvent(kind=ConversionKind.PAYMENT, source="fixture", external_id="evt-1"),
                   ConversionEvent(kind=ConversionKind.PAYMENT, source="fixture", external_id="evt-1")]
        else:
            bad = [PreviewSite(lead_id=lead.id, slug=lead.slug, version=1, template="t"),
                   PreviewSite(lead_id=lead.id, slug=lead.slug, version=1, template="t")]
        s.add_all(bad)
        with pytest.raises(IntegrityError):
            await s.flush()


async def test_unique_columns_allow_many_nulls_and_same_key_in_other_campaign(
        session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as s:
        one, two = make_campaign(), make_campaign()
        s.add_all([one, two, make_lead(one, 1), make_lead(two, 1),
                   ConversionEvent(kind=ConversionKind.REPLY, source="fixture"),
                   ConversionEvent(kind=ConversionKind.REPLY, source="fixture"),
                   Suppression(kind=SuppressionKind.EMAIL, value="x@example.invalid"),
                   Suppression(kind=SuppressionKind.DOMAIN, value="x@example.invalid")])
        await s.commit()
        assert (await s.execute(sa.select(sa.func.count()).select_from(BusinessLead))).scalar() == 2


async def test_deleting_a_campaign_cascades_in_the_database(session_factory: async_sessionmaker[AsyncSession]
                                                            ) -> None:
    async with session_factory() as s:
        campaign = make_campaign()
        lead = make_lead(campaign, 1)
        s.add_all([campaign, lead])
        await s.flush()
        assert await transition(s, lead, S.VERIFYING, R.LIVENESS_OK)
        s.add(ConversionEvent(lead_id=lead.id, campaign_id=campaign.id, kind=ConversionKind.REPLY, source="fixture"))
        await s.commit()
        campaign_id = campaign.id
    async with session_factory() as s:
        await s.execute(sa.delete(Campaign).where(Campaign.id == campaign_id))
        await s.commit()
        for model in (BusinessLead, LeadTransition):
            assert (await s.execute(sa.select(sa.func.count()).select_from(model))).scalar() == 0
        event = (await s.execute(sa.select(ConversionEvent))).scalar_one()
        assert event.lead_id is None and event.campaign_id is None  # ON DELETE SET NULL


# --------------------------------------------------------------------------------------------
# lead state machine
# --------------------------------------------------------------------------------------------
def test_state_machine_matches_the_contract() -> None:
    assert [s.value for s in LeadState] == [
        "DISCOVERED", "VERIFYING", "ACTIVE_NO_SITE", "DISQUALIFIED", "PREVIEW_BUILT", "ENRICHED",
        "OUTREACH_QUEUED", "PITCHED", "REPLIED", "CLOSED"]
    expected = {
        S.DISCOVERED: {S.VERIFYING, S.DISQUALIFIED},
        S.VERIFYING: {S.VERIFYING, S.ACTIVE_NO_SITE, S.DISQUALIFIED},
        S.ACTIVE_NO_SITE: {S.PREVIEW_BUILT, S.DISQUALIFIED},
        S.PREVIEW_BUILT: {S.PREVIEW_BUILT, S.ENRICHED, S.DISQUALIFIED},
        S.ENRICHED: {S.OUTREACH_QUEUED, S.DISQUALIFIED},
        S.OUTREACH_QUEUED: {S.PITCHED, S.DISQUALIFIED},
        S.PITCHED: {S.PITCHED, S.REPLIED, S.CLOSED, S.DISQUALIFIED},
        S.REPLIED: {S.PITCHED, S.CLOSED, S.DISQUALIFIED},
        S.CLOSED: set(),
        S.DISQUALIFIED: set(),
    }
    assert {k: set(v) for k, v in ALLOWED.items()} == expected
    assert TERMINAL == {S.CLOSED, S.DISQUALIFIED}
    assert SELF_LOOPS == {S.VERIFYING, S.PREVIEW_BUILT, S.PITCHED}
    assert is_terminal("CLOSED") and not is_terminal(S.PITCHED)
    assert can_transition("PITCHED", "REPLIED") and not can_transition(S.CLOSED, S.PITCHED)
    required = {"DISCOVERED", "LIVENESS_OK", "CLOSED_PERMANENTLY", "CLOSED_TEMPORARILY", "INACTIVE_SOURCE",
                "HAS_WEBSITE", "WEBSITE_BROKEN", "WEBSITE_PARKED", "SOCIAL_ONLY", "NO_WEBSITE_EVIDENCE", "UNRESOLVED",
                "LOW_CONFIDENCE", "CHAIN_OR_FRANCHISE", "DUPLICATE", "RETRY_TRANSIENT", "PREVIEW_OK",
                "PREVIEW_QA_FAILED", "CONTACT_FOUND", "NO_CONTACT", "QUEUED", "SENT", "SENT_DRY_RUN", "FOLLOW_UP",
                "SUPPRESSED", "OPTED_OUT", "BOUNCED", "REPLY_INTERESTED", "REPLY_QUESTIONS", "PAID"}
    assert required <= {r.value for r in ReasonCode}
    assert all(r.name == r.value for r in ReasonCode)


async def _count_transitions(s: AsyncSession, lead_id: str) -> int:
    stmt = sa.select(sa.func.count()).select_from(LeadTransition).where(LeadTransition.lead_id == lead_id)
    return int((await s.execute(stmt)).scalar_one())


async def _db_state(s: AsyncSession, lead_id: str) -> str:
    row = (await s.execute(sa.text("SELECT state FROM business_leads WHERE id = :id"), {"id": lead_id})).one()
    return str(row[0])


async def test_every_allowed_and_disallowed_transition(session_factory: async_sessionmaker[AsyncSession]) -> None:
    outcomes: dict[str, int] = {"moved": 0, "noop": 0, "rejected": 0}
    async with session_factory() as s:
        campaign = make_campaign()
        s.add(campaign)
        await s.flush()
        for i, (frm, to) in enumerate(itertools.product(LeadState, LeadState)):
            lead = make_lead(campaign, i, state=frm)
            s.add(lead)
            await s.flush()
            label = f"{frm} -> {to}"
            if to in ALLOWED[frm]:
                assert await transition(s, lead, to, R.UNRESOLVED, detail={"pair": label}) is True, label
                assert lead.state is to and await _db_state(s, lead.id) == to.value, label
                assert lead.reason_code == R.UNRESOLVED, label
                assert await _count_transitions(s, lead.id) == 1, label
                outcomes["moved"] += 1
            elif frm == to:
                assert await transition(s, lead, to, R.UNRESOLVED) is False, label
                assert lead.state is frm and lead.reason_code is None, label
                assert await _count_transitions(s, lead.id) == 0, label
                outcomes["noop"] += 1
            else:
                with pytest.raises(InvalidTransition) as err:
                    await transition(s, lead, to, R.UNRESOLVED)
                assert (err.value.from_state, err.value.to_state) == (frm, to)
                assert await _db_state(s, lead.id) == frm.value, label
                assert await _count_transitions(s, lead.id) == 0, label
                outcomes["rejected"] += 1
        await s.commit()
    allowed_pairs = sum(len(v) for v in ALLOWED.values())
    no_self_loop = len(LeadState) - len(SELF_LOOPS)
    assert outcomes == {"moved": allowed_pairs, "noop": no_self_loop,
                        "rejected": len(LeadState) ** 2 - allowed_pairs - no_self_loop}


async def test_transition_validates_arguments(session: AsyncSession) -> None:
    campaign = make_campaign()
    lead = make_lead(campaign, 1)
    session.add_all([campaign, lead])
    await session.flush()
    with pytest.raises(ValueError):
        await transition(session, lead, "NOT_A_STATE", R.LIVENESS_OK)
    with pytest.raises(ValueError):
        await transition(session, lead, S.VERIFYING, "NOT_A_REASON")
    with pytest.raises(ValueError, match="retry_count"):
        await transition(session, lead, S.VERIFYING, R.LIVENESS_OK, values={"retry_count": 5})
    with pytest.raises(ValueError, match="no_such_column"):
        await transition(session, lead, S.VERIFYING, R.LIVENESS_OK, values={"no_such_column": 1})
    with pytest.raises(ValueError, match="updated_at"):
        await transition(session, lead, S.VERIFYING, R.LIVENESS_OK, values={"updated_at": None})
    with pytest.raises(ValueError, match="belongs to the given session"):
        await transition(session, make_lead(campaign, 2), S.VERIFYING, R.LIVENESS_OK)  # never added
    assert await _db_state(session, lead.id) == "DISCOVERED"
    # Strings are accepted for states and reasons.
    assert await transition(session, lead, "VERIFYING", "LIVENESS_OK") is True
    assert lead.state is S.VERIFYING


async def test_transition_flushes_a_pending_lead(session: AsyncSession) -> None:
    campaign = make_campaign()
    lead = make_lead(campaign, 1)
    session.add_all([campaign, lead])  # not flushed yet
    assert await transition(session, lead, S.DISQUALIFIED, R.CHAIN_OR_FRANCHISE) is True
    assert lead.state is S.DISQUALIFIED


@pytest.mark.parametrize("round_", range(3))
async def test_concurrent_transitions_exactly_one_wins(session_factory: async_sessionmaker[AsyncSession],
                                                       round_: int) -> None:
    async with session_factory() as s:
        campaign = make_campaign()
        lead = make_lead(campaign, round_)
        s.add_all([campaign, lead])
        await s.commit()
        lead_id = lead.id

    both_loaded = asyncio.Barrier(2)

    async def worker(target: LeadState, reason: ReasonCode) -> bool:
        async with session_factory() as s:
            mine = await s.get(BusinessLead, lead_id)
            assert mine is not None and mine.state is S.DISCOVERED
            await both_loaded.wait()  # both hold the same stale DISCOVERED snapshot
            won = await transition(s, mine, target, reason, detail={"by": str(target)})
            await s.commit()
            return won

    targets = [(S.VERIFYING, R.LIVENESS_OK), (S.DISQUALIFIED, R.CLOSED_PERMANENTLY)]
    if round_ % 2:
        targets.reverse()
    results = await asyncio.gather(*(worker(t, r) for t, r in targets))
    assert sorted(results) == [False, True]
    winner = targets[results.index(True)][0]
    async with session_factory() as s:
        assert await _db_state(s, lead_id) == winner.value
        rows = (await s.execute(sa.select(LeadTransition).where(LeadTransition.lead_id == lead_id))).scalars().all()
        assert [(r.from_state, r.to_state) for r in rows] == [(S.DISCOVERED, winner)]


async def test_concurrent_same_target_moves_once(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as s:
        campaign = make_campaign()
        lead = make_lead(campaign, 1, state=S.ENRICHED)
        s.add_all([campaign, lead])
        await s.commit()
        lead_id = lead.id
    gate = asyncio.Barrier(4)

    async def worker() -> bool:
        async with session_factory() as s:
            mine = await s.get(BusinessLead, lead_id)
            assert mine is not None
            await gate.wait()
            won = await transition(s, mine, S.OUTREACH_QUEUED, R.QUEUED)
            await s.commit()
            return won

    results = await asyncio.gather(*(worker() for _ in range(4)))
    assert results.count(True) == 1
    async with session_factory() as s:
        assert await _count_transitions(s, lead_id) == 1


_SELF_LOOP_REASONS = {S.VERIFYING: R.RETRY_TRANSIENT, S.PREVIEW_BUILT: R.PREVIEW_OK, S.PITCHED: R.FOLLOW_UP}


@pytest.mark.parametrize("state", sorted(SELF_LOOPS))
async def test_concurrent_self_loops_exactly_one_wins(session_factory: async_sessionmaker[AsyncSession],
                                                      state: LeadState) -> None:
    """Regression: the compare-and-set used to check only the state, which a self-loop leaves unchanged,
    so every worker holding the same snapshot won (two follow-ups, retry_count counted twice)."""
    async with session_factory() as s:
        campaign = make_campaign()
        lead = make_lead(campaign, 1, state=state)
        s.add_all([campaign, lead])
        await s.commit()
        lead_id = lead.id
    workers = 3
    gate = asyncio.Barrier(workers)

    async def worker() -> bool:
        async with session_factory() as s:
            mine = await s.get(BusinessLead, lead_id)
            assert mine is not None and mine.state is state
            await gate.wait()  # all hold the same snapshot
            won = await transition(s, mine, state, _SELF_LOOP_REASONS[state])
            assert current(mine).state is state  # refreshed either way
            await s.commit()
            return won

    results = await asyncio.gather(*(worker() for _ in range(workers)))
    assert results.count(True) == 1
    async with session_factory() as s:
        assert await _count_transitions(s, lead_id) == 1
        row = await s.get(BusinessLead, lead_id)
        assert row is not None
        assert row.retry_count == (1 if state is S.VERIFYING else 0)
        assert row.reason_code == _SELF_LOOP_REASONS[state]


async def test_stale_snapshot_loses_a_self_loop(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as s:
        campaign = make_campaign()
        lead = make_lead(campaign, 1, state=S.PITCHED)
        s.add_all([campaign, lead])
        await s.commit()
        lead_id = lead.id

    async with session_factory() as slow, session_factory() as fast:
        stale = await slow.get(BusinessLead, lead_id)
        fresh = await fast.get(BusinessLead, lead_id)
        assert stale is not None and fresh is not None
        assert await transition(fast, fresh, S.PITCHED, R.FOLLOW_UP)
        await fast.commit()
        # Same state, but the row moved after `stale` was loaded: the follow-up was already sent.
        assert await transition(slow, stale, S.PITCHED, R.FOLLOW_UP) is False
        assert current(stale).state_changed_at == fresh.state_changed_at  # refreshed to the new version
        # With the refreshed snapshot the next follow-up is a legitimate new decision.
        assert await transition(slow, stale, S.PITCHED, R.FOLLOW_UP) is True
        await slow.commit()
    async with session_factory() as s:
        assert await _count_transitions(s, lead_id) == 2


@pytest.mark.parametrize("expired", [False, True])
async def test_transition_on_a_deleted_lead_returns_false(session_factory: async_sessionmaker[AsyncSession],
                                                          expired: bool) -> None:
    """Regression: a lead deleted by another session (for example by a campaign cascade) raised
    InvalidRequestError from the refresh instead of reporting a lost compare-and-set."""
    async with session_factory() as s:
        campaign = make_campaign()
        lead = make_lead(campaign, 1)
        s.add_all([campaign, lead])
        await s.commit()
        lead_id, campaign_id = lead.id, campaign.id

    async with session_factory() as holder, session_factory() as other:
        mine = await holder.get(BusinessLead, lead_id)
        assert mine is not None
        if expired:
            await holder.rollback()  # expires the object: transition() must reload state first
        await other.execute(sa.delete(Campaign).where(Campaign.id == campaign_id))  # cascades to the lead
        await other.commit()
        assert await transition(holder, mine, S.VERIFYING, R.LIVENESS_OK) is False
        insp = sa.inspect(mine)
        assert insp.detached and insp.identity == (lead_id,)  # no longer tracked by the session
        await holder.commit()  # nothing left to flush for the gone row
        assert await _count_transitions(holder, lead_id) == 0


async def test_stale_object_and_expected_from(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as s:
        campaign = make_campaign()
        lead = make_lead(campaign, 1)
        s.add_all([campaign, lead])
        await s.commit()
        lead_id = lead.id

    async with session_factory() as stale_session, session_factory() as other:
        stale = await stale_session.get(BusinessLead, lead_id)
        fresh = await other.get(BusinessLead, lead_id)
        assert stale is not None and fresh is not None
        assert await transition(other, fresh, S.VERIFYING, R.LIVENESS_OK)
        await other.commit()
        # The stale copy still says DISCOVERED: the compare-and-set loses and the object is refreshed.
        assert stale.state is S.DISCOVERED
        assert await transition(stale_session, stale, S.DISQUALIFIED, R.DUPLICATE) is False
        assert current(stale).state is S.VERIFYING
        await stale_session.rollback()
        # expected_from replaces the loaded state in the compare-and-set (the row is VERIFYING now).
        assert await transition(stale_session, stale, S.DISQUALIFIED, R.DUPLICATE, expected_from=S.ENRICHED) is False
        assert current(stale).state is S.VERIFYING
        await stale_session.rollback()  # expires the object; transition() reloads what it needs
        with pytest.raises(InvalidTransition):  # validated against expected_from, not the loaded state
            await transition(stale_session, stale, S.ACTIVE_NO_SITE, R.NO_WEBSITE_EVIDENCE, expected_from=S.ENRICHED)
        assert await transition(stale_session, stale, S.ACTIVE_NO_SITE, R.NO_WEBSITE_EVIDENCE,
                                expected_from=S.VERIFYING) is True
        await stale_session.commit()
        assert current(stale).state is S.ACTIVE_NO_SITE


async def test_retry_counting(session: AsyncSession) -> None:
    campaign = make_campaign()
    lead = make_lead(campaign, 1)
    session.add_all([campaign, lead])
    await session.flush()
    assert await transition(session, lead, S.VERIFYING, R.LIVENESS_OK)
    assert lead.retry_count == 0
    retry_at = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    for expected in (1, 2, 3):
        assert await transition(session, lead, S.VERIFYING, R.RETRY_TRANSIENT, values={"next_attempt_at": retry_at})
        assert lead.retry_count == expected
        assert lead.reason_code == R.RETRY_TRANSIENT
    assert lead.next_attempt_at == retry_at
    assert await transition(session, lead, S.ACTIVE_NO_SITE, R.NO_WEBSITE_EVIDENCE,
                            values={"website_status": WebsiteStatus.NO_SITE, "confidence_score": 91,
                                    "next_attempt_at": None})
    assert current(lead).retry_count == 0  # reset when leaving VERIFYING
    assert current(lead).website_status is WebsiteStatus.NO_SITE and current(lead).confidence_score == 91
    assert current(lead).next_attempt_at is None
    assert await transition(session, lead, S.PREVIEW_BUILT, R.PREVIEW_OK)
    assert await transition(session, lead, S.PREVIEW_BUILT, R.PREVIEW_OK)  # rebuild: no retry counting
    assert current(lead).retry_count == 0


async def test_transition_history_is_recorded_in_order(session_factory: async_sessionmaker[AsyncSession]) -> None:
    path: list[tuple[LeadState, ReasonCode]] = [
        (S.VERIFYING, R.LIVENESS_OK), (S.VERIFYING, R.RETRY_TRANSIENT), (S.ACTIVE_NO_SITE, R.NO_WEBSITE_EVIDENCE),
        (S.PREVIEW_BUILT, R.PREVIEW_OK), (S.ENRICHED, R.CONTACT_FOUND), (S.OUTREACH_QUEUED, R.QUEUED),
        (S.PITCHED, R.SENT_DRY_RUN), (S.PITCHED, R.FOLLOW_UP), (S.REPLIED, R.REPLY_INTERESTED), (S.CLOSED, R.PAID),
    ]
    async with session_factory() as s:
        campaign = make_campaign()
        lead = make_lead(campaign, 1)
        s.add_all([campaign, lead])
        await s.flush()
        created = lead.state_changed_at
        for step, (to, reason) in enumerate(path):
            assert await transition(s, lead, to, reason, detail={"step": step})
        await s.commit()
        lead_id = lead.id
        assert lead.state_changed_at > created

    async with session_factory() as s:
        lead = (await s.execute(sa.select(BusinessLead).where(BusinessLead.id == lead_id)
                                .options(selectinload(BusinessLead.transitions)))).scalar_one()
        history = lead.transitions
        froms = [S.DISCOVERED] + [to for to, _ in path[:-1]]
        assert [(t.from_state, t.to_state, t.reason_code, t.detail) for t in history] == [
            (frm, to, reason.value, {"step": step}) for step, (frm, (to, reason)) in enumerate(zip(froms, path,
                                                                                                    strict=True))]
        stamps = [t.at for t in history]
        assert all(a < b for a, b in itertools.pairwise(stamps)), "transition times must strictly increase"
        assert all(t.at.tzinfo is UTC for t in history)
        assert lead.state is S.CLOSED and lead.reason_code == R.PAID
        assert lead.state_changed_at == stamps[-1]
        # Terminal: repeating is a no-op, anything else is rejected.
        assert await transition(s, lead, S.CLOSED, R.PAID) is False
        with pytest.raises(InvalidTransition):
            await transition(s, lead, S.PITCHED, R.FOLLOW_UP)
        assert await _count_transitions(s, lead_id) == len(path)


# --------------------------------------------------------------------------------------------
# job registry and in-process queue
# --------------------------------------------------------------------------------------------
@pytest.fixture
def jobs() -> Iterator[Callable[[str, q.JobFunc], None]]:
    """Register test jobs under unique names and remove them afterwards."""
    names: list[str] = []

    def register(name: str, fn: q.JobFunc) -> None:
        q.job(name)(fn)
        names.append(name)

    yield register
    for name in names:
        q.unregister(name)


class _MaxJitter(random.Random):
    """Deterministic jitter: always the upper bound (100 % of the exponential delay)."""

    def random(self) -> float:
        return 1.0


def test_backoff_delay_is_exponential_jittered_and_capped() -> None:
    top = _MaxJitter()
    assert [q.backoff_delay(n, 0.5, 300.0, top) for n in (1, 2, 3, 4)] == [0.5, 1.0, 2.0, 4.0]
    assert q.backoff_delay(20, 0.5, 30.0, top) == 30.0
    for n in range(1, 8):
        delay = q.backoff_delay(n, 0.5)
        assert 0.5 * 0.5 * 2 ** (n - 1) <= delay <= 0.5 * 2 ** (n - 1)


def test_job_decorator_validation(jobs: Callable[[str, q.JobFunc], None]) -> None:
    def not_async(ctx: q.JobContext) -> None:
        return None

    with pytest.raises(TypeError):
        q.job("t.sync")(not_async)  # type: ignore[type-var]
    with pytest.raises(ValueError):
        q.job("  ")

    async def first(ctx: q.JobContext) -> None:
        return None

    async def second(ctx: q.JobContext) -> None:
        return None

    jobs("t.dup", first)
    q.job("t.dup")(first)  # same function again: fine
    with pytest.raises(ValueError, match="already registered"):
        q.job("t.dup")(second)
    assert q.registry()["t.dup"] is first
    assert q.get_job("t.dup") is first
    with pytest.raises(q.UnknownJobError):
        q.get_job("t.missing")
    assert q.autodiscover(["wse.app.no_such_module_for_tests"]) == []
    assert q.autodiscover(["wse.app.states"]) == ["wse.app.states"]


async def test_inprocess_job_id_is_idempotent(settings: Settings, jobs: Callable[[str, q.JobFunc], None]) -> None:
    gate = asyncio.Event()
    runs: list[int] = []

    async def slow(ctx: q.JobContext, n: int) -> None:
        runs.append(n)
        await gate.wait()

    jobs("t.slow", slow)
    async with q.InProcessQueue(settings, concurrency=2) as queue:
        assert await queue.enqueue("t.slow", job_id="lead-1", n=1) is True
        assert await queue.enqueue("t.slow", job_id="lead-1", n=2) is False  # queued
        await wait_until(lambda: queue.stats()["running"] == 1)
        assert await queue.enqueue("t.slow", job_id="lead-1", n=3) is False  # running
        assert await queue.enqueue("t.slow", n=10) is True  # no job id: never deduplicated
        assert await queue.enqueue("t.slow", n=11) is True
        gate.set()
        await queue.join(timeout=5)
        assert queue.stats() == {"queued": 0, "running": 0, "done": 3, "failed": 0, "retried": 0}
        assert await queue.enqueue("t.slow", job_id="lead-1", n=4) is True  # finished: may run again
        await queue.join(timeout=5)
    assert sorted(runs) == [1, 4, 10, 11]


async def test_inprocess_retries_with_backoff_then_succeeds(settings: Settings,
                                                            jobs: Callable[[str, q.JobFunc], None]) -> None:
    loop = asyncio.get_running_loop()
    attempts: list[tuple[int, float]] = []
    results: list[str] = []

    async def flaky(ctx: q.JobContext, fail_times: int) -> None:
        attempts.append((ctx.attempt, loop.time()))
        if ctx.attempt <= fail_times:
            raise RuntimeError("transient fixture failure")
        results.append(ctx.job_id)

    jobs("t.flaky", flaky)
    base = 0.05
    async with q.InProcessQueue(settings, concurrency=1, max_retries=3, backoff_base_s=base, rng=_MaxJitter()) as queue:
        assert await queue.enqueue("t.flaky", job_id="j-flaky", fail_times=2)
        # While it waits for a retry the id stays reserved.
        await wait_until(lambda: queue.stats()["retried"] >= 1)
        assert await queue.enqueue("t.flaky", job_id="j-flaky", fail_times=0) is False
        await queue.join(timeout=5)
        assert queue.stats() == {"queued": 0, "running": 0, "done": 1, "failed": 0, "retried": 2}
    assert [a for a, _ in attempts] == [1, 2, 3]
    assert results == ["j-flaky"]
    gaps = [b - a for (_, a), (_, b) in itertools.pairwise(attempts)]
    tolerance = 0.02  # coarse timers on some platforms
    assert gaps[0] >= base - tolerance
    assert gaps[1] >= 2 * base - tolerance
    assert gaps[1] > gaps[0]


async def test_inprocess_permanent_failure_is_counted(settings: Settings, jobs: Callable[[str, q.JobFunc], None],
                                                      caplog: pytest.LogCaptureFixture) -> None:
    calls: list[int] = []

    async def broken(ctx: q.JobContext) -> None:
        calls.append(ctx.attempt)
        raise RuntimeError("always fails (fixture)")

    async def refuse(ctx: q.JobContext) -> None:
        calls.append(-ctx.attempt)
        raise q.PermanentJobError("bad input (fixture)")

    jobs("t.broken", broken)
    jobs("t.refuse", refuse)
    with caplog.at_level(logging.WARNING, logger="wse.app.queue"):
        async with q.InProcessQueue(settings, concurrency=2, max_retries=2, backoff_base_s=0.001) as queue:
            await queue.enqueue("t.broken", job_id="j-broken")
            await queue.enqueue("t.refuse", job_id="j-refuse")
            await queue.join(timeout=5)
            assert queue.stats() == {"queued": 0, "running": 0, "done": 0, "failed": 2, "retried": 2}
            failures = {f.job_id: f for f in queue.failures}
            assert failures["j-broken"].attempts == 3 and "RuntimeError" in failures["j-broken"].error
            assert failures["j-refuse"].attempts == 1 and "PermanentJobError" in failures["j-refuse"].error
            # A failed id is released and can be enqueued again.
            assert await queue.enqueue("t.refuse", job_id="j-refuse") is True
            await queue.join(timeout=5)
    assert sorted(c for c in calls if c > 0) == [1, 2, 3]
    assert [c for c in calls if c < 0] == [-1, -1]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 3 and all(r.exc_info for r in errors)


async def test_inprocess_concurrency_limit_is_respected(settings: Settings,
                                                        jobs: Callable[[str, q.JobFunc], None]) -> None:
    running = 0
    peak = 0

    async def busy(ctx: q.JobContext) -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1

    jobs("t.busy", busy)
    async with q.InProcessQueue(settings, concurrency=3) as queue:
        for _ in range(12):
            await queue.enqueue("t.busy")
        await queue.join(timeout=5)
        assert queue.stats()["done"] == 12
    assert peak == 3


async def test_inprocess_job_leaking_cancelled_error_is_retried_and_keeps_its_worker(
        settings: Settings, jobs: Callable[[str, q.JobFunc], None]) -> None:
    attempts: list[int] = []
    after: list[str] = []

    async def leaks_cancel(ctx: q.JobContext) -> None:
        attempts.append(ctx.attempt)
        if ctx.attempt == 1:
            raise asyncio.CancelledError  # e.g. an inner task's cancellation escaping the job

    async def later(ctx: q.JobContext) -> None:
        after.append(ctx.job_id)

    jobs("t.leak", leaks_cancel)
    jobs("t.later", later)
    async with q.InProcessQueue(settings, concurrency=1, max_retries=1, backoff_base_s=0.001) as queue:
        await queue.enqueue("t.leak", job_id="leak")
        await queue.join(timeout=5)
        await queue.enqueue("t.later", job_id="still-served")  # the single worker survived
        await queue.join(timeout=5)
        assert queue.stats() == {"queued": 0, "running": 0, "done": 2, "failed": 0, "retried": 1}
    assert attempts == [1, 2]
    assert after == ["still-served"]


async def test_inprocess_default_concurrency_and_deferred_jobs(settings: Settings,
                                                               jobs: Callable[[str, q.JobFunc], None]) -> None:
    loop = asyncio.get_running_loop()
    started: list[float] = []

    async def stamp(ctx: q.JobContext) -> None:
        started.append(loop.time())

    jobs("t.stamp", stamp)
    queue = q.InProcessQueue(settings)
    assert queue.concurrency == settings.worker_concurrency == 8
    assert queue.max_retries == settings.max_retries
    async with queue:
        t0 = loop.time()
        await queue.enqueue("t.stamp", job_id="later", defer_s=0.1)
        assert queue.stats()["queued"] == 1
        await queue.join(timeout=5)
    assert started and started[0] - t0 >= 0.1 - 0.02


async def test_inprocess_rejects_unknown_jobs_and_use_after_stop(settings: Settings,
                                                                 jobs: Callable[[str, q.JobFunc], None]) -> None:
    never = asyncio.Event()

    async def hang(ctx: q.JobContext) -> None:
        await never.wait()

    jobs("t.hang", hang)
    queue = q.InProcessQueue(settings, concurrency=1)
    with pytest.raises(q.UnknownJobError):
        await queue.enqueue("t.not-registered")
    await queue.enqueue("t.hang", job_id="h")
    with pytest.raises(RuntimeError, match="never started"):
        await queue.join(timeout=1)
    await queue.start()
    with pytest.raises(TimeoutError):
        await queue.join(timeout=0.05)
    await queue.stop()  # cancels the hanging job
    assert queue.stats()["running"] == 0
    await queue.join(timeout=1)  # nothing left
    with pytest.raises(RuntimeError, match="stopped"):
        await queue.enqueue("t.hang")
    with pytest.raises(ValueError):
        q.InProcessQueue(settings, concurrency=0)


async def test_inprocess_stop_survives_a_job_that_swallows_cancellation(
        settings: Settings, jobs: Callable[[str, q.JobFunc], None]) -> None:
    """Regression: the worker went back to waiting for the next job after the job swallowed stop()'s
    CancelledError and returned, so stop() never returned."""
    started = asyncio.Event()
    swallowed: list[str] = []

    async def stubborn(ctx: q.JobContext) -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            swallowed.append(ctx.job_id)  # cleanup that forgets to re-raise

    jobs("t.stubborn", stubborn)
    queue = q.InProcessQueue(settings, concurrency=2)
    await queue.start()
    await queue.enqueue("t.stubborn", job_id="s1")
    await queue.enqueue("t.stubborn", job_id="s2")
    await asyncio.wait_for(started.wait(), 5)
    await wait_until(lambda: queue.stats()["running"] == 2)
    await asyncio.wait_for(queue.stop(), 5)
    assert sorted(swallowed) == ["s1", "s2"]
    assert not [t for t in asyncio.all_tasks() if t.get_name().startswith("wse-job-worker")]  # all ended
    assert queue.stats()["running"] == 0


async def test_inprocess_stop_abandons_a_job_that_keeps_running_after_cancel(
        settings: Settings, jobs: Callable[[str, q.JobFunc], None], caplog: pytest.LogCaptureFixture) -> None:
    release = asyncio.Event()

    async def refuses(ctx: q.JobContext) -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await release.wait()  # keeps going after the cancel

    jobs("t.refuses", refuses)
    queue = q.InProcessQueue(settings, concurrency=1, stop_timeout_s=0.05)
    await queue.start()
    await queue.enqueue("t.refuses", job_id="r1")
    await wait_until(lambda: queue.stats()["running"] == 1)
    with caplog.at_level(logging.ERROR, logger="wse.app.queue"):
        await asyncio.wait_for(queue.stop(), 5)  # bounded by stop_timeout_s
    assert any("ignored cancellation" in r.getMessage() for r in caplog.records)
    assert queue.stats()["running"] == 1 and queue.stats()["queued"] == 0
    release.set()  # let the abandoned job finish so the event loop closes cleanly
    await wait_until(lambda: queue.stats()["running"] == 0)
    stragglers = [t for t in asyncio.all_tasks() if t.get_name().startswith("wse-job-worker")]
    await asyncio.wait_for(asyncio.gather(*stragglers, return_exceptions=True), 5)


async def test_job_context_carries_settings_sessions_and_queue(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession],
        jobs: Callable[[str, q.JobFunc], None]) -> None:
    seen: list[q.JobContext] = []

    async def create_campaign(ctx: q.JobContext, name: str) -> None:
        seen.append(ctx)
        async with ctx.session_factory() as s:
            s.add(make_campaign(name=name))
            await s.commit()
        await ctx.queue.enqueue("t.follow", job_id=f"follow:{name}", name=name)

    async def follow(ctx: q.JobContext, name: str) -> None:
        seen.append(ctx)

    jobs("t.create", create_campaign)
    jobs("t.follow", follow)
    http_slot = object()
    async with q.InProcessQueue(settings, concurrency=2, session_factory=session_factory, http=http_slot) as queue:
        await queue.enqueue("t.create", job_id="create:a", name="Fixture A")
        await wait_until(lambda: len(seen) == 2)
        await queue.join(timeout=5)
    first, second = seen
    assert first.settings is settings and first.queue is queue and first.http is http_slot
    assert (first.job_name, first.job_id, first.attempt) == ("t.create", "create:a", 1)
    assert (second.job_name, second.job_id) == ("t.follow", "follow:Fixture A")
    assert first.logger.name == "wse.app.jobs"
    async with session_factory() as s:
        assert (await s.execute(sa.select(Campaign.name))).scalars().all() == ["Fixture A"]


async def test_lazy_default_session_factory_uses_settings(settings: Settings) -> None:
    queue = q.InProcessQueue(settings)
    factory = queue.context.session_factory
    assert factory.kw["bind"].url == sa.make_url(settings.database_url)


async def test_get_queue_picks_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    local = q.get_queue()
    assert isinstance(local, q.InProcessQueue)
    assert isinstance(local, q.JobQueue)
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6399/0")
    reset_settings_cache()
    remote = q.get_queue()
    assert isinstance(remote, q.ArqQueue)  # no connection is made until first use
    assert isinstance(remote, q.JobQueue)
    with pytest.raises(ValueError, match="REDIS_URL"):
        q.ArqQueue(Settings.from_env({**NO_DOTENV, "DATABASE_URL": "sqlite+aiosqlite://"}))


# --------------------------------------------------------------------------------------------
# ARQ (fake pool: no Redis)
# --------------------------------------------------------------------------------------------
class FakeArqPool:
    """Stands in for ``arq.connections.ArqRedis``: records calls and keeps ARQ's keys.

    Like ``ArqRedis.enqueue_job`` it refuses an id while ``arq:job:<id>`` (queued, deferred, retrying or
    running) or ``arq:result:<id>`` (a kept result) exists. :meth:`finish` plays the worker's part.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.keys: set[str] = set()
        self.pending: list[int] = []
        self.closed = False

    async def enqueue_job(self, function: str, *args: Any, _job_id: str | None = None,
                          _queue_name: str | None = None, _defer_until: datetime | None = None,
                          _defer_by: float | None = None, _expires: float | None = None,
                          _job_try: int | None = None, **kwargs: Any) -> object | None:
        self.calls.append({"function": function, "args": args, "job_id": _job_id, "queue": _queue_name,
                           "defer_by": _defer_by, "kwargs": kwargs})
        job_id = _job_id or uuid.uuid4().hex
        if {ARQ_JOB_KEY + job_id, ARQ_RESULT_KEY + job_id} & self.keys:
            return None
        self.keys.add(ARQ_JOB_KEY + job_id)
        return object()

    def finish(self, job_id: str, *, keep_result: bool) -> None:
        """What the ARQ worker does when a job ends (succeeded or failed for good)."""
        self.keys.discard(ARQ_JOB_KEY + job_id)
        if keep_result:
            self.keys.add(ARQ_RESULT_KEY + job_id)

    async def exists(self, *names: str) -> int:
        return sum(name in self.keys for name in names)

    async def delete(self, *names: str) -> int:
        found = self.keys & set(names)
        self.keys -= found
        return len(found)

    async def zcard(self, name: str) -> int:
        return self.pending.pop(0) if self.pending else 0

    async def aclose(self) -> None:
        self.closed = True


async def test_arq_queue_enqueue_maps_to_arq(settings: Settings, jobs: Callable[[str, q.JobFunc], None]) -> None:
    async def noop(ctx: q.JobContext, **kwargs: Any) -> None:
        return None

    jobs("t.arq", noop)
    pool = FakeArqPool()
    queue = q.ArqQueue(settings, pool=pool)
    assert await queue.enqueue("t.arq", job_id="lead-9", lead_id="lead-9") is True
    assert await queue.enqueue("t.arq", job_id="lead-9", lead_id="lead-9") is False
    assert await queue.enqueue("t.arq", defer_s=2.5, lead_id="x") is True
    assert pool.calls[0] == {"function": "t.arq", "args": (), "job_id": "lead-9", "queue": q.ARQ_QUEUE_NAME,
                             "defer_by": None, "kwargs": {"lead_id": "lead-9"}}
    assert pool.calls[2]["defer_by"] == 2.5 and pool.calls[2]["job_id"] is None
    assert queue.stats() == {"enqueued": 2, "duplicates": 1}
    with pytest.raises(q.UnknownJobError):
        await queue.enqueue("t.unregistered")
    assert len(pool.calls) == 3
    await queue.stop()
    assert pool.closed is False  # injected pools belong to the caller


async def test_arq_queue_owns_factory_pool_and_joins(settings: Settings,
                                                     jobs: Callable[[str, q.JobFunc], None]) -> None:
    async def noop(ctx: q.JobContext) -> None:
        return None

    jobs("t.arq2", noop)
    created: list[FakeArqPool] = []

    async def factory() -> FakeArqPool:
        pool = FakeArqPool()
        created.append(pool)
        return pool

    queue = q.ArqQueue(settings, pool_factory=factory, poll_interval_s=0.001)
    await queue.start()
    await queue.start()
    assert len(created) == 1
    created[0].pending = [2, 1]  # queue drains on the third poll
    await queue.join(timeout=1)
    created[0].pending = [5] * 10_000
    with pytest.raises(TimeoutError):
        await queue.join(timeout=0.02)
    await queue.stop()
    assert created[0].closed is True
    # The next use reconnects lazily.
    assert await queue.enqueue("t.arq2") is True
    assert len(created) == 2
    await queue.stop()


async def test_arq_queue_finished_or_failed_id_can_be_enqueued_again(
        settings: Settings, jobs: Callable[[str, q.JobFunc], None]) -> None:
    """Regression: ARQ refuses an id while it keeps the job's result (the worker kept them an hour), so
    re-enqueueing a finished or failed id silently did nothing, unlike the in-process queue."""
    from wse.app import worker

    async def noop(ctx: q.JobContext, **kwargs: Any) -> None:
        return None

    jobs("t.arq3", noop)
    pool = FakeArqPool()
    queue = q.ArqQueue(settings, pool=pool)
    assert await queue.enqueue("t.arq3", job_id="verify:lead-1") is True
    assert await queue.enqueue("t.arq3", job_id="verify:lead-1") is False  # queued or running
    pool.finish("verify:lead-1", keep_result=True)  # a worker that keeps results
    assert await queue.enqueue("t.arq3", job_id="verify:lead-1", attempt="again") is True
    assert ARQ_RESULT_KEY + "verify:lead-1" not in pool.keys  # the stale result was dropped
    assert await queue.enqueue("t.arq3", job_id="verify:lead-1") is False  # and the new one is protected
    pool.finish("verify:lead-1", keep_result=False)  # this worker keeps none
    assert await queue.enqueue("t.arq3", job_id="verify:lead-1") is True
    # A result key alone never unblocks an id whose job still exists.
    pool.keys.add(ARQ_RESULT_KEY + "verify:lead-1")
    assert await queue.enqueue("t.arq3", job_id="verify:lead-1") is False
    assert ARQ_RESULT_KEY + "verify:lead-1" in pool.keys
    assert queue.stats() == {"enqueued": 3, "duplicates": 3}
    # The worker keeps no results, for successes (per function) and for failures (worker level).
    assert worker.WorkerSettings.keep_result == 0
    assert all(f.keep_result_s == 0 for f in worker.build_functions(settings))


async def test_arq_queue_concurrent_first_use_creates_one_pool(
        settings: Settings, jobs: Callable[[str, q.JobFunc], None]) -> None:
    """Regression: each concurrent first enqueue created its own Redis pool and all but one leaked."""
    async def noop(ctx: q.JobContext) -> None:
        return None

    jobs("t.arq4", noop)
    created: list[FakeArqPool] = []

    async def slow_factory() -> FakeArqPool:
        await asyncio.sleep(0.01)  # a network round trip
        pool = FakeArqPool()
        created.append(pool)
        return pool

    queue = q.ArqQueue(settings, pool_factory=slow_factory)
    results = await asyncio.gather(*(queue.enqueue("t.arq4") for _ in range(5)))
    assert results == [True] * 5
    assert len(created) == 1 and len(created[0].calls) == 5
    await queue.stop()
    assert created[0].closed is True


async def test_worker_functions_and_retry_adapter(settings: Settings,
                                                  session_factory: async_sessionmaker[AsyncSession],
                                                  jobs: Callable[[str, q.JobFunc], None]) -> None:
    from wse.app import worker

    seen: list[q.JobContext] = []

    async def flaky(ctx: q.JobContext, x: int) -> int:
        seen.append(ctx)
        if ctx.attempt < 3:
            raise RuntimeError("transient fixture failure")
        return x * 2

    async def refuse(ctx: q.JobContext) -> None:
        raise q.PermanentJobError("fixture")

    jobs("t.w.flaky", flaky)
    jobs("t.w.refuse", refuse)
    two_retries = dataclasses.replace(settings, max_retries=2, backoff_base_s=0.01)
    functions = {f.name: f for f in worker.build_functions(two_retries)}
    assert {"t.w.flaky", "t.w.refuse"} <= set(functions)
    flaky_fn = functions["t.w.flaky"]
    assert isinstance(flaky_fn, Function) and flaky_fn.max_tries == 3
    assert asyncio.iscoroutinefunction(flaky_fn.coroutine)

    base = q.JobContext(settings=two_retries, session_factory=session_factory,
                        queue=q.ArqQueue(two_retries, pool=FakeArqPool()))
    run: Callable[..., Awaitable[Any]] = flaky_fn.coroutine
    with pytest.raises(Retry) as retry:
        await run({worker.CTX_KEY: base, "job_id": "j1", "job_try": 1}, x=21)
    assert retry.value.defer_score is not None and 5 <= retry.value.defer_score <= 10  # ms: 50-100 % of 10 ms
    with pytest.raises(Retry) as retry:
        await run({worker.CTX_KEY: base, "job_id": "j1", "job_try": 2}, x=21)
    assert retry.value.defer_score is not None and 10 <= retry.value.defer_score <= 20
    assert await run({worker.CTX_KEY: base, "job_id": "j1", "job_try": 3}, x=21) == 42
    assert [(c.job_name, c.job_id, c.attempt) for c in seen] == [("t.w.flaky", "j1", n) for n in (1, 2, 3)]
    last_try = worker.arq_adapter("t.w.flaky", flaky, max_retries=0, backoff_base_s=0.01)
    with pytest.raises(RuntimeError):  # retries exhausted: the error itself, for ARQ to record
        await last_try({worker.CTX_KEY: base, "job_id": "j2", "job_try": 1}, x=1)
    with pytest.raises(q.PermanentJobError):
        await functions["t.w.refuse"].coroutine({worker.CTX_KEY: base, "job_id": "j3", "job_try": 1})

    assert worker.WorkerSettings.on_startup is worker.startup
    assert worker.WorkerSettings.on_shutdown is worker.shutdown
    assert isinstance(worker.WorkerSettings.max_jobs, int) and worker.WorkerSettings.max_jobs >= 1


async def test_worker_startup_builds_context_from_the_arq_pool(settings: Settings) -> None:
    from wse.app import worker

    pool = FakeArqPool()
    ctx: dict[Any, Any] = {"redis": pool}
    await worker.startup(ctx)
    job_ctx = ctx[worker.CTX_KEY]
    assert isinstance(job_ctx, q.JobContext)
    assert job_ctx.settings == settings
    assert isinstance(job_ctx.queue, q.ArqQueue)
    await worker.shutdown(ctx)
    assert pool.closed is False


async def test_worker_inprocess_loop_runs_tick_until_stopped(settings: Settings,
                                                             jobs: Callable[[str, q.JobFunc], None]) -> None:
    from wse.app import worker

    stop = asyncio.Event()
    ticks: list[str] = []

    async def tick(ctx: q.JobContext) -> None:
        ticks.append(ctx.job_id)
        if len(ticks) >= 2:
            stop.set()

    jobs(worker.TICK_JOB, tick)
    assert worker.build_cron_jobs(settings)[0].name == f"cron:{worker.TICK_JOB}"
    finished = await asyncio.wait_for(worker.run_inprocess(settings, stop_event=stop, tick_interval_s=0.01), 5)
    assert ticks[:2] == [worker.TICK_JOB, worker.TICK_JOB]
    assert finished.stats()["done"] >= 2


# --------------------------------------------------------------------------------------------
# migrations
# --------------------------------------------------------------------------------------------
def _alembic_config(buffer: io.StringIO | None = None) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"), output_buffer=buffer)
    cfg.attributes["configure_logger"] = False
    return cfg


def _use_database(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("DATABASE_URL", url)
    reset_settings_cache()


def test_alembic_upgrade_head_matches_the_models(app_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_file = app_env / "migrated.sqlite3"
    _use_database(monkeypatch, sqlite_url(db_file))
    cfg = _alembic_config()
    command.upgrade(cfg, "head")

    sync_engine = sa.create_engine("sqlite:///" + db_file.as_posix())
    try:
        insp = sa.inspect(sync_engine)
        assert set(insp.get_table_names()) - {"alembic_version"} == set(Base.metadata.tables)
        for name, table in Base.metadata.tables.items():
            reflected = {c["name"]: c for c in insp.get_columns(name)}
            assert list(reflected) == [c.name for c in table.columns], name
            for column in table.columns:
                assert reflected[column.name]["nullable"] == column.nullable, f"{name}.{column.name}"
            assert {ix["name"] for ix in insp.get_indexes(name)} == {ix.name for ix in table.indexes}, name
            assert ({uq["name"] for uq in insp.get_unique_constraints(name)}
                    == {c.name for c in table.constraints if isinstance(c, sa.UniqueConstraint)}), name
            assert ({fk["name"] for fk in insp.get_foreign_keys(name)}
                    == {fk.name for fk in table.foreign_key_constraints}), name
            assert insp.get_pk_constraint(name)["constrained_columns"] == [c.name for c in table.primary_key]
        with sync_engine.connect() as conn:
            diffs = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
            assert diffs == []
            assert conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == "0005"
    finally:
        sync_engine.dispose()

    command.check(cfg)  # autogenerate finds nothing to do
    command.downgrade(cfg, "base")
    sync_engine = sa.create_engine("sqlite:///" + db_file.as_posix())
    try:
        assert set(sa.inspect(sync_engine).get_table_names()) == {"alembic_version"}
    finally:
        sync_engine.dispose()


def test_autogenerated_revision_renders_plain_types_and_applies(app_env: Path, tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: autogenerate wrote ``wse.app.models.StrEnumType(length=32)`` (TypeError: no enum class) and
    ``wse.app.models.UTCDateTime(...)`` (NameError: not imported) into new revisions. This runs a real
    ``alembic revision --autogenerate`` through env.py for a model change adding both column types, then
    applies and reverts the generated file."""
    db_file = app_env / "autogen.sqlite3"
    _use_database(monkeypatch, sqlite_url(db_file))
    cfg = _alembic_config()
    command.upgrade(cfg, "head")

    extended = sa.MetaData(naming_convention=NAMING_CONVENTION)
    for table in Base.metadata.sorted_tables:
        table.to_metadata(extended)
    leads = extended.tables["business_leads"]
    leads.append_column(sa.Column("fixture_status", StrEnumType(WebsiteStatus), nullable=True))
    leads.append_column(sa.Column("fixture_checked_at", UTCDateTime(), nullable=True))
    cfg.attributes["target_metadata"] = extended
    versions = tmp_path / "generated-versions"
    versions.mkdir()
    cfg.set_main_option("version_locations",
                        os.pathsep.join([str(ROOT / "wse" / "app" / "migrations" / "versions"), str(versions)]))

    command.revision(cfg, message="fixture columns", autogenerate=True, rev_id="f1x7", version_path=str(versions))
    generated = [p.read_text(encoding="utf-8") for p in versions.glob("*.py")]
    assert len(generated) == 1
    code = generated[0]
    assert "wse.app" not in code and "StrEnumType" not in code and "UTCDateTime" not in code
    assert "sa.Column('fixture_status', sa.String(length=32), nullable=True)" in code
    assert "sa.Column('fixture_checked_at', sa.DateTime(timezone=True), nullable=True)" in code
    assert "down_revision: str | Sequence[str] | None = '0005'" in code

    command.upgrade(cfg, "head")  # runs the generated revision
    sync_engine = sa.create_engine("sqlite:///" + db_file.as_posix())
    try:
        with sync_engine.connect() as conn:
            assert compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), extended) == []
            assert conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == "f1x7"
        command.downgrade(cfg, "0001")
        with sync_engine.connect() as conn:
            columns = {c["name"] for c in sa.inspect(conn).get_columns("business_leads")}
            assert not columns & {"fixture_status", "fixture_checked_at"}
    finally:
        sync_engine.dispose()


async def test_migrated_database_works_with_the_app(app_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from wse.app import db

    db_file = app_env / "migrated-app.sqlite3"
    _use_database(monkeypatch, sqlite_url(db_file))
    await asyncio.to_thread(command.upgrade, _alembic_config(), "head")
    engine = db.create_engine_for(get_settings())
    try:
        factory = db.session_factory(engine=engine)
        async with factory() as s:
            campaign = make_campaign()
            lead = make_lead(campaign, 1)
            s.add_all([campaign, lead])
            await s.flush()
            assert await transition(s, lead, S.VERIFYING, R.LIVENESS_OK)
            await s.commit()
            assert await _count_transitions(s, lead.id) == 1
    finally:
        await engine.dispose()


def test_alembic_offline_postgres_sql_renders(monkeypatch: pytest.MonkeyPatch) -> None:
    _use_database(monkeypatch, "postgresql+asyncpg://wse:fixture@db.invalid:5432/wse")
    buffer = io.StringIO()
    command.upgrade(_alembic_config(buffer), "head", sql=True)
    sql = buffer.getvalue()
    for table in Base.metadata.tables:
        assert f"CREATE TABLE {table} (" in sql, table
    for fragment in ("TIMESTAMP WITH TIME ZONE", "JSON", "BOOLEAN", "VARCHAR(32)", "ON DELETE CASCADE",
                     "ON DELETE SET NULL", "CONSTRAINT uq_business_leads_campaign_id_dedupe_key UNIQUE",
                     "CONSTRAINT ck_business_leads_confidence_score_range CHECK",
                     "CREATE INDEX ix_business_leads_state ON business_leads (state)",
                     "INSERT INTO alembic_version (version_num) VALUES ('0001')", "COMMIT"):
        assert fragment in sql, fragment
    assert "fixture@" not in sql  # credentials never end up in the rendered DDL

    downgrade = io.StringIO()
    command.downgrade(_alembic_config(downgrade), "0001:base", sql=True)
    assert "DROP TABLE business_leads" in downgrade.getvalue()

    # The metadata itself compiles for PostgreSQL (what init_models would emit there).
    from sqlalchemy.schema import CreateTable

    pg_dialect = sa.create_mock_engine("postgresql+asyncpg://", executor=None).dialect
    for tbl in Base.metadata.sorted_tables:
        assert "CREATE TABLE" in str(CreateTable(tbl).compile(dialect=pg_dialect))


# --------------------------------------------------------------------------------------------
# dependency pins
# --------------------------------------------------------------------------------------------
def _requirement_lines(path: Path) -> list[str]:
    lines = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split(" #", 1)[0].strip()
        if line and not line.startswith(("#", "-")):
            lines.append(line)
    return lines


def test_app_requirements_pin_their_direct_dependencies() -> None:
    """Regression: annotated-types (pydantic), cffi (pycares) and, on Linux, uvloop (uvicorn[standard]) were
    left unpinned, so CI resolved them afresh on every run. Every requirement that a pinned app or dev
    distribution has on this platform must itself be pinned in one of the requirement files."""
    from importlib import metadata

    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    pinned: set[str] = set()
    checked: list[Requirement] = []
    for name in ("requirements.txt", "requirements-app.txt", "requirements-dev.txt"):
        for line in _requirement_lines(ROOT / name):
            req = Requirement(line)
            pinned.add(canonicalize_name(req.name))
            if name != "requirements.txt":
                assert [s.operator for s in req.specifier] == ["=="], f"{name}: {line} is not an exact pin"
                if req.marker is None or req.marker.evaluate():
                    checked.append(req)

    unpinned: dict[str, set[str]] = {}
    for req in checked:
        try:
            requires = metadata.requires(req.name) or []
        except metadata.PackageNotFoundError:
            pytest.fail(f"{req.name} is pinned but not installed")
        for spec in requires:
            dep = Requirement(spec)
            needed = dep.marker is None or any(dep.marker.evaluate({"extra": extra}) for extra in {"", *req.extras})
            if needed and canonicalize_name(dep.name) not in pinned:
                unpinned.setdefault(canonicalize_name(dep.name), set()).add(req.name)
    assert unpinned == {}


# --------------------------------------------------------------------------------------------
# legacy compatibility
# --------------------------------------------------------------------------------------------
def test_unittest_discovery_does_not_import_this_suite() -> None:
    suite = unittest.TestLoader().discover(str(ROOT / "tests" / "app"), pattern="test*.py", top_level_dir=str(ROOT))
    assert suite.countTestCases() == 0


async def test_an_own_worker_job_runs_while_long_jobs_fill_every_slot(
        settings: Settings, jobs: Callable[[str, q.JobFunc], None]) -> None:
    """Regression: with as many campaign runs as worker slots, the scheduler tick (sends, follow-ups, backups,
    take-downs) waited until a campaign finished. Jobs registered with own_worker=True have a worker of their own."""
    release = asyncio.Event()
    ticked = asyncio.Event()

    async def long_run(ctx: q.JobContext) -> None:
        await release.wait()

    async def tick(ctx: q.JobContext) -> None:
        ticked.set()

    jobs("t.long", long_run)
    q.job("t.tick", own_worker=True)(tick)
    try:
        async with q.InProcessQueue(settings, concurrency=2) as queue:
            for n in range(4):
                await queue.enqueue("t.long", job_id=f"long-{n}")
            await asyncio.sleep(0.05)  # both slots are now busy with long runs
            await queue.enqueue("t.tick")
            await asyncio.wait_for(ticked.wait(), timeout=2)  # it ran without waiting for a slot
            release.set()
            await queue.join(timeout=5)
            assert queue.stats()["done"] == 5
    finally:
        q.unregister("t.tick")
