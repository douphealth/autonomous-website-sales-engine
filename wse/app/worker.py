"""Job worker process.

* With ``REDIS_URL``: ``python -m wse.app.worker`` (or ``arq wse.app.worker.WorkerSettings``) runs an
  ARQ worker executing the jobs registered with ``@job``.
* Without it: ``python -m wse.app.worker`` runs the in-process queue loop. In-process jobs live in
  memory, so this mode only executes what this process enqueues: the periodic ``tick`` job, when one
  is registered (the API process runs its own in-process queue).

Retry semantics match :class:`~wse.app.queue.InProcessQueue`: a failing job is retried up to
``MAX_RETRIES`` times with jittered exponential backoff, and :class:`~wse.app.queue.PermanentJobError`
fails it at once.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from arq.connections import RedisSettings
from arq.cron import CronJob, cron
from arq.typing import WorkerCoroutine
from arq.worker import Function, Retry, func

from . import db
from .queue import (
    DEFAULT_BACKOFF_CAP_S,
    ArqQueue,
    InProcessQueue,
    JobContext,
    JobFunc,
    PermanentJobError,
    autodiscover,
    backoff_delay,
    registry,
)
from .settings import Settings, get_settings

log = logging.getLogger("wse.app.worker")

#: Key under which the worker keeps the shared :class:`JobContext` in ARQ's ctx dict.
CTX_KEY = "wse"
#: Optional periodic job: when a job with this name is registered, the worker runs it every
#: ``TICK_INTERVAL_S`` seconds (ARQ: as a cron job; in-process: with the fixed job id ``"tick"``).
TICK_JOB = "tick"
TICK_INTERVAL_S = 30.0
#: ARQ refuses to enqueue a job id while it keeps that job's result, which would make a finished or
#: failed id unusable for an hour (unlike the in-process queue). Results are never read, so none are kept.
KEEP_RESULT_S = 0


def arq_adapter(name: str, fn: JobFunc, *, max_retries: int, backoff_base_s: float,
                backoff_cap_s: float = DEFAULT_BACKOFF_CAP_S) -> WorkerCoroutine:
    """Wrap a registered job for ARQ: build the per-run :class:`JobContext` from ARQ's ctx and turn a
    retryable failure into ``arq.worker.Retry`` (ARQ itself does not retry ordinary exceptions)."""

    async def run(ctx: dict[Any, Any], *args: Any, **kwargs: Any) -> Any:
        base: JobContext = ctx[CTX_KEY]
        attempt = int(ctx.get("job_try") or 1)
        job_ctx = replace(base, job_name=name, job_id=str(ctx.get("job_id") or ""), attempt=attempt)
        try:
            return await fn(job_ctx, *args, **kwargs)
        except (PermanentJobError, Retry):
            raise
        except Exception as exc:
            if attempt <= max_retries:
                delay = backoff_delay(attempt, backoff_base_s, backoff_cap_s)
                log.warning("job %s attempt %d failed (%s: %s); retrying in %.2fs", name, attempt,
                            type(exc).__name__, exc, delay)
                raise Retry(defer=delay) from exc
            raise

    run.__name__ = run.__qualname__ = f"job_{name}"
    return run


def build_functions(settings: Settings | None = None) -> list[Function]:
    """One ARQ function per registered job (after :func:`~wse.app.queue.autodiscover`)."""
    s = settings or get_settings()
    autodiscover()
    return [
        func(arq_adapter(name, fn, max_retries=s.max_retries, backoff_base_s=s.backoff_base_s),
             name=name, max_tries=s.max_retries + 1, keep_result=KEEP_RESULT_S)
        for name, fn in sorted(registry().items())
    ]


def build_cron_jobs(settings: Settings | None = None) -> list[CronJob]:
    s = settings or get_settings()
    fn = registry().get(TICK_JOB)
    if fn is None:
        return []
    adapter = arq_adapter(TICK_JOB, fn, max_retries=0, backoff_base_s=s.backoff_base_s)
    seconds = set(range(0, 60, int(TICK_INTERVAL_S)))
    return [cron(adapter, name=f"cron:{TICK_JOB}", second=seconds, unique=True, run_at_startup=True,
                 keep_result=KEEP_RESULT_S)]


async def startup(ctx: dict[Any, Any]) -> None:
    """ARQ on_startup: settings, session factory and a producer queue sharing the worker's Redis pool."""
    settings = get_settings()
    ctx[CTX_KEY] = JobContext(settings=settings, session_factory=db.session_factory(settings),
                              queue=ArqQueue(settings, pool=ctx["redis"]))
    log.info("worker started: %d job(s), max_jobs=%d", len(registry()), settings.worker_concurrency)


async def shutdown(ctx: dict[Any, Any]) -> None:
    job_ctx: JobContext | None = ctx.get(CTX_KEY)
    if job_ctx is not None and job_ctx.http is not None and hasattr(job_ctx.http, "aclose"):
        await job_ctx.http.aclose()
    await db.dispose_engines()


def _redis_settings(settings: Settings) -> RedisSettings:
    return RedisSettings.from_dsn(settings.redis_url) if settings.redis_url else RedisSettings()


class WorkerSettings:
    """ARQ entry point: ``arq wse.app.worker.WorkerSettings`` (reads settings at import)."""

    functions: Sequence[Function] = build_functions()
    cron_jobs: Sequence[CronJob] = build_cron_jobs()
    on_startup = startup
    on_shutdown = shutdown
    redis_settings: RedisSettings = _redis_settings(get_settings())
    max_jobs: int = get_settings().worker_concurrency
    max_tries: int = get_settings().max_retries + 1
    #: Also covers failed jobs, whose results ARQ stores with the worker-level setting only.
    keep_result: int = KEEP_RESULT_S


async def run_inprocess(settings: Settings | None = None, *, stop_event: asyncio.Event | None = None,
                        tick_interval_s: float = TICK_INTERVAL_S, queue: InProcessQueue | None = None
                        ) -> InProcessQueue:
    """Run an in-process queue until ``stop_event`` is set (or SIGINT/SIGTERM); returns the stopped queue."""
    s = settings or get_settings()
    autodiscover()
    stop = stop_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):  # Windows / non-main thread
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
    q = queue or InProcessQueue(s)
    await q.start()
    log.info("in-process worker started (concurrency=%d, jobs=%s)", q.concurrency, sorted(registry()))
    try:
        while not stop.is_set():
            if TICK_JOB in registry():
                await q.enqueue(TICK_JOB, job_id=TICK_JOB)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), tick_interval_s)
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        await q.stop()
        await db.dispose_engines()
    return q


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    if settings.redis_url:
        from arq.worker import run_worker

        run_worker(WorkerSettings)  # type: ignore[arg-type]
        return 0
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run_inprocess(settings))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
