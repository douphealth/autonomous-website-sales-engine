"""Phase 6 command line (``python -m wse.app.cli``). Offline: fixture discovery, loopback verifier, mocked search.

The CLI opens its own engine on the test's temp SQLite file (migrated to the Alembic head at startup) and runs the
pipeline on its in-process queue, because REDIS_URL is unset. Output must be aggregates only: never business names.
"""
from __future__ import annotations

import dataclasses
import inspect
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.app.factories import make_campaign
from tests.app.test_phase3_support import FakeResolver, LocalWeb, business_page, make_client
from tests.app.test_phase5_support import seed_lead
from tests.app.test_phase6_e2e import (
    BBOX,
    CLOSED,
    HAS_SITE,
    NO_SITE_EMAIL,
    NO_SITE_PHONE,
    FixtureAdapter,
    directory_only_search,
    fixture_records,
)
from wse.app.cli import build_parser, emit, join_option_values, run_cli
from wse.app.models import CampaignStatus, Channel, OutreachMessage, OutreachStatus
from wse.app.pipeline import PipelineDeps
from wse.app.settings import Settings
from wse.app.states import LeadState

ROOT = Path(__file__).resolve().parents[2]
NAMES = (NO_SITE_EMAIL, NO_SITE_PHONE, HAS_SITE, CLOSED)


@pytest.fixture
async def deps(settings: Settings) -> AsyncIterator[PipelineDeps]:
    web = LocalWeb()
    web.page("demoplumbing.test", business_page(HAS_SITE, phone="(512) 555-0103", city="Austin"))
    await web.start()
    search, search_api = directory_only_search()
    try:
        async with search_api, make_client(settings, web, FakeResolver()) as verifier:
            yield PipelineDeps(adapters=[FixtureAdapter(fixture_records())], verify_client=verifier, search=search,
                               domain_index=None)
    finally:
        await web.stop()


@pytest.mark.sqlite_only
async def test_campaign_command_runs_waits_and_pitches(settings: Settings, deps: PipelineDeps) -> None:
    lines: list[str] = []
    code = await run_cli(["campaign", "--region", BBOX, "--profession", "Plumbers", "--max-leads", "10", "--wait",
                          "--pitch", "dry_run", "--poll", "0.05"], out=lines.append, settings=settings, deps=deps)
    text = "\n".join(lines)
    assert code == 0, text
    assert lines[0].startswith("campaign ") and "created: Plumber" in lines[0]
    assert any("COMPLETED" in line and "queued 2" in line and "disqualified 2" in line for line in lines)
    pitch = next(line for line in lines if line.startswith("dry-run pitch: "))
    assert '"sent_dry_run": 1' in pitch and '"call_tasks": 1' in pitch and '"approved": 1' in pitch
    assert any(line.startswith("  funnel now:") and "pitched 1" in line for line in lines)
    assert any(line.startswith("  disqualified:") and "CLOSED_PERMANENTLY 1" in line and "HAS_WEBSITE 1" in line
               for line in lines)
    assert any(line.startswith("  sources:") and "osm ok found=4" in line for line in lines)
    for name in NAMES:  # aggregates only
        assert name not in text
    assert "@" not in text and "555-01" not in text

    campaign_id = lines[0].split()[1]
    status: list[str] = []
    assert await run_cli(["status", campaign_id], out=status.append, settings=settings) == 0
    assert status[0].startswith(f"campaign {campaign_id}: COMPLETED")
    missing: list[str] = []
    assert await run_cli(["status", "0" * 32], out=missing.append, settings=settings) == 1
    assert missing == ["error: no such campaign"]


