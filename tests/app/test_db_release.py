"""A lead step frees its pooled connection before network waits (wse.app.db.release_connection).

Holding one connection per lead through seconds of website checks, AI copy or email lookups exhausted the pool
(5 + 10 by default) once more leads ran at once than that, and the extra leads crashed on a pool timeout.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from tests.app.factories import make_campaign, make_lead
from wse.app import db, pipeline
from wse.app.models import BusinessLead, Campaign
from wse.app.settings import Settings
from wse.app.verify import service
from wse.app.verify.sites import BusinessFacts, ListedCheck

# A file database with a real connection pool (the in-memory test database shares one connection).
pytestmark = pytest.mark.sqlite_only


def _out(engine: AsyncEngine) -> int:
    """Connections checked out of the engine's pool right now."""
    return int(engine.sync_engine.pool.checkedout())  # type: ignore[attr-defined]


@pytest.fixture
async def pooled(tmp_path: Path) -> AsyncIterator[tuple[AsyncEngine, async_sessionmaker[AsyncSession]]]:
    engine = db.create_engine_for(url="sqlite+aiosqlite:///" + (tmp_path / "pool.sqlite3").as_posix())
    await db.init_models(engine)
    try:
        yield engine, db.session_factory(engine=engine)
    finally:
        await engine.dispose()


async def _seed(sf: async_sessionmaker[AsyncSession]) -> tuple[Campaign, BusinessLead]:
    campaign = make_campaign()
    lead = make_lead(campaign, 1, listed_website="http://example-plumbing.invalid/")
    async with sf() as session:
        session.add(campaign)
        await session.flush()
        session.add(lead)
        await session.commit()
    return campaign, lead


async def test_a_read_only_transaction_is_released(
        pooled: tuple[AsyncEngine, async_sessionmaker[AsyncSession]]) -> None:
    engine, sf = pooled
    _, lead = await _seed(sf)
    async with sf() as session:
        loaded = await session.get(BusinessLead, lead.id)
        assert loaded is not None and _out(engine) == 1
        assert await db.release_connection(session) is True
        assert _out(engine) == 0
        assert loaded.name == lead.name  # still usable: nothing expired


async def test_a_transaction_that_wrote_is_kept(pooled: tuple[AsyncEngine, async_sessionmaker[AsyncSession]]
                                               ) -> None:
    engine, sf = pooled
    _, lead = await _seed(sf)
    async with sf() as session:
        loaded = await session.get(BusinessLead, lead.id)
        assert loaded is not None
        loaded.name = "Renamed"
        assert await db.release_connection(session) is False  # pending change
        await session.flush()
        assert await db.release_connection(session) is False  # flushed, not committed
        assert _out(engine) == 1
        await session.rollback()
    async with sf() as session:  # nothing was committed behind the step's back
        assert await session.scalar(select(BusinessLead.name).where(BusinessLead.id == lead.id)) == lead.name
        assert await db.release_connection(session) is True
        await session.commit()
        assert await db.release_connection(session) is False  # no transaction: nothing to release


async def test_verification_holds_no_connection_during_its_website_checks(
        pooled: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], monkeypatch: pytest.MonkeyPatch) -> None:
    engine, sf = pooled
    _, lead = await _seed(sf)
    seen: list[int] = []

    async def listed_check(_http: object, _facts: BusinessFacts, _listed: str | None) -> ListedCheck:
        seen.append(_out(engine))
        raise RuntimeError("stop here: only the connection count matters")

    monkeypatch.setattr(service, "check_listed", listed_check)
    async with sf() as session:
        loaded = await session.get(BusinessLead, lead.id)
        assert loaded is not None
        with pytest.raises(RuntimeError, match="stop here"):
            await service.verify_lead(session, loaded, search=False, domain_index=None,
                                      client=SimpleNamespace(resolver=None))  # type: ignore[arg-type]
    assert seen == [0]  # was 1: the lead's session held a pooled connection through every website check


async def test_a_crashed_lead_task_leaves_an_error_on_the_lead(
        pooled: tuple[AsyncEngine, async_sessionmaker[AsyncSession]], monkeypatch: pytest.MonkeyPatch,
        settings: Settings) -> None:
    _, sf = pooled
    campaign, lead = await _seed(sf)

    async def crash(_run: object, _lead_id: str, *, checking: bool) -> str:
        raise TimeoutError("QueuePool limit reached")  # what a pool timeout looked like

    monkeypatch.setattr(pipeline, "process_lead", crash)
    run = pipeline._Run(settings, sf, campaign.id, pipeline.PipelineDeps(), finished_ok=True)
    counts = await pipeline._process_all(run, [lead.id], 1)
    assert counts["crashed"] == 1
    async with sf() as session:
        stored = await session.get(BusinessLead, lead.id)
        assert stored is not None
        error = (stored.provenance or {})["pipeline"]["last_error"]
    assert error["step"] == "run" and "TimeoutError" in str(error)  # was: only a log line, nothing on the lead
