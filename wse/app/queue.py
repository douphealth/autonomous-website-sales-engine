"""Background jobs: a registry of async job functions and two interchangeable queues.

Register a job with ``@job("name")`` on ``async def fn(ctx: JobContext, **kwargs) -> Any``. Enqueue it
with ``await queue.enqueue("name", job_id=..., defer_s=..., **kwargs)``; passing a ``job_id`` makes the
enqueue idempotent (False while a job with that id is queued, waiting to retry, or running).

* :class:`InProcessQueue` runs jobs on asyncio workers in this process (no Redis needed).
* :class:`ArqQueue` hands jobs to ARQ on Redis; ``python -m wse.app.worker`` (or
  ``arq wse.app.worker.WorkerSettings``) executes them.

:func:`get_queue` picks ARQ iff ``REDIS_URL`` is set. Both retry a failing job up to ``MAX_RETRIES``
times with jittered exponential backoff (``BACKOFF_BASE_S * 2**n``, capped); raise
:class:`PermanentJobError` to fail at once. Jobs must be idempotent: a retry, a redelivery after a
crash, or a stop/start can run the same job again.
"""
from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import random
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType, TracebackType
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, runtime_checkable

from .settings import Settings, get_settings

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

JobFunc = Callable[..., Awaitable[Any]]
F = TypeVar("F", bound=JobFunc)

#: Modules imported by :func:`autodiscover` so their ``@job`` functions register (missing ones are skipped).
JOB_MODULES: tuple[str, ...] = ("wse.app.pipeline", "wse.app.scheduler")
#: Upper bound for one backoff delay, in seconds.
DEFAULT_BACKOFF_CAP_S = 300.0
#: How long ``InProcessQueue.stop()`` waits for cancelled workers before abandoning them.
DEFAULT_STOP_TIMEOUT_S = 30.0
#: ARQ's default queue key; producers and the worker must agree on it.
ARQ_QUEUE_NAME = "arq:queue"

log = logging.getLogger("wse.app.queue")
_rng = random.SystemRandom()
_REGISTRY: dict[str, JobFunc] = {}
#: Jobs the in-process queue runs on a worker of their own (``@job(name, own_worker=True)``), so long jobs filling
#: every slot can never hold them back. Regression: with as many campaign runs as WORKER_CONCURRENCY, the scheduler
#: tick (sends, follow-ups, backups, take-downs) waited until a campaign finished.
_OWN_WORKER: set[str] = set()


class UnknownJobError(KeyError):
    """Enqueue or run of a job name that no ``@job`` registered."""


class PermanentJobError(Exception):
    """Raise from a job to fail it immediately, without retries."""


@dataclass
class JobContext:
    """What a job receives as ``ctx``. Each run gets a copy with its own name/id/attempt."""

    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    queue: JobQueue
    #: Shared HTTP client slot (for example an ``httpx.AsyncClient``) set up by the worker or app.
    http: Any = None
    logger: logging.Logger = field(default_factory=lambda: logging.getLogger("wse.app.jobs"))
    job_name: str = ""
    job_id: str = ""
    #: 1 for the first run, 2 for the first retry, ...
    attempt: int = 1


@runtime_checkable
class JobQueue(Protocol):
    async def enqueue(self, name: str, /, *, job_id: str | None = None, defer_s: float = 0.0,
                      **kwargs: Any) -> bool:
        """Queue ``name``; False (and nothing queued) when ``job_id`` is already queued or running.

        ``name`` is positional-only, so a job may take a ``name`` keyword; ``job_id`` and ``defer_s``
        are reserved and never reach the job. Keyword values must be JSON/pickle-friendly for ARQ.
        """
        ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def join(self, timeout: float | None = None) -> None:  # noqa: ASYNC109 - contract signature
        """Wait until every queued job has finished; raise ``TimeoutError`` after ``timeout`` seconds."""
        ...


