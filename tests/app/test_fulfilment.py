"""Orders (wse.app.outreach.fulfilment): payment -> ownership -> approved facts -> final site -> verified live
delivery -> acceptance, with evidence at every step; a refund cancels; "delivered" is never just a click."""
from __future__ import annotations

import io
import zipfile
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from wse.app.alerts import Alert
from wse.app.models import BusinessLead, ConversionEvent, ConversionKind, Order
from wse.app.outreach import fulfilment
from wse.app.outreach.aftersale import delivered_lead_ids
from wse.app.outreach.fulfilment import OrderError
from wse.app.settings import Settings
from wse.app.states import LeadState
from wse.app.verify.net import FetchResult

from .test_payment_safety import _checkout, _deliver, _refund, alerts  # noqa: F401 - fixture
from .test_phase3_support import FakeResolver, LocalWeb, make_client
from .test_phase5_support import seed_lead


class FakeHttp:
    """Answers the live-site check with ``body`` from ``final_url`` (duck-types SafeHttpClient.fetch)."""

    def __init__(self, body: str, *, final_url: str | None = None, status: int = 200, error: str = "") -> None:
        self.body, self.final_url, self.status, self.error = body, final_url, status, error
        self.urls: list[str] = []

    async def fetch(self, url: str, **_kw: Any) -> FetchResult:
        self.urls.append(url)
        return FetchResult(url=url, final_url=self.final_url or url, status=self.status,
                           body=self.body.encode(), error=self.error)


@pytest.fixture
async def web() -> AsyncIterator[LocalWeb]:
    server = LocalWeb(https="bad_cert")
    await server.start()
    yield server
    await server.stop()


async def _paid_lead(session: AsyncSession, settings: Settings) -> BusinessLead:
    lead = await seed_lead(session, state=LeadState.PITCHED)
    await session.commit()
    result = await _deliver(session, settings, "evt_paid", "checkout.session.completed", _checkout(lead, "cs_1"))
    assert result.status == "paid"
    return lead


async def _order(session: AsyncSession, lead: BusinessLead) -> Order:
    order = await fulfilment.get_order(session, lead.id)
    assert order is not None
    return order


async def _to_site_built(session: AsyncSession, settings: Settings, lead: BusinessLead) -> Order:
    order = await _order(session, lead)
    await fulfilment.record_step(session, order, "OWNERSHIP_VERIFIED",
                                 {"method": "listed_phone_call", "note": "Called the listed number, spoke to owner"})
    await fulfilment.record_step(session, order, "FACTS_APPROVED",
                                 {"reference": "reply of 12 Dec, subject Re: your website", "note": "hours confirmed"})
    await fulfilment.build_final_site(session, order, lead, settings)
    await session.commit()
    return order


async def test_a_payment_opens_an_order_with_its_amount(session: AsyncSession, settings: Settings,
                                                        alerts: list[Alert]) -> None:  # noqa: F811
    lead = await _paid_lead(session, settings)
    order = await _order(session, lead)
    assert (order.stage, order.amount_cents, order.currency) == ("PAID", 49900, "USD")
    assert order.payment_ref and order.steps["PAID"]["by"] == "stripe"


async def test_steps_go_in_order_and_need_evidence(session: AsyncSession, settings: Settings,
                                                   alerts: list[Alert]) -> None:  # noqa: F811
    lead = await _paid_lead(session, settings)
    order = await _order(session, lead)
    with pytest.raises(OrderError, match="next step is OWNERSHIP_VERIFIED"):
        await fulfilment.record_step(session, order, "FACTS_APPROVED", {"reference": "x", "note": "long enough note"})
    with pytest.raises(OrderError, match="choose how"):
        await fulfilment.record_step(session, order, "OWNERSHIP_VERIFIED", {"method": "trust me", "note": "x" * 20})
    with pytest.raises(OrderError, match="write what you checked"):
        await fulfilment.record_step(session, order, "OWNERSHIP_VERIFIED", {"method": "document", "note": "ok"})
    with pytest.raises(OrderError, match="engine's own check"):
        await fulfilment.record_step(session, order, "DELIVERED", {"note": "I uploaded it, trust me"})
    with pytest.raises(OrderError, match="next step"):  # no final site before ownership and facts
        await fulfilment.build_final_site(session, order, lead, settings)


