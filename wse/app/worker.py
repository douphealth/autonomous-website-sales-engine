"""Job worker process.

* With ``REDIS_URL``: ``python -m wse.app.worker`` (or ``arq wse.app.worker.WorkerSettings``) runs an
  ARQ worker executing the jobs registered with ``@job`` (the campaign pipeline) plus the scheduler tick
  as a cron job every ``SCHEDULER_INTERVAL_S``.
* Without it: ``python -m wse.app.worker`` runs the in-process queue loop with the scheduler. In-process
  jobs live in memory, so this mode only executes what this process enqueues: the scheduler resumes
  CREATED/RUNNING campaigns from the database and sends approved messages, and the periodic ``tick``
  job runs when one is registered. The API process (``uvicorn api.main:app``) runs its own in-process
  queue and scheduler, so it needs no separate worker without Redis.

Retry semantics match :class:`~wse.app.queue.InProcessQueue`: a failing job is retried up to
``MAX_RETRIES`` times with jittered exponential backoff, and :class:`~wse.app.queue.PermanentJobError`
fails it at once.

Settings changed in the dashboard reach this process without a restart: the worker reads the environment once at
startup, and every ``campaign_run``, ``preview_rebuild`` and ``scheduler_tick`` job layers the dashboard's values
(stored in the database) on top when it starts (:func:`wse.app.settings_store.effective_settings`). The scheduler
tick also runs the autopilot and the daily SQLite backup. Secrets saved from the dashboard are decrypted with
SECRET_KEY or ``<WSE_DATA_DIR>/secret.key``: a worker on another machine or container needs the same SECRET_KEY.
Tuning values read at startup (``WORKER_CONCURRENCY``, ``MAX_RETRIES``, ``SCHEDULER_INTERVAL_S``, ``REDIS_URL``,
``DATABASE_URL``) are not dashboard settings and still need a restart.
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
#: Key of the worker's own database engine in ARQ's ctx dict (disposed on shutdown).
ENGINE_KEY = "wse_engine"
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
    from .pipeline import JOB_TIMEOUTS

    return [
        func(arq_adapter(name, fn, max_retries=s.max_retries, backoff_base_s=s.backoff_base_s),
             name=name, max_tries=s.max_retries + 1, keep_result=KEEP_RESULT_S, timeout=JOB_TIMEOUTS.get(name))
        for name, fn in sorted(registry().items())
    ]


def cron_schedule(interval_s: float) -> dict[str, set[int] | int]:
    """ARQ cron fields that fire about every ``interval_s`` seconds (whole seconds below a minute, else minutes)."""
    seconds = max(1, round(interval_s))
    if seconds < 60:
        return {"second": set(range(0, 60, seconds))}
    return {"minute": set(range(0, 60, max(1, min(60, seconds // 60)))), "second": 0}


def build_cron_jobs(settings: Settings | None = None) -> list[CronJob]:
    """The optional ``tick`` job (when registered) and the campaign scheduler (every ``SCHEDULER_INTERVAL_S``)."""
    s = settings or get_settings()
    autodiscover()
    jobs: list[CronJob] = []
    fn = registry().get(TICK_JOB)
    if fn is not None:
        adapter = arq_adapter(TICK_JOB, fn, max_retries=0, backoff_base_s=s.backoff_base_s)
        seconds = set(range(0, 60, int(TICK_INTERVAL_S)))
        jobs.append(cron(adapter, name=f"cron:{TICK_JOB}", second=seconds, unique=True, run_at_startup=True,
                         keep_result=KEEP_RESULT_S))
    from .scheduler import SCHEDULER_JOB

    scheduler = registry().get(SCHEDULER_JOB)
    if scheduler is not None:
        adapter = arq_adapter(SCHEDULER_JOB, scheduler, max_retries=0, backoff_base_s=s.backoff_base_s)
        schedule = cron_schedule(s.scheduler_interval_s)
        jobs.append(cron(adapter, name=f"cron:{SCHEDULER_JOB}", minute=schedule.get("minute"),
                         second=schedule.get("second", 0), unique=True, run_at_startup=True,
                         keep_result=KEEP_RESULT_S, timeout=max(60.0, s.scheduler_interval_s * 10)))
    return jobs


async def startup(ctx: dict[Any, Any]) -> None:
    """ARQ on_startup: settings, session factory and a producer queue sharing the worker's Redis pool."""
    settings = get_settings()
    # hide_parameters: a failed job's error (logged by ARQ) never carries row values such as business names.
    engine = ctx[ENGINE_KEY] = db.create_engine_for(settings, hide_parameters=True)
    ctx[CTX_KEY] = JobContext(settings=settings, session_factory=db.session_factory(engine=engine),
                              queue=ArqQueue(settings, pool=ctx["redis"]))
    log.info("worker started: %d job(s), max_jobs=%d", len(registry()), settings.worker_concurrency)