def job(name: str, *, own_worker: bool = False) -> Callable[[F], F]:
    """Register an ``async def fn(ctx: JobContext, **kwargs)`` under ``name``. ``own_worker``: the in-process queue
    runs it on a dedicated worker, never behind long jobs (keep such jobs short and few)."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("job name must be a non-empty string")

    def register(fn: F) -> F:
        candidate: object = fn  # checked via a copy so the narrowing does not erase F
        if not inspect.iscoroutinefunction(candidate):
            raise TypeError(f"@job({name!r}) needs an async function, got {fn!r}")
        existing = _REGISTRY.get(name)
        if existing is not None and existing is not fn and _qualified(existing) != _qualified(fn):
            raise ValueError(f"job {name!r} is already registered to {_qualified(existing)}")
        _REGISTRY[name] = fn
        if own_worker:
            _OWN_WORKER.add(name)
        return fn

    return register


def _qualified(fn: JobFunc) -> str:
    return f"{getattr(fn, '__module__', '?')}.{getattr(fn, '__qualname__', repr(fn))}"


def registry() -> Mapping[str, JobFunc]:
    """Read-only view of the registered jobs."""
    return MappingProxyType(_REGISTRY)


def get_job(name: str) -> JobFunc:
    try:
        return _REGISTRY[name]
    except KeyError:
        raise UnknownJobError(name) from None


def unregister(name: str) -> None:
    """Remove a job (tests)."""
    _REGISTRY.pop(name, None)
    _OWN_WORKER.discard(name)


def autodiscover(modules: Iterable[str] = JOB_MODULES) -> list[str]:
    """Import job modules so their ``@job`` decorators run; return the ones imported.

    A module that does not exist is skipped; an import error inside an existing module propagates.
    """
    imported: list[str] = []
    for module in modules:
        try:
            importlib.import_module(module)
        except ModuleNotFoundError as exc:
            if exc.name is not None and (exc.name == module or module.startswith(exc.name + ".")):
                continue
            raise
        imported.append(module)
    return imported


def backoff_delay(attempt: int, base_s: float, cap_s: float = DEFAULT_BACKOFF_CAP_S,
                  rng: random.Random | None = None) -> float:
    """Delay before retry number ``attempt`` (1-based): ``base_s * 2**(attempt-1)`` with
    equal jitter (50-100 % of that), capped at ``cap_s``."""
    raw = base_s * (2 ** max(0, attempt - 1))
    jittered = raw * (0.5 + 0.5 * (rng or _rng).random())
    return float(min(cap_s, jittered))


@dataclass(frozen=True)
class JobFailure:
    """A job that failed for good (after its retries, or with :class:`PermanentJobError`)."""

    name: str
    job_id: str
    attempts: int
    error: str


@dataclass(frozen=True)
class _Item:
    name: str
    job_id: str
    kwargs: Mapping[str, Any]
    attempt: int = 1


class InProcessQueue:
    """asyncio workers in this process. ``concurrency`` jobs run at once (default ``WORKER_CONCURRENCY``).

    A job waiting for its retry does not hold a worker slot. ``stop()`` cancels running jobs and
    drops pending ones (they must be re-enqueued; jobs are idempotent by contract). A job that
    swallows the cancellation still ends its worker when it returns; one that keeps running is
    abandoned (and logged) after ``stop_timeout_s`` so shutdown cannot hang.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        concurrency: int | None = None,
        *,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        http: Any = None,
        logger: logging.Logger | None = None,
        max_retries: int | None = None,
        backoff_base_s: float | None = None,
        backoff_cap_s: float = DEFAULT_BACKOFF_CAP_S,
        rng: random.Random | None = None,
        max_failures_kept: int = 1000,
        stop_timeout_s: float = DEFAULT_STOP_TIMEOUT_S,
    ) -> None:
        self.settings = settings or get_settings()
        self.concurrency = self.settings.worker_concurrency if concurrency is None else concurrency
        if self.concurrency < 1:
            raise ValueError("concurrency must be >= 1")
        self.max_retries = self.settings.max_retries if max_retries is None else max_retries
        self.backoff_base_s = self.settings.backoff_base_s if backoff_base_s is None else backoff_base_s
        self.backoff_cap_s = backoff_cap_s
        self.stop_timeout_s = stop_timeout_s
        self.logger = logger or log
        self.failures: deque[JobFailure] = deque(maxlen=max_failures_kept)
        self._rng = rng
        self._session_factory = session_factory
        self._http = http
        self._context: JobContext | None = None
        self._ready: asyncio.Queue[_Item] = asyncio.Queue()
        self._ready_own: asyncio.Queue[_Item] = asyncio.Queue()  # jobs registered with own_worker=True
        self._active: set[str] = set()  # queued, deferred, waiting to retry, or running
        self._idle = asyncio.Event()
        self._idle.set()
        self._timers: set[asyncio.Task[None]] = set()
        self._workers: list[asyncio.Task[None]] = []
        self._running = 0
        self._done = 0
        self._failed = 0
        self._retried = 0
        self._started = False
        self._stopped = False

    # -- context ---------------------------------------------------------------------------
    @property
    def context(self) -> JobContext:
        """The shared job context (the session factory is created on first use)."""
        if self._context is None:
            factory = self._session_factory
            if factory is None:
                from .db import session_factory

                factory = session_factory(self.settings)
            self._context = JobContext(settings=self.settings, session_factory=factory, queue=self,
                                       http=self._http)
        return self._context

    # -- JobQueue --------------------------------------------------------------------------
    async def enqueue(self, name: str, /, *, job_id: str | None = None, defer_s: float = 0.0,
                      **kwargs: Any) -> bool:
        if self._stopped:
            raise RuntimeError("queue is stopped")
        if name not in _REGISTRY:
            raise UnknownJobError(name)
        jid = job_id or uuid.uuid4().hex
        if jid in self._active:
            return False
        self._active.add(jid)
        self._idle.clear()
        item = _Item(name=name, job_id=jid, kwargs=dict(kwargs))
        if defer_s > 0:
            self._schedule(item, defer_s)
        else:
            self._lane(item.name).put_nowait(item)
        return True

    async def start(self) -> None:
        if self._stopped:
            raise RuntimeError("queue is stopped")
        if self._started:
            return
        self._started = True
        self._workers = [asyncio.create_task(self._worker(), name=f"wse-job-worker-{n}")
                         for n in range(self.concurrency)]
        self._workers.append(asyncio.create_task(self._worker(self._ready_own), name="wse-job-worker-own"))

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        tasks = [*self._workers, *self._timers]
        for task in tasks:
            task.cancel()
        done, stuck = await asyncio.wait(tasks, timeout=self.stop_timeout_s) if tasks else (set(), set())
        for task in done:
            if not task.cancelled() and task.exception() is not None:
                self.logger.error("queue task %s ended with an error", task.get_name(), exc_info=task.exception())
        if stuck:
            self.logger.error("queue stop: %d task(s) ignored cancellation for %.1fs and were abandoned: %s",
                              len(stuck), self.stop_timeout_s, sorted(t.get_name() for t in stuck))
        self._workers.clear()
        self._timers.clear()
        if self._active:
            self.logger.warning("queue stopped with %d unfinished job(s) dropped", len(self._active))
        self._active.clear()
        self._idle.set()

    async def join(self, timeout: float | None = None) -> None:  # noqa: ASYNC109 - contract signature
        if self._active and not self._started:
            raise RuntimeError("join() on a queue that was never started would wait forever")
        await asyncio.wait_for(self._idle.wait(), timeout)

    def stats(self) -> dict[str, int]:
        """queued (incl. deferred and waiting to retry), running, done, failed, retried."""
        return {"queued": max(0, len(self._active) - self._running), "running": self._running, "done": self._done,
                "failed": self._failed, "retried": self._retried}

    async def __aenter__(self) -> InProcessQueue:
        await self.start()
        return self

    async def __aexit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                        tb: TracebackType | None) -> None:
        await self.stop()

    # -- internals -------------------------------------------------------------------------
    def _lane(self, name: str) -> asyncio.Queue[_Item]:
        return self._ready_own if name in _OWN_WORKER else self._ready

    def _schedule(self, item: _Item, delay_s: float) -> None:
        async def release() -> None:
            await asyncio.sleep(delay_s)
            self._lane(item.name).put_nowait(item)

        task = asyncio.create_task(release(), name=f"wse-job-timer-{item.job_id}")
        self._timers.add(task)
        task.add_done_callback(self._timers.discard)

    async def _worker(self, ready: asyncio.Queue[_Item] | None = None) -> None:
        me = asyncio.current_task()
        source = ready if ready is not None else self._ready
        while True:
            item = await source.get()
            self._running += 1
            try:
                await self._run(item)
            finally:
                self._running -= 1
                source.task_done()
            if me is not None and me.cancelling():
                # stop() cancelled this worker but the job swallowed the CancelledError and returned.
                raise asyncio.CancelledError

    async def _run(self, item: _Item) -> None:
        try:
            fn = get_job(item.name)
            ctx = replace(self.context, job_name=item.name, job_id=item.job_id, attempt=item.attempt)
            await fn(ctx, **item.kwargs)
        except asyncio.CancelledError as exc:
            task = asyncio.current_task()
            if task is None or task.cancelling():
                raise  # the queue is stopping
            self._failed_attempt(item, exc)  # the job cancelled something of its own and let it escape
        except Exception as exc:
            self._failed_attempt(item, exc)
        else:
            self._done += 1
            self._finish(item.job_id)

    def _failed_attempt(self, item: _Item, exc: BaseException) -> None:
        retryable = not isinstance(exc, PermanentJobError | UnknownJobError)
        if retryable and item.attempt <= self.max_retries:
            delay = backoff_delay(item.attempt, self.backoff_base_s, self.backoff_cap_s, self._rng)
            self._retried += 1
            self.logger.warning("job %s[%s] attempt %d failed (%s: %s); retrying in %.2fs", item.name,
                                item.job_id, item.attempt, type(exc).__name__, exc, delay)
            self._schedule(replace(item, attempt=item.attempt + 1), delay)
            return
        self._failed += 1
        self.failures.append(JobFailure(item.name, item.job_id, item.attempt, f"{type(exc).__name__}: {exc}"))
        self.logger.error("job %s[%s] failed after %d attempt(s)", item.name, item.job_id, item.attempt,
                          exc_info=exc)
        self._finish(item.job_id)

    def _finish(self, job_id: str) -> None:
        self._active.discard(job_id)
        if not self._active:
            self._idle.set()


