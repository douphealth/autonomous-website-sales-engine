"""Paid-call budget (wse.app.spend): a reservation before every paid call, atomic under concurrency."""
from __future__ import annotations

import asyncio
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.app.test_phase4_copywriter import ANTHROPIC_KEY, Recorder, anthropic_reply, good_copy, plumber_facts
from wse.app import spend
from wse.app.models import SpendEntry
from wse.app.previews.content import deterministic_copy
from wse.app.previews.copywriter import LLM_CALL_RESERVE_USD, generate_copy
from wse.app.settings import Settings
from wse.app.verify.search import SERPER_COST_USD, SerperSearch

FAKE_KEY = "test-key-not-real-123"


async def _no_sleep(_s: float) -> None:
    return None


def _scope(sf: async_sessionmaker[AsyncSession], **kw: object) -> spend.SpendScope:
    return spend.SpendScope(sf, **kw)  # type: ignore[arg-type]


async def _rows(sf: async_sessionmaker[AsyncSession]) -> list[tuple[str, float]]:
    async with sf() as s:
        return [(r.status, r.amount_usd) for r in (await s.scalars(select(SpendEntry))).all()]


async def test_no_scope_records_nothing(session_factory: async_sessionmaker[AsyncSession]) -> None:
    assert await spend.reserve("serper", "search", 0.5) is None
    assert await _rows(session_factory) == []


async def test_cap_counts_reserved_settled_and_unknown_but_not_released(
        session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with spend.spend_scope(_scope(session_factory, global_cap_usd=1.0)):
        a = await spend.reserve("serper", "search", 0.4)
        b = await spend.reserve("serper", "search", 0.4)
        assert a is not None and b is not None
        with pytest.raises(spend.BudgetExceeded):
            await spend.reserve("serper", "search", 0.4)  # 1.2 > 1.0
        await b.release()  # not billed: frees its share
        c = await spend.reserve("serper", "search", 0.4)
        assert c is not None
        await a.settle(0.4)
        await c.unknown()  # no answer: still counted
        with pytest.raises(spend.BudgetExceeded):
            await spend.reserve("serper", "search", 0.4)
    assert sorted(s for s, _ in await _rows(session_factory)) == ["released", "settled", "unknown"]
    async with session_factory() as s:
        assert await spend.spent_today(s) == 0.8


async def test_zero_cap_allows_no_paid_call(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with spend.spend_scope(_scope(session_factory, autopilot=True, autopilot_cap_usd=0.0)):
        with pytest.raises(spend.BudgetExceeded):
            await spend.reserve("serper", "search", 0.001)
    assert await _rows(session_factory) == []


async def test_autopilot_cap_ignores_other_campaigns_spend(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with spend.spend_scope(_scope(session_factory)):  # a manual campaign: no cap of its own
        assert await spend.reserve("serper", "search", 5.0) is not None
    async with spend.spend_scope(_scope(session_factory, autopilot=True, autopilot_cap_usd=1.0)):
        assert await spend.reserve("serper", "search", 0.5) is not None


async def test_concurrent_reservations_never_exceed_the_cap(session_factory: async_sessionmaker[AsyncSession]
                                                             ) -> None:
    async def one() -> bool:
        try:
            return await spend.reserve("serper", "search", 0.1) is not None
        except spend.BudgetExceeded:
            return False

    async with spend.spend_scope(_scope(session_factory, global_cap_usd=1.0)):
        results = await asyncio.gather(*(one() for _ in range(25)))
    assert sum(results) == 10
    async with session_factory() as s:
        total = await s.scalar(select(func.sum(SpendEntry.amount_usd)))
    assert total is not None and round(total, 6) <= 1.0


async def test_search_makes_no_request_when_budget_is_spent(session_factory: async_sessionmaker[AsyncSession]
                                                            ) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"organic": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = SerperSearch(FAKE_KEY, client=client, sleep=_no_sleep)
        async with spend.spend_scope(_scope(session_factory, autopilot=True, autopilot_cap_usd=0.0)):
            response = await provider.search("plumber springfield")
    assert sent == [] and response.error == "budget_exhausted" and not response.transient


async def test_search_settles_success_and_keeps_timeouts_counted(session_factory: async_sessionmaker[AsyncSession]
                                                                 ) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("slow", request=request)
        if calls == 2:
            return httpx.Response(429)
        return httpx.Response(200, json={"organic": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = SerperSearch(FAKE_KEY, client=client, max_retries=3, sleep=_no_sleep)
        async with spend.spend_scope(_scope(session_factory, global_cap_usd=10.0)):
            response = await provider.search("q")
    assert response.ok
    rows = sorted(await _rows(session_factory))
    assert rows == sorted([("unknown", SERPER_COST_USD), ("released", 0.0), ("settled", SERPER_COST_USD)])


async def test_copywriter_uses_template_when_budget_is_spent(settings: Settings,
                                                             session_factory: async_sessionmaker[AsyncSession]
                                                             ) -> None:
    facts = plumber_facts()
    anthropic = replace(settings, anthropic_api_key=ANTHROPIC_KEY)
    rec = Recorder(lambda r: httpx.Response(200, json=anthropic_reply(good_copy(facts))))
    async with rec.client() as client, spend.spend_scope(_scope(session_factory, global_cap_usd=0.0)):
        copy = await generate_copy(facts, facts.profession, anthropic, client=client)
    assert rec.requests == []
    assert copy.headline == deterministic_copy(facts).headline and copy.rejected


async def test_copywriter_call_is_recorded_at_its_reserved_ceiling(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession]) -> None:
    facts = plumber_facts()
    anthropic = replace(settings, anthropic_api_key=ANTHROPIC_KEY)
    rec = Recorder(lambda r: httpx.Response(200, json=anthropic_reply(good_copy(facts))))
    async with rec.client() as client, spend.spend_scope(_scope(session_factory, global_cap_usd=5.0)):
        copy = await generate_copy(facts, facts.profession, anthropic, client=client)
    assert copy.rejected == () and len(rec.requests) == 1
    assert await _rows(session_factory) == [("settled", LLM_CALL_RESERVE_USD)]
