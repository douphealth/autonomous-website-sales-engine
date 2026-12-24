"""A repeatable, synthetic benchmark of one campaign, from discovery to the last website retry.

    python tests/bench_pipeline.py --businesses 100                      # this code
    python tests/bench_pipeline.py --businesses 100 --book               # ... with a domain book of the synthetic sites
    python tests/bench_pipeline.py --businesses 100 --tree ../old-copy   # another copy of the repository, same way

Everything outside the engine is a stand-in and nothing leaves this computer: one discovery source returns invented
businesses (555-01xx numbers, ``.test`` sites), and DNS and the web are answered in memory by :class:`Net`, which opens
no socket. The engine itself runs unchanged with its default settings: its queue, its scheduler, its checks, a real
SQLite file. Only waiting is skipped (:class:`Clock`): while nothing computes, the clock jumps to the next timer, so
half an hour of retries takes seconds. Computing time counts as it is, so the times contain this computer's speed.

The mix of businesses (:data:`MIX`) is an assumption, not a measurement: compare two copies of the code with it, do not
read it as a forecast. What each business really has is known here, so a wrong "no website" can be counted.
"""
from __future__ import annotations

import argparse
import asyncio
import errno
import gzip
import io
import json
import os
import random
import selectors
import sqlite3
import ssl
import sys
import tempfile
import time as real_time
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

#: What a business has, how many of 100, and whether it is a lead ("" = it has a good website or cannot be judged).
MIX: tuple[tuple[str, int, str], ...] = (
    ("listed_good", 45, ""), ("listed_outdated", 8, "POOR_SITE"), ("listed_gone", 4, "BROKEN_SITE"),
    ("listed_parked", 3, "PARKED"), ("listed_social", 3, "SOCIAL_ONLY"),
    ("listed_dead_slow", 4, ""), ("listed_slow_then_good", 2, ""), ("listed_blocked", 3, ""),
    ("hidden_guessable", 4, ""), ("hidden_other_name", 4, ""), ("none", 20, "NO_SITE"))
#: These have a website nobody listed: "no website" would be wrong.
HIDDEN = ("hidden_guessable", "hidden_other_name")
FIRST = ("Amber Aspen Barton Birch Canyon Cedar Clover Cobalt Copper Coral Crescent Cypress Dakota Eagle Elder Falcon "
         "Garnet Granite Harbor Hazel Heron Hollow Indigo Ivory Jasper Juniper Laurel Linden Magnolia Maple").split()
SECOND = ("Arbor Basin Bayou Bluff Branch Bridge Brook Cove Creek Crest Dale Fern Field Ford Forge Gate Glen Grove "
          "Haven Heights Hill Knoll Lake Lantern Meadow Mesa Mill Oak Peak Pine Point Prairie Ridge River Shore Spring "
          "Stone Summit Terrace Trail").split()
AREA_CODES = (512, 737, 210, 214, 281, 325, 361, 409, 430, 432)
RECOVERS_AFTER_S = 240.0
DISCOVERY_S = 20.0


# ------------------------------------------------------------------------------------------------ time
class Clock:
    """The real clock plus everything that was only waiting."""

    def __init__(self) -> None:
        self.skipped = 0.0
        self.busy = 0  # database calls and threads at work: real time passes for these

    def now(self) -> float:
        return real_time.monotonic() + self.skipped


CLOCK = Clock()


class _Selector(selectors.DefaultSelector):  # type: ignore[misc, valid-type]
    def select(self, timeout: float | None = None) -> Any:
        if timeout is None or timeout <= 0:
            return super().select(timeout)
        events = super().select(0)
        if events:
            return events
        if CLOCK.busy:
            return super().select(min(timeout, 0.02))
        CLOCK.skipped += timeout
        return []


class Loop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__(_Selector())

    def time(self) -> float:
        return CLOCK.now()

    def run_in_executor(self, executor: Any, func: Any, *args: Any) -> Any:
        CLOCK.busy += 1
        future = super().run_in_executor(executor, func, *args)

        def done(_future: Any) -> None:
            CLOCK.busy -= 1

        future.add_done_callback(done)
        return future

    async def shutdown_default_executor(self, timeout: float | None = None) -> None:  # noqa: ASYNC109
        CLOCK.busy += 1  # threads are ending: their time limit must not be skipped
        try:
            await super().shutdown_default_executor(timeout)
        finally:
            CLOCK.busy -= 1


class _Time:
    """Stands in for the ``time`` module inside the engine."""

    monotonic = staticmethod(CLOCK.now)
    perf_counter = staticmethod(CLOCK.now)

    @staticmethod
    def time() -> float:
        return real_time.time() + CLOCK.skipped

    def __getattr__(self, name: str) -> Any:
        return getattr(real_time, name)