class ArqQueue:
    """Producer side of ARQ on Redis (``REDIS_URL``). The pool is created on first use.

    ``pool`` injects an existing ``ArqRedis`` (not closed by :meth:`stop`); ``pool_factory`` is an
    async callable returning one (closed by :meth:`stop`). Both exist for the worker and for tests.

    Job ids follow the :class:`JobQueue` contract on both backends: an id is refused only while that
    job is queued, deferred, retrying or running. ARQ also refuses an id while it keeps the finished
    job's result; the worker keeps none (``keep_result = 0``), and :meth:`enqueue` drops a leftover
    result of a finished job (for example from a worker with other settings) and queues the id again.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        pool: Any = None,
        pool_factory: Callable[[], Awaitable[Any]] | None = None,
        queue_name: str = ARQ_QUEUE_NAME,
        poll_interval_s: float = 0.25,
    ) -> None:
        self.settings = settings or get_settings()
        if pool is None and pool_factory is None and not self.settings.redis_url:
            raise ValueError("ArqQueue needs REDIS_URL (or an injected pool)")
        self.queue_name = queue_name
        self.poll_interval_s = poll_interval_s
        self._pool = pool
        self._pool_factory = pool_factory
        self._owns_pool = False
        self._start_lock = asyncio.Lock()  # concurrent first uses share one pool
        self._enqueued = 0
        self._duplicates = 0

    async def _connect(self) -> Any:
        from arq import create_pool
        from arq.connections import RedisSettings

        if not self.settings.redis_url:
            raise ValueError("REDIS_URL is not set")
        return await create_pool(RedisSettings.from_dsn(self.settings.redis_url), default_queue_name=self.queue_name)

    async def start(self) -> None:
        if self._pool is not None:
            return
        async with self._start_lock:
            if self._pool is None:  # another caller may have connected while this one waited
                factory = self._pool_factory or self._connect
                pool = await factory()
                self._pool, self._owns_pool = pool, True

    async def stop(self) -> None:
        pool, owned = self._pool, self._owns_pool
        if pool is None or not owned:
            return
        self._pool, self._owns_pool = None, False
        close = getattr(pool, "aclose", None) or getattr(pool, "close", None)
        if close is not None:
            await close()

    async def enqueue(self, name: str, /, *, job_id: str | None = None, defer_s: float = 0.0,
                      **kwargs: Any) -> bool:
        if name not in _REGISTRY:
            raise UnknownJobError(name)
        await self.start()
        defer_by = defer_s if defer_s > 0 else None
        queued = await self._pool.enqueue_job(name, _job_id=job_id, _queue_name=self.queue_name, _defer_by=defer_by,
                                              **kwargs)
        if queued is None and job_id is not None and await self._release_finished(job_id):
            queued = await self._pool.enqueue_job(name, _job_id=job_id, _queue_name=self.queue_name,
                                                  _defer_by=defer_by, **kwargs)
        if queued is None:
            self._duplicates += 1
            return False
        self._enqueued += 1
        return True

    async def release_stale(self, job_id: str) -> bool:
        """Clear the in-progress marker a killed worker left on ``job_id``, so a live worker picks the job up now.

        ARQ keeps that marker for its longest job timeout plus 10 s (6 h, from the campaign run), so a worker killed
        mid-run stalled the campaign for hours. Call only when nothing runs the job: the scheduler calls it for a
        campaign whose run lease has expired (a live run renews it every 30 s). True when a marker was cleared."""
        from arq.constants import in_progress_key_prefix

        await self.start()
        return bool(await self._pool.delete(in_progress_key_prefix + job_id))

    async def _release_finished(self, job_id: str) -> bool:
        """Delete the stored result of a finished ``job_id`` so the id can be queued again.

        False (nothing deleted) while the job itself still exists: queued, deferred, retrying or running.
        """
        from arq.constants import job_key_prefix, result_key_prefix

        if await self._pool.exists(job_key_prefix + job_id):
            return False
        return bool(await self._pool.delete(result_key_prefix + job_id))

    async def join(self, timeout: float | None = None) -> None:  # noqa: ASYNC109 - contract signature
        """Poll Redis until the queue is empty (ARQ removes a job from it when the job finishes)."""
        await self.start()
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + timeout
        while True:
            pending = int(await self._pool.zcard(self.queue_name))
            if pending == 0:
                return
            if deadline is not None and loop.time() >= deadline:
                raise TimeoutError(f"{pending} job(s) still queued after {timeout}s")
            await asyncio.sleep(self.poll_interval_s)

    def stats(self) -> dict[str, int]:
        """Producer-side counters only (the worker process owns execution stats)."""
        return {"enqueued": self._enqueued, "duplicates": self._duplicates}


def get_queue(settings: Settings | None = None, **kwargs: Any) -> InProcessQueue | ArqQueue:
    """ARQ when ``REDIS_URL`` is set, otherwise an in-process queue (``kwargs`` go to the constructor)."""
    s = settings or get_settings()
    autodiscover()
    if s.redis_url:
        return ArqQueue(s, **kwargs)
    return InProcessQueue(s, **kwargs)