async def test_the_cli_drives_only_its_own_campaign(settings: Settings, deps: PipelineDeps,
                                                    session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Regression: the CLI ran the global scheduler, so a smoke test also sent other campaigns' approved messages
    and re-ran campaigns the API was running."""
    other = make_campaign(status=CampaignStatus.COMPLETED)
    async with session_factory() as session:
        session.add(other)
        await session.flush()
        lead = await seed_lead(session, campaign=other, i=7, state=LeadState.OUTREACH_QUEUED)
        message = OutreachMessage(lead_id=lead.id, campaign_id=other.id, channel=Channel.EMAIL,
                                  to_address="owner7@example-plumbing.invalid", subject="s", body="b", touch=1,
                                  status=OutreachStatus.APPROVED, dry_run=True, idempotency_key="fixture:other")
        session.add(message)
        await session.commit()
    lines: list[str] = []
    fast = dataclasses.replace(settings, scheduler_interval_s=0.05)
    code = await run_cli(["campaign", "--region", BBOX, "--profession", "plumber", "--wait", "--poll", "0.05"],
                         out=lines.append, settings=fast, deps=deps)
    assert code == 0, "\n".join(lines)
    async with session_factory() as session:
        untouched = await session.get(OutreachMessage, message.id)
    assert untouched is not None and untouched.status == OutreachStatus.APPROVED and untouched.sent_at is None


def test_progress_lines_are_flushed_as_they_happen(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: with stdout redirected (CI, tee), every progress line appeared only when the run ended."""
    flushed: list[bool] = []

    def fake_print(*args: object, flush: bool = False, **kwargs: object) -> None:
        flushed.append(flush)

    monkeypatch.setattr("builtins.print", fake_print)
    emit("[     1s] RUNNING   discovered 3")
    assert flushed == [True]
    assert inspect.signature(run_cli).parameters["out"].default is emit


@pytest.mark.parametrize("argv", [
    ["campaign", "--region", "Austin, TX", "--profession", "astronaut"],
    ["campaign", "--region", "   ", "--profession", "plumber"],
    ["campaign", "--region", "-200,0,1,1", "--profession", "plumber"],
    ["campaign", "--region", "Austin, TX", "--profession", "plumber", "--limits", "[1]"],
    ["campaign", "--region", "Austin, TX", "--profession", "plumber", "--limits", "{not json"],
    ["campaign", "--region", "Austin, TX", "--profession", "plumber", "--limits", '{"surprise": 1}'],
])
async def test_bad_input_exits_2(settings: Settings, argv: list[str]) -> None:
    lines: list[str] = []
    assert await run_cli(argv, out=lines.append, settings=settings) == 2
    assert lines[0].startswith("error: ")


def test_parser_rejects_bad_numbers(capsys: pytest.CaptureFixture[str]) -> None:
    for argv in (["campaign", "--region", "x", "--profession", "plumber", "--max-leads", "0"],
                 ["campaign", "--region", "x", "--profession", "plumber", "--pitch", "live"],
                 ["campaign", "--profession", "plumber"]):
        with pytest.raises(SystemExit) as exited:
            build_parser().parse_args(argv)
        assert exited.value.code == 2
    capsys.readouterr()


def test_a_bbox_starting_with_a_minus_is_a_value() -> None:
    assert join_option_values(["campaign", "--region", "-97.8,30.2,-97.6,30.4", "--wait"]) == [
        "campaign", "--region=-97.8,30.2,-97.6,30.4", "--wait"]
    assert join_option_values(["campaign", "--region", "--wait"]) == ["campaign", "--region", "--wait"]
    args = build_parser().parse_args(join_option_values(["campaign", "--region", "-97.8,30.2,-97.6,30.4",
                                                         "--profession", "plumber"]))
    assert args.region == "-97.8,30.2,-97.6,30.4"


async def test_professions_command_lists_the_registry() -> None:
    lines: list[str] = []
    assert await run_cli(["professions"], out=lines.append) == 0
    keys = [line.split()[0] for line in lines]
    assert "plumber" in keys and "dentist" in keys and len(keys) == len(set(keys))


def test_module_entry_point(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DATABASE_", "REDIS_"))}
    env.update({"WSE_DATA_DIR": str(tmp_path), "WSE_DOTENV": "", "PYTHONDONTWRITEBYTECODE": "1"})
    done = subprocess.run([sys.executable, "-m", "wse.app.cli", "professions"], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=120, check=False)
    assert done.returncode == 0, done.stderr
    assert any(line.startswith("plumber ") for line in done.stdout.splitlines())