async def test_final_site_drops_every_preview_marking(session: AsyncSession, settings: Settings,
                                                      alerts: list[Alert]) -> None:  # noqa: F811
    lead = await _paid_lead(session, settings)
    order = await _to_site_built(session, settings, lead)
    html = order.final_files["index.html"]
    assert order.stage == "SITE_BUILT"
    assert f'<meta name="wse-build" content="{order.build_marker}">' in html
    lowered = html.lower()
    for leftover in ("unofficial", "claim this website", "/remove/", "noindex", "claim-bar"):
        assert leftover not in lowered, leftover
    assert lead.name in html
    with zipfile.ZipFile(io.BytesIO(fulfilment.delivery_package(order))) as archive:
        assert archive.namelist() == ["index.html"] and archive.read("index.html").decode() == html


async def test_delivery_is_verified_on_the_live_site_not_clicked(session: AsyncSession, settings: Settings,
                                                                 alerts: list[Alert]) -> None:  # noqa: F811
    lead = await _paid_lead(session, settings)
    order = await _to_site_built(session, settings, lead)
    url = "https://customer-plumbing.com/"

    other_site = FakeHttp("<!doctype html><html><body>someone else's site</body></html>")
    check = await fulfilment.verify_delivery(session, order, lead, url, other_site)  # type: ignore[arg-type]
    assert not check.ok and "not on that address" in check.reason and order.stage == "SITE_BUILT"

    downgraded = FakeHttp(order.final_files["index.html"], final_url="http://customer-plumbing.com/")
    check = await fulfilment.verify_delivery(session, order, lead, url, downgraded)  # type: ignore[arg-type]
    assert not check.ok and "HTTPS" in check.reason

    for bad in ("http://customer-plumbing.com/", "https://localhost/", "https://10.0.0.5/"):
        check = await fulfilment.verify_delivery(session, order, lead, bad, other_site)  # type: ignore[arg-type]
        assert not check.ok and "public https" in check.reason
    assert lead.id not in await delivered_lead_ids(session)

    live = FakeHttp(order.final_files["index.html"])
    check = await fulfilment.verify_delivery(session, order, lead, url, live)  # type: ignore[arg-type]
    await session.commit()
    assert check.ok and order.stage == "DELIVERED" and order.delivered_url == url
    assert order.steps["DELIVERED"]["evidence"]["marker"] == order.build_marker
    assert lead.id in await delivered_lead_ids(session)

    await fulfilment.record_step(session, order, "ACCEPTED", {"reference": "reply 20 Dec", "note": "customer is happy"})
    assert order.stage == "ACCEPTED"
    with pytest.raises(OrderError, match="complete"):
        await fulfilment.record_step(session, order, "ACCEPTED", {"reference": "again", "note": "again and again"})


async def test_an_invalid_certificate_is_not_delivery(session: AsyncSession, settings: Settings, web: LocalWeb,
                                                      alerts: list[Alert]) -> None:  # noqa: F811
    lead = await _paid_lead(session, settings)
    order = await _to_site_built(session, settings, lead)
    web.page("customer-plumbing.com", order.final_files["index.html"])
    async with make_client(settings, web, FakeResolver()) as client:
        check = await fulfilment.verify_delivery(session, order, lead, "https://customer-plumbing.com/", client)
    assert not check.ok and "tls" in check.reason and order.stage == "SITE_BUILT"


async def test_a_full_refund_cancels_an_undelivered_order(session: AsyncSession, settings: Settings,
                                                          alerts: list[Alert]) -> None:  # noqa: F811
    lead = await _paid_lead(session, settings)
    order = await _order(session, lead)
    result = await _deliver(session, settings, "evt_ref", "charge.refunded",
                            _refund("ch_1", "pi_cs_1", metadata={"lead_id": lead.id}))
    assert result.status == "refunded"
    order = await _order(session, lead)
    await session.refresh(order)
    assert order.stage == fulfilment.CANCELLED and order.steps["CANCELLED"]["evidence"]["reason"] == "payment refunded"
    with pytest.raises(OrderError, match="cancelled"):
        await fulfilment.record_step(session, order, "OWNERSHIP_VERIFIED", {"method": "document", "note": "x" * 12})


async def test_order_is_opened_for_a_customer_who_paid_before_orders_existed(
        session: AsyncSession, settings: Settings, alerts: list[Alert]) -> None:  # noqa: F811
    lead = await _paid_lead(session, settings)
    await session.delete(await _order(session, lead))
    await session.commit()
    order = await fulfilment.order_for_customer(session, lead)
    assert order.stage == "PAID" and order.amount_cents == 49900
    unpaid = await seed_lead(session, i=7, state=LeadState.PITCHED)
    with pytest.raises(OrderError, match="not paid"):
        await fulfilment.order_for_customer(session, unpaid)
    payments = await session.scalars(select(ConversionEvent).where(ConversionEvent.kind == ConversionKind.PAYMENT))
    assert len(list(payments)) == 1
