"""The ARQ queue against a real Redis (``WSE_TEST_REDIS_URL``; CI's ``postgres`` job). The other queue tests use a
fake pool; these prove the contract on the real thing: queued jobs survive a restart of the producer (unlike the
in-process queue, which drops what it holds when it stops), an id is never run twice while it is pending, a
finished id can be queued again, and a failing job is retried a bounded number of times."""
from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from arq.connections import RedisSettings, create_pool
from arq.worker import Worker

from wse.app import queue as q
from wse.app import worker
from wse.app.settings import Settings

from .conftest import REDIS_URL

pytestmark = pytest.mark.redis


@pytest.fixture
def jobs() -> Iterator[Callable[[str, q.JobFunc], None]]:
    names: list[str] = []

    def register(name: str, fn: q.JobFunc) -> None:
        q.job(name)(fn)
        names.append(name)

    yield register
    for name in names:
        q.unregister(name)


@pytest.fixture
def redis_settings(settings: Settings) -> Settings:
    return dataclasses.replace(settings, redis_url=REDIS_URL, max_retries=2, backoff_base_s=0.01)


async def _drain(settings: Settings, queue_name: str, names: set[str]) -> None:
    """Run one ARQ worker in burst mode until the queue is empty (the production worker's functions)."""
    functions = [f for f in worker.build_functions(settings) if f.name in names]
    w = Worker(functions=functions, redis_settings=RedisSettings.from_dsn(REDIS_URL), queue_name=queue_name,
               burst=True, poll_delay=0.05, keep_result=worker.KEEP_RESULT_S, handle_signals=False,
               max_tries=settings.max_retries + 1, on_startup=worker.startup, on_shutdown=worker.shutdown)
    try:
        await w.main()
    finally:
        await w.close()


async def test_a_queued_job_survives_a_restart_and_runs_once(
        redis_settings: Settings, jobs: Callable[[str, q.JobFunc], None]) -> None:
    ran: list[str] = []

    async def build(ctx: q.JobContext, **kwargs: Any) -> None:
        ran.append(kwargs["lead"])

    name, queue_name = f"t.redis.{uuid.uuid4().hex[:8]}", f"arq:test:{uuid.uuid4().hex[:8]}"
    jobs(name, build)
    producer = q.ArqQueue(redis_settings, queue_name=queue_name)
    assert await producer.enqueue(name, job_id="build:lead-1", lead="lead-1") is True
    assert await producer.enqueue(name, job_id="build:lead-1", lead="lead-1") is False  # pending: never twice
    await producer.stop()  # the API process restarts; the job is in Redis, not in its memory

    restarted = q.ArqQueue(redis_settings, queue_name=queue_name)
    try:
        assert await restarted.enqueue(name, job_id="build:lead-1", lead="lead-1") is False  # still pending
        await _drain(redis_settings, queue_name, {name})
        assert ran == ["lead-1"]
        await restarted.join(timeout=5)
        # Finished (the worker keeps no result): the same id can be queued again, e.g. a rebuild.
        assert await restarted.enqueue(name, job_id="build:lead-1", lead="lead-1") is True
        await _drain(redis_settings, queue_name, {name})
        assert ran == ["lead-1", "lead-1"]
    finally:
        await restarted.stop()


async def test_a_failing_job_is_retried_a_bounded_number_of_times(
        redis_settings: Settings, jobs: Callable[[str, q.JobFunc], None]) -> None:
    attempts: list[int] = []

    async def flaky(ctx: q.JobContext, **kwargs: Any) -> str:
        attempts.append(ctx.attempt)
        if kwargs["fail_times"] >= len(attempts):
            raise ConnectionError("provider unreachable")
        return "ok"

    name, queue_name = f"t.redis.{uuid.uuid4().hex[:8]}", f"arq:test:{uuid.uuid4().hex[:8]}"
    jobs(name, flaky)
    producer = q.ArqQueue(redis_settings, queue_name=queue_name)
    try:
        assert await producer.enqueue(name, job_id="flaky:1", fail_times=1)
        await _drain(redis_settings, queue_name, {name})
        assert len(attempts) == 2  # failed once, then succeeded

        attempts.clear()
        assert await producer.enqueue(name, job_id="flaky:2", fail_times=99)
        await _drain(redis_settings, queue_name, {name})
        assert len(attempts) == redis_settings.max_retries + 1  # gave up: never retried forever
        pool = await create_pool(RedisSettings.from_dsn(REDIS_URL))
        try:
            assert int(await pool.zcard(queue_name)) == 0
        finally:
            await pool.aclose()
    finally:
        await producer.stop()


async def test_a_job_left_by_a_killed_worker_runs_once_it_is_released(
        redis_settings: Settings, jobs: Callable[[str, q.JobFunc], None]) -> None:
    """Regression: a worker killed mid-run left ARQ's in-progress marker for the longest job timeout (6 h), so the
    campaign stalled. ``release_stale`` (called once the campaign's lease has expired) lets a live worker resume."""
    from arq.constants import in_progress_key_prefix

    ran: list[str] = []

    async def run(ctx: q.JobContext, **kwargs: Any) -> None:
        ran.append(kwargs["campaign"])

    name, queue_name = f"t.redis.{uuid.uuid4().hex[:8]}", f"arq:test:{uuid.uuid4().hex[:8]}"
    jobs(name, run)
    producer = q.ArqQueue(redis_settings, queue_name=queue_name)
    job_id = f"campaign_run:{uuid.uuid4().hex[:8]}"
    pool = await create_pool(RedisSettings.from_dsn(REDIS_URL))
    try:
        assert await producer.enqueue(name, job_id=job_id, campaign="c1")
        # What a worker killed mid-run leaves behind: the job still queued, marked in progress for 6 h.
        await pool.psetex(in_progress_key_prefix + job_id, 6 * 3600 * 1000, b"1")
        assert await producer.enqueue(name, job_id=job_id, campaign="c1") is False  # still blocked
        assert await producer.release_stale(job_id) is True
        assert int(await pool.exists(in_progress_key_prefix + job_id)) == 0
        await _drain(redis_settings, queue_name, {name})
        assert ran == ["c1"]  # resumed, and only once
        assert await producer.release_stale(job_id) is False  # nothing left to clear
    finally:
        await pool.aclose()
        await producer.stop()
