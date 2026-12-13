"""Paid-call budget (wse.app.spend): a reservation before every paid call, atomic under concurrency."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.app.test_phase4_copywriter import ANTHROPIC_KEY, Recorder, anthropic_reply, good_copy, plumber_facts
from tests.app.test_phase5_inbound import _anthropic
from tests.app.test_phase5_support import dry_settings, refuse, seed_lead
from wse.app import spend
from wse.app.enrich import HunterClient, enrich_lead
from wse.app.models import SpendEntry, WebsiteStatus, utcnow
from wse.app.outreach.intent import LLM_CLASSIFY_RESERVE_USD, classify_reply_detailed
from wse.app.previews.content import deterministic_copy
from wse.app.previews.copywriter import LLM_CALL_RESERVE_USD, generate_copy
from wse.app.settings import Settings
from wse.app.states import LeadState, ReasonCode
from wse.app.verify.search import SERPER_COST_USD, SerperSearch

FAKE_KEY = "test-key-not-real-123"


async def _no_sleep(_s: float) -> None:
    return None


def _scope(sf: async_sessionmaker[AsyncSession], **kw: object) -> spend.SpendScope:
    return spend.SpendScope(sf, **kw)  # type: ignore[arg-type]


async def _rows(sf: async_sessionmaker[AsyncSession]) -> list[tuple[str, float]]:
    async with sf() as s:
        return [(r.status, r.amount_usd) for r in (await s.scalars(select(SpendEntry))).all()]


async def test_no_scope_refuses_and_records_nothing(session_factory: async_sessionmaker[AsyncSession]) -> None:
    with pytest.raises(spend.BudgetExceeded):  # fail closed: an unscoped paid call can be neither capped nor recorded
        await spend.reserve("serper", "search", 0.5)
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


# --- closing reservations by outcome, stale reservations, and the remaining paid calls (finalization) ---------


async def test_stale_reservations_are_closed_but_stay_counted(session_factory: async_sessionmaker[AsyncSession]
                                                              ) -> None:
    now = utcnow()
    async with spend.spend_scope(_scope(session_factory, global_cap_usd=1.0)):
        crashed = await spend.reserve("serper", "search", 0.4, now=now)
        fresh = await spend.reserve("serper", "search", 0.4, now=now)
    assert crashed is not None and fresh is not None
    async with session_factory() as s:  # the first one was reserved 20 minutes ago and never settled
        await s.execute(update(SpendEntry).where(SpendEntry.id == crashed.entry_id).values(
            created_at=now - timedelta(minutes=20)))
        await s.commit()
    assert await spend.sweep_stale_reservations(session_factory, now=now) == 1
    assert sorted(await _rows(session_factory)) == [("reserved", 0.4), ("unknown", 0.4)]
    async with session_factory() as s:
        assert await spend.spent_today(s, now=now) == 0.8  # still counted: the cap stays safe
    assert await spend.sweep_stale_reservations(session_factory, now=now) == 0


@pytest.mark.parametrize(("failure", "status", "amount"), [
    (None, "settled", 0.3),
    (httpx.ConnectError("refused"), "released", 0.0),  # never left this machine: not billed
    (httpx.ReadTimeout("slow"), "unknown", 0.3),  # sent, no answer: may be billed
    (asyncio.CancelledError(), "unknown", 0.3),
])
async def test_finish_after_closes_by_outcome(session_factory: async_sessionmaker[AsyncSession],
                                              failure: BaseException | None, status: str, amount: float) -> None:
    async with spend.spend_scope(_scope(session_factory, global_cap_usd=1.0)):
        reservation = await spend.reserve("anthropic", "copywriting", 0.3)
    assert reservation is not None
    await reservation.finish_after(failure)
    assert await _rows(session_factory) == [(status, amount)]


async def test_cancelled_search_keeps_its_cost_counted(session_factory: async_sessionmaker[AsyncSession]) -> None:
    started = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(30)
        return httpx.Response(200, json={"organic": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = SerperSearch(FAKE_KEY, client=client, sleep=_no_sleep)
        async with spend.spend_scope(_scope(session_factory, global_cap_usd=1.0)):
            task = asyncio.create_task(provider.search("q"))
            await asyncio.wait_for(started.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert await _rows(session_factory) == [("unknown", SERPER_COST_USD)]


async def test_copywriter_releases_a_request_that_never_left(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession]) -> None:
    facts = plumber_facts()
    anthropic = replace(settings, anthropic_api_key=ANTHROPIC_KEY)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    rec = Recorder(refused)
    async with rec.client() as client, spend.spend_scope(_scope(session_factory, global_cap_usd=5.0)):
        copy = await generate_copy(facts, facts.profession, anthropic, client=client)
    assert copy.rejected  # the template copy
    assert await _rows(session_factory) == [("released", 0.0)]


async def test_reply_classifier_uses_rules_when_budget_is_spent(
        settings: Settings, session_factory: async_sessionmaker[AsyncSession]) -> None:
    s = replace(settings, anthropic_api_key="fixture-anthropic-key")
    rec = _anthropic("QUESTIONS")
    async with spend.spend_scope(_scope(session_factory, global_cap_usd=0.0)):
        result = await classify_reply_detailed("Hello there, how does this work?", s, http=rec.client())
    assert rec.requests == [] and result.source == "rules"
    async with spend.spend_scope(_scope(session_factory, global_cap_usd=1.0)):
        result = await classify_reply_detailed("Hello there, how does this work?", s, http=rec.client())
    assert len(rec.requests) == 1 and result.source == "llm:anthropic"
    assert await _rows(session_factory) == [("settled", LLM_CLASSIFY_RESERVE_USD)]


async def test_hunter_lookup_respects_the_cap(settings: Settings, session: AsyncSession,
                                              session_factory: async_sessionmaker[AsyncSession]) -> None:
    lead = await seed_lead(session, state=LeadState.PREVIEW_BUILT, reason=ReasonCode.PREVIEW_OK, email=None,
                           phone=None, name="Acme Roofing", listed_website="http://www.acme-roofing.invalid/home",
                           website_status=WebsiteStatus.PARKED)
    await session.commit()
    rec = Recorder(refuse)
    with_key = dry_settings(settings, hunter_api_key="fixture-hunter-key")
    async with spend.spend_scope(_scope(session_factory, global_cap_usd=0.0)):
        result = await enrich_lead(session, lead, with_key,
                                   hunter=HunterClient("fixture-hunter-key", http=rec.client()))
    assert rec.requests == [] and not result.hunter_used
    assert any("paid budget" in e for e in result.errors)


async def test_ledger_summary_separates_uncertain_costs_and_bounds_utc_window(session: AsyncSession) -> None:
    now = datetime(2026, 12, 12, 1, tzinfo=timezone(timedelta(hours=2)))
    assert spend.day_of(now) == "2026-12-11"
    rows = [("2026-12-11", "a", "settled", 0.20), ("2026-12-11", "a", "unknown", 0.05),
            ("2026-12-11", "b", "reserved", 0.04), ("2026-12-11", "b", "released", 0.01),
            ("2026-12-10", "b", "settled", 0.10), ("2026-12-09", "a", "settled", 99.0),
            ("2026-12-12", "a", "settled", 99.0)]
    session.add_all([SpendEntry(day=day, provider=provider, purpose="test", status=status, amount_usd=amount)
                     for day, provider, status, amount in rows])
    await session.commit()
    summary = await spend.ledger_summary(session, days=2, now=now)
    assert summary["start_date"] == "2026-12-10" and summary["end_date"] == "2026-12-11"
    assert summary["days_with_entries"] == 2
    assert summary["today"] == {"ledger_entries": 4, "released_entries": 1, "settled_usd": 0.2,
                                "unknown_usd": 0.05, "reserved_usd": 0.04, "counted_usd": 0.29}
    assert summary["period"] == {"ledger_entries": 5, "released_entries": 1, "settled_usd": 0.3,
                                 "unknown_usd": 0.05, "reserved_usd": 0.04, "counted_usd": 0.39}
    assert await spend.spent_today(session, now=now) == 0.29
    empty = await spend.ledger_summary(session, days=1, now=datetime(2026, 12, 13, tzinfo=UTC))
    assert empty["days_with_entries"] == 0 and empty["by_provider"] == []
    with pytest.raises(ValueError):
        await spend.ledger_summary(session, days=366)


async def test_paid_call_outside_a_spend_scope_fails_closed(session: AsyncSession) -> None:
    """Regression: with no spend scope, ``reserve`` returned None, so the call went out uncapped and unrecorded."""
    with pytest.raises(spend.BudgetExceeded):
        await spend.reserve("serper", "search", SERPER_COST_USD)
    assert await spend.reserve("overpass", "discovery", 0.0) is None  # free calls are unaffected
    async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as client:
        result = await SerperSearch(FAKE_KEY, client=client, sleep=_no_sleep).search("Example Plumbing Austin")
    assert result.error == "budget_exhausted" and result.attempts == 1 and result.cost_usd == 0
    assert await session.scalar(select(func.count()).select_from(SpendEntry)) == 0


@pytest.mark.parametrize("amount", [float("nan"), float("inf"), -0.01])
async def test_invalid_paid_call_amount_refuses_before_reservation(
        session_factory: async_sessionmaker[AsyncSession], amount: float) -> None:
    async with spend.spend_scope(_scope(session_factory, global_cap_usd=1.0)):
        with pytest.raises(spend.BudgetExceeded):
            await spend.reserve("serper", "search", amount)
    assert await _rows(session_factory) == []


async def test_tiny_positive_cost_cannot_round_to_free(
        session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with spend.spend_scope(_scope(session_factory, global_cap_usd=0.0)):
        with pytest.raises(spend.BudgetExceeded):
            await spend.reserve("serper", "search", 0.0000001)
    assert await _rows(session_factory) == []