class _AnyDatetime(type):
    def __instancecheck__(cls, value: object) -> bool:
        return isinstance(value, datetime)


class _Datetime(datetime, metaclass=_AnyDatetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
        return datetime.now(tz) + timedelta(seconds=CLOCK.skipped)


COUNT: Counter[str] = Counter()


def install_clock_and_counters() -> None:
    import aiosqlite

    from wse.app import models, states

    models.datetime = states.datetime = _Datetime  # type: ignore[attr-defined, misc]
    for name, module in list(sys.modules.items()):
        if name.split(".")[0] in ("wse", "api", "httpcore") and getattr(module, "time", None) is real_time:
            module.time = _Time()  # type: ignore[attr-defined]

    def counted(original: Any) -> Any:
        async def call(self: Any, *args: Any, **kw: Any) -> Any:
            CLOCK.busy += 1
            try:
                return await original(self, *args, **kw)
            finally:
                CLOCK.busy -= 1
        return call

    connection = aiosqlite.core.Connection
    connection._execute = counted(connection._execute)  # type: ignore[method-assign]
    connection._connect = counted(connection._connect)  # type: ignore[method-assign]
    connection.close = counted(connection.close)  # type: ignore[method-assign]
    fetchall = aiosqlite.Cursor.fetchall

    async def fetchall_counted(self: Any) -> Any:
        rows = await fetchall(self)
        COUNT["db_rows"] += len(rows)  # type: ignore[arg-type]
        return rows

    aiosqlite.Cursor.fetchall = fetchall_counted  # type: ignore[method-assign]


# ------------------------------------------------------------------------------------------------ the stand-in web
def page(name: str, phone: str, *, good: bool = True) -> str:
    modern = ('<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="description" '
              'content="Licensed plumbers in Austin."><script type="application/ld+json">{"@type": "Plumber"}</script>'
              if good else "")
    text = "We fix leaks, install water heaters and clear drains for homes and businesses. " * (8 if good else 1)
    form = '<form action="/quote"><input name="phone"></form>' if good else ""
    return (f'<!doctype html><html lang="en"><head><title>{name} | Plumbers in Austin</title>{modern}</head><body>'
            f'<h1>{name}</h1><p>Plumbing repair in Austin. Call <a href="tel:{phone}">{phone}</a>.</p><p>{text}</p>'
            f'{form}<p>&copy; {datetime.now().year if good else 2011} {name}</p></body></html>')


PARKED = ("<!doctype html><html><head><title>domain</title></head><body><p>This domain is for sale! Buy this domain "
          "today.</p></body></html>")
CHALLENGE = "<!doctype html><html><head><title>Just a moment...</title></head><body>Checking your browser</body></html>"


@dataclass
class Site:
    host: str
    body: str = ""
    status: int = 200
    https: bool = True
    delay_s: float = 0.4
    dead_until: float = 0.0  # no answer at all before this many seconds (inf = never)
    address: str = ""


@dataclass
class Net:
    """DNS and web servers in memory: an address answers only when a synthetic site has it."""

    sites: dict[str, Site] = field(default_factory=dict)
    started: float = 0.0

    def add(self, site: Site) -> None:
        n = len(self.sites) + 1
        site.address = f"23.{n >> 16 & 255}.{n >> 8 & 255}.{n & 255}"
        self.sites[site.host] = site

    def by_address(self, address: str) -> Site | None:
        parts = [int(p) for p in address.split(".")]
        n = (parts[1] << 16) + (parts[2] << 8) + parts[3]
        return list(self.sites.values())[n - 1] if 0 < n <= len(self.sites) else None

    async def resolve(self, host: str) -> Any:
        from wse.app.verify.net import DnsAnswer, DnsStatus

        COUNT["dns_lookups"] += 1
        await asyncio.sleep(0.03)
        site = self.sites.get(host.removeprefix("www."))
        return DnsAnswer(DnsStatus.OK, (site.address,)) if site else DnsAnswer(DnsStatus.NXDOMAIN)


def backend(net: Net) -> Any:
    """The socket layer handed to the engine's HTTP client; it opens no socket."""
    import httpcore

    class Stream(httpcore.AsyncNetworkStream):
        def __init__(self, site: Site) -> None:
            self.site, self.asked, self.answer = site, b"", b""

        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:  # noqa: ASYNC109
            if self.asked.endswith(b"\r\n\r\n"):
                target = self.asked.split(b" ", 2)[1]
                self.asked = b""
                COUNT["web_requests"] += 1
                await asyncio.sleep(self.site.delay_s)
                status, body = (self.site.status, self.site.body) if target in (b"/", b"") else (404, "not found")
                raw = body.encode()
                self.answer = (f"HTTP/1.1 {status} X\r\nContent-Type: text/html; charset=utf-8\r\n"
                               f"Content-Length: {len(raw)}\r\n\r\n").encode() + raw
            part, self.answer = self.answer[:max_bytes], self.answer[max_bytes:]
            return part

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:  # noqa: ASYNC109
            self.asked += buffer

        async def aclose(self) -> None:
            return None

        async def start_tls(self, ssl_context: ssl.SSLContext, server_hostname: str | None = None,
                            timeout: float | None = None) -> httpcore.AsyncNetworkStream:  # noqa: ASYNC109
            await asyncio.sleep(0.05)
            return self

        def get_extra_info(self, info: str) -> Any:
            return False if info == "is_readable" else None

    class Backend(httpcore.AsyncNetworkBackend):
        async def connect_tcp(self, host: str, port: int, timeout: float | None = None,  # noqa: ASYNC109
                              local_address: str | None = None, socket_options: Iterable[Any] | None = None
                              ) -> httpcore.AsyncNetworkStream:
            COUNT["web_connections"] += 1
            site = net.by_address(host)
            if site is not None and CLOCK.now() - net.started < site.dead_until:
                COUNT["web_timeouts"] += 1
                await asyncio.sleep(timeout if timeout is not None else 60.0)
                raise httpcore.ConnectTimeout("timed out")
            await asyncio.sleep(0.05)
            if site is None or (port == 443 and not site.https):
                raise httpcore.ConnectError("refused") from ConnectionRefusedError(errno.ECONNREFUSED, "refused")
            return Stream(site)

        async def sleep(self, seconds: float) -> None:
            await asyncio.sleep(seconds)

    return Backend()


# ------------------------------------------------------------------------------------------------ the businesses
@dataclass(frozen=True)
class Business:
    name: str
    kind: str
    lead: str  # the website status it should end with when it is a lead
    record: Any


def population(count: int, net: Net) -> list[Business]:
    from wse.app.discovery.base import RawBusiness

    rng = random.Random(7)
    names = [f"{a} {b}" for a in FIRST for b in SECOND]
    rng.shuffle(names)
    if count > len(names):
        raise SystemExit(f"at most {len(names)} businesses")
    kinds = [(kind, lead) for kind, share, lead in MIX for _ in range(share)]
    picked = [kinds[i % len(kinds)] for i in range(count)]
    rng.shuffle(picked)
    out = []
    for i, (kind, lead) in enumerate(picked):
        name, core = f"{names[i]} Plumbing", names[i].replace(" ", "").lower()
        phone = f"({AREA_CODES[i // 100 % len(AREA_CODES)]}) 555-01{i % 100:02d}"
        host, delay = f"{core}service.test", rng.uniform(0.2, 1.8)
        website: str | None = f"https://{host}/"
        if kind == "listed_good":
            net.add(Site(host, page(name, phone), delay_s=delay))
        elif kind == "listed_outdated":
            website = f"http://{host}/"
            net.add(Site(host, page(name, phone, good=False), https=False, delay_s=delay))
        elif kind == "listed_parked":
            net.add(Site(host, PARKED, delay_s=delay))
        elif kind == "listed_social":
            website = f"https://www.facebook.com/{core}example"
        elif kind == "listed_dead_slow":
            net.add(Site(host, page(name, phone), dead_until=float("inf")))
        elif kind == "listed_slow_then_good":
            net.add(Site(host, page(name, phone), dead_until=RECOVERS_AFTER_S))
        elif kind == "listed_blocked":
            net.add(Site(host, CHALLENGE, status=403, delay_s=delay))
        elif kind == "hidden_guessable":
            website = None
            net.add(Site(f"{core}plumbing.com", page(name, phone), delay_s=delay))
        elif kind == "hidden_other_name":
            website = None
            net.add(Site(f"{core}plumbingaustintx.com", page(name, phone), delay_s=delay))
        elif kind == "none":
            website = None
        # listed_gone: the name in the listing no longer exists, so no site is added.
        out.append(Business(name, kind, lead, RawBusiness(
            source="osm", source_id=f"node/{i + 1}", name=name, category="plumber", street=f"{i + 1} Example Ave",
            city="Austin", region="TX", postcode="78701", country="US", operating_status="open",
            lat=30.21 + (i % 40) * 0.004, lon=-97.79 + (i // 40) * 0.006, phone=phone, website=website,
            email=f"office@{core}.invalid" if i % 2 else None)))
    return out


class Source:
    name = "osm"

    def __init__(self, businesses: list[Business]) -> None:
        self.businesses = businesses

    def enabled(self, settings: Any) -> bool:
        return True

    async def discover(self, request: Any) -> Any:
        from wse.app.discovery.base import AdapterResult

        await asyncio.sleep(DISCOVERY_S)
        return AdapterResult(self.name, businesses=[b.record for b in self.businesses], requests=1)


# ------------------------------------------------------------------------------------------------ one campaign
def build_book(net: Net) -> dict[str, Any]:
    from wse.app.verify import domainbook

    domains = [*net.sites, *(f"unrelated{n}plumbing.com" for n in range(5000))]
    lines = "".join(f"{n}\t{'.'.join(reversed(d.split('.')))}\t1\n" for n, d in enumerate(domains))
    return dict(domainbook.build(io.BytesIO(gzip.compress(lines.encode())), domainbook.book_path()))


def _status(path: Path, campaign_id: str) -> str:
    """Read outside the engine, so that watching costs it nothing."""
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    try:
        row = db.execute("SELECT status FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
    finally:
        db.close()
    return str(row[0]) if row else "?"


async def run(count: int, *, book: bool, folder: Path) -> dict[str, Any]:
    import sqlalchemy as sa

    from wse.app import db, pipeline
    from wse.app.queue import InProcessQueue, autodiscover
    from wse.app.scheduler import run_scheduler
    from wse.app.settings import get_settings
    from wse.app.verify.net import SafeHttpClient

    settings = get_settings()
    net = Net()
    businesses = population(count, net)
    built = build_book(net) if book else None
    engine = db.create_engine_for(settings)
    await pipeline.ensure_schema(settings, engine=engine)
    install_clock_and_counters()

    def statement(*_args: Any) -> None:
        COUNT["db_statements"] += 1

    sa.event.listen(engine.sync_engine, "before_cursor_execute", statement)
    factory = db.session_factory(engine=engine)
    client = SafeHttpClient(settings, resolver=net, network_backend=backend(net), rng=random.Random(1))
    deps = pipeline.PipelineDeps(adapters=[Source(businesses)], verify_client=client, search=False,
                                 domain_index="auto" if book else None)
    autodiscover()
    queue = InProcessQueue(settings, session_factory=factory, http=deps)
    await queue.start()
    stop = asyncio.Event()
    async with factory() as session:
        campaign = await pipeline.create_campaign(session, region="-97.80,30.20,-97.60,30.40", profession="plumber",
                                                  limits={"max_leads": count})
        campaign_id = campaign.id
        await session.commit()
    COUNT.clear()
    wall, begun, net.started = real_time.monotonic(), _Datetime.now(), CLOCK.now()
    await pipeline.enqueue_campaign(queue, campaign_id)
    scheduler = asyncio.create_task(run_scheduler(queue, settings, stop))
    path = Path(str(engine.url.database))
    while (status := _status(path, campaign_id)) in ("CREATED", "RUNNING"):
        if CLOCK.now() - net.started > 6 * 3600:
            break
        await asyncio.sleep(5.0)
    used = dict(COUNT)
    total = CLOCK.now() - net.started
    stop.set()
    await scheduler
    await queue.stop()
    result = {"businesses": count, "book": built, "status": status,
              "real_seconds": round(real_time.monotonic() - wall, 1), "minutes_total": round(total / 60, 2),
              **{k: used.get(k, 0) for k in (
                  "web_connections", "web_requests", "web_timeouts", "dns_lookups", "db_statements", "db_rows")},
              **await outcome(factory, campaign_id, businesses, begun)}
    result["pages"] = await pages(settings, factory, folder, campaign_id)
    await client.aclose()
    await engine.dispose()
    return result


async def outcome(factory: Any, campaign_id: str, businesses: list[Business], begun: datetime) -> dict[str, Any]:
    import sqlalchemy as sa

    from wse.app.models import BusinessLead, LeadTransition

    truth = {b.name: b for b in businesses}
    async with factory() as session:
        leads = (await session.execute(sa.select(
            BusinessLead.id, BusinessLead.name, BusinessLead.state, BusinessLead.reason_code,
            BusinessLead.website_status).where(BusinessLead.campaign_id == campaign_id))).all()
        moves = (await session.execute(
            sa.select(LeadTransition.lead_id, LeadTransition.to_state, LeadTransition.reason_code, LeadTransition.at)
            .join(BusinessLead, BusinessLead.id == LeadTransition.lead_id)
            .where(BusinessLead.campaign_id == campaign_id).order_by(LeadTransition.at))).all()

    def minutes(at: datetime) -> float:
        return round((at.astimezone() - begun.astimezone()).total_seconds() / 60, 2)

    ready: list[float] = []
    rest: dict[str, float] = {}
    waited: set[str] = set()
    for lead_id, to_state, reason, at in moves:
        if to_state == "PREVIEW_BUILT" and reason == "PREVIEW_OK":
            ready.append(minutes(at))
        if lead_id not in waited:
            rest[lead_id] = minutes(at)
        if reason == "RETRY_TRANSIENT":
            waited.add(lead_id)
    usable = [row for row in leads if row.state in ("PREVIEW_BUILT", "ENRICHED", "OUTREACH_QUEUED", "PITCHED")]
    expected = Counter(b.lead for b in businesses if b.lead)
    right = Counter(str(row.website_status) for row in usable if truth[row.name].lead == str(row.website_status))
    claims = [truth[row.name].kind for row in usable if str(row.website_status) == "NO_SITE"]
    ready.sort()
    return {
        "minutes_first_lead": ready[0] if ready else None,
        "minutes_half_of_the_leads": ready[(len(ready) - 1) // 2] if ready else None,
        "minutes_all_but_the_stragglers": max(rest.values(), default=None), "stragglers": len(waited),
        "usable_leads": len(usable), "usable_leads_right": sum(right.values()),
        "leads_there_are": sum(expected.values()),
        "found_by_kind": {kind: f"{right.get(kind, 0)} of {n}" for kind, n in sorted(expected.items())},
        "wrong_no_website": sum(kind in HIDDEN for kind in claims),
        "no_website_without_ground": sum(kind != "none" for kind in claims),
        "dropped": dict(Counter(str(row.reason_code) for row in leads if row.state == "DISQUALIFIED")),
        "left_open": sorted({str(row.state) for row in leads} - {"DISQUALIFIED", "OUTREACH_QUEUED", "PREVIEW_BUILT",
                                                                 "ENRICHED", "PITCHED"})}


class _NoQueue:
    async def enqueue(self, name: str, /, **kwargs: Any) -> bool:
        return True


async def pages(settings: Any, factory: Any, folder: Path, campaign_id: str) -> dict[str, dict[str, Any]]:
    """What one load of each dashboard address costs, on the database the campaign left."""
    import httpx

    from api.main import create_app

    out: dict[str, dict[str, Any]] = {}
    app = create_app(settings, session_factory=factory, queue=_NoQueue(), background=False, data_dir=folder)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50123))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
            for path in ("/api/overview", "/api/campaigns", f"/api/campaigns/{campaign_id}", "/api/attention",
                         "/api/leads?limit=500", "/api/autopilot", "/api/activity", "/api/leads/today",
                         "/api/leads/to-check"):
                await client.get(path)  # the first load also imports and compiles
                COUNT.clear()
                begun = real_time.perf_counter()
                response = await client.get(path)
                ms = (real_time.perf_counter() - begun) * 1000
                out[path.replace(campaign_id, "{id}")] = {
                    "status": response.status_code, "db_statements": COUNT["db_statements"],
                    "db_rows": COUNT["db_rows"], "kb": round(len(response.content) / 1024, 1), "ms": round(ms, 1)}
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--businesses", type=int, default=100)
    parser.add_argument("--tree", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--book", action="store_true", help="build a domain book of the synthetic sites first")
    args = parser.parse_args()
    tree = args.tree.resolve()
    sys.path[:] = [str(tree), *(p for p in sys.path if Path(p or ".").resolve() != Path(__file__).resolve().parent)]
    with tempfile.TemporaryDirectory(prefix="wse-bench-", ignore_cleanup_errors=True) as name:
        folder = Path(name)
        # An empty environment for the engine: its defaults, no keys, no .env, nothing of the owner's.
        from dataclasses import fields

        from wse.app.settings import DOTENV_ENV, Settings

        for option in fields(Settings):
            os.environ.pop(option.name.upper(), None)
        os.environ |= {DOTENV_ENV: "", "WSE_DATA_DIR": str(folder),
                       "DATABASE_URL": "sqlite+aiosqlite:///" + (folder / "bench.sqlite3").as_posix()}
        with asyncio.Runner(loop_factory=Loop) as runner:
            result = runner.run(run(args.businesses, book=args.book, folder=folder))
    print(json.dumps(result, indent=1))
    return 0 if result["status"] == "COMPLETED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