async def shutdown(ctx: dict[Any, Any]) -> None:
    job_ctx: JobContext | None = ctx.get(CTX_KEY)
    if job_ctx is not None and job_ctx.http is not None and hasattr(job_ctx.http, "aclose"):
        await job_ctx.http.aclose()
    await _close_verify_clients()
    engine = ctx.pop(ENGINE_KEY, None)
    if engine is not None:
        await engine.dispose()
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
                        tick_interval_s: float = TICK_INTERVAL_S, queue: InProcessQueue | None = None,
                        scheduler: bool = False) -> InProcessQueue:
    """Run an in-process queue until ``stop_event`` is set (or SIGINT/SIGTERM); returns the stopped queue.

    ``scheduler=True`` also runs the campaign scheduler (:func:`wse.app.scheduler.run_scheduler`) every
    ``SCHEDULER_INTERVAL_S``.
    """
    s = settings or get_settings()
    autodiscover()
    stop = stop_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):  # Windows / non-main thread
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
    engine = None
    if queue is None:
        # hide_parameters: a failed job's logged error never carries row values such as business names.
        engine = db.create_engine_for(s, hide_parameters=True)
    q = queue or InProcessQueue(s, session_factory=db.session_factory(engine=engine))
    await q.start()
    log.info("in-process worker started (concurrency=%d, jobs=%s)", q.concurrency, sorted(registry()))
    scheduler_task: asyncio.Task[None] | None = None
    if scheduler:
        from .scheduler import run_scheduler

        scheduler_task = asyncio.create_task(run_scheduler(q, s, stop), name="wse-scheduler")
    try:
        while not stop.is_set():
            if TICK_JOB in registry():
                await q.enqueue(TICK_JOB, job_id=TICK_JOB)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), tick_interval_s)
    finally:
        stop.set()
        if scheduler_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await scheduler_task
        for sig in installed:
            loop.remove_signal_handler(sig)
        await q.stop()
        await _close_verify_clients()
        if engine is not None:
            await engine.dispose()
        await db.dispose_engines()
    return q


async def _close_verify_clients() -> None:
    from .verify.service import aclose_shared

    with contextlib.suppress(Exception):
        await aclose_shared()


#: Libraries that log every outbound request URL at INFO (httpx) or connection details at DEBUG (httpcore). Those
#: URLs can be capabilities (the alert link) or name businesses (search queries, enrichment lookups), so the
#: worker's INFO logging never shows them.
QUIET_LOGGERS = ("httpx", "httpcore")


def configure_logging(level: int = logging.INFO) -> None:
    """The worker's log format at ``level``, with the HTTP client libraries held at WARNING."""
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(max(level, logging.WARNING))


def main() -> int:
    configure_logging()
    settings = get_settings()
    if settings.redis_url:
        from arq.worker import run_worker

        run_worker(WorkerSettings)  # type: ignore[arg-type]
        return 0
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(_main_inprocess(settings))
    return 0


async def _main_inprocess(settings: Settings) -> None:
    from .pipeline import ensure_schema

    await ensure_schema(settings)  # a local SQLite file is migrated to the Alembic head; other backends: alembic
    await run_inprocess(settings, scheduler=True)


if __name__ == "__main__":
    raise SystemExit(main())
