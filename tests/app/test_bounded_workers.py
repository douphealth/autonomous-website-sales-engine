"""Regression: campaign task allocation is bounded by concurrency, not by lead count."""
from __future__ import annotations

import asyncio
from typing import cast

import pytest

from wse.app import pipeline


async def test_large_campaign_reuses_bounded_worker_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    class Run:
        async def stopped(self) -> bool:
            return False

    tasks: set[asyncio.Task[object]] = set()
    seen: list[str] = []

    async def process(run: pipeline._Run, lead_id: str) -> str:
        task = asyncio.current_task()
        assert task is not None
        tasks.add(task)
        await asyncio.sleep(0)
        seen.append(lead_id)
        return "verified"

    monkeypatch.setattr(pipeline, "process_lead", process)
    lead_ids = [str(n) for n in range(1000)]
    counts = await pipeline._process_all(cast(pipeline._Run, Run()), lead_ids, 5)
    assert counts == {"verified": 1000}
    assert sorted(seen) == sorted(lead_ids)
    assert 1 <= len(tasks) <= 5
