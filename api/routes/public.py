"""Public pages: the web UI shell, hosted previews, the claim redirect and unsubscribe links (no token needed)."""
from __future__ import annotations

import logging
import mimetypes
from collections.abc import Mapping
from datetime import UTC, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from wse.app import offers
from wse.app.models import BusinessLead, ConversionEvent, ConversionKind, PreviewSite, utcnow
from wse.app.outreach.errors import ChannelError, ConfigError
from wse.app.outreach.inbound import remove_preview, unsubscribe
from wse.app.outreach.payments import (
    client_reference,
    create_checkout,
    offer_terms,
    payment_link_url,
)
from wse.app.outreach.tokens import verify_unsubscribe_token
from wse.app.outreach.views import record_view
from wse.app.previews.cloudflare import PREVIEW_TTL_DAYS, has_unofficial_label
from wse.app.previews.suppression import suppression_kind
from wse.app.settings import Settings
from wse.app.states import LeadState

from .. import pages
from ..serialize import SCREENSHOT_NAMES, latest_previews, screenshot_file
from . import SessionDep, StateDep

log = logging.getLogger("api.public")
router = APIRouter(include_in_schema=False)

#: The control plane's policy, the same as the Cloudflare Pages build sends (scripts/build-pages.mjs): only its own
#: scripts and styles; images, API calls and preview frames may also come from the operator's API on another host
#: (localhost or a tunnel); no plugins, no <base>, never framed.
UI_CSP = "; ".join((
    "default-src 'self'", "script-src 'self'", "style-src 'self'", "img-src 'self' data: http: https:",
    "connect-src 'self' http: https:", "frame-src 'self' http: https:", "object-src 'none'", "base-uri 'none'",
    "frame-ancestors 'none'"))
UI_HEADERS = {"Content-Security-Policy": UI_CSP, "Referrer-Policy": "no-referrer", "Cache-Control": "no-cache",
              "X-Frame-Options": "DENY", "Cross-Origin-Opener-Policy": "same-origin",
              "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
              "X-Robots-Tag": "noindex, nofollow"}
REDIRECT_HEADERS = {"Referrer-Policy": "no-referrer", "Cache-Control": "no-store", "X-Robots-Tag": "noindex"}


def preview_headers(settings: Settings) -> dict[str, str]:
    """Previews may not run scripts or load anything external; inline styles and self/data images are fine. Only
    this app's own pages (and the UI origins in CORS_ORIGINS) may frame them."""
    ancestors = " ".join(["'self'", *settings.frame_origins])
    csp = ("default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; font-src 'self' data:; "
           f"base-uri 'none'; form-action 'none'; frame-ancestors {ancestors}")
    return {"Content-Security-Policy": csp, "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-cache"}


@router.get("/", response_class=HTMLResponse)
async def index(state: StateDep) -> Response:
    page = state.static_dir / "index.html"
    if page.is_file():
        return FileResponse(page, media_type="text/html; charset=utf-8", headers=UI_HEADERS)
    return pages.ui_fallback()


def preview_expired(preview: PreviewSite, lead: BusinessLead) -> bool:
    """A preview stops being served ``PREVIEW_TTL_DAYS`` after it was built, as its public copy expires, unless the
    business became a customer. Regression: the engine served a preview for ever."""
    if lead.state == LeadState.CLOSED or preview.created_at is None:
        return False
    built = preview.created_at if preview.created_at.tzinfo else preview.created_at.replace(tzinfo=UTC)
    return utcnow() - built > timedelta(days=PREVIEW_TTL_DAYS)


async def _serve_preview(state: Any, session: Any, slug: str, path: str, *,
                         visitor: Mapping[str, str] | None = None) -> Response:
    lead = await session.scalar(select(BusinessLead).where(BusinessLead.slug == slug))
    if lead is None or lead.state == LeadState.DISQUALIFIED:
        return pages.not_found()
    preview = (await latest_previews(session, [lead.id])).get(lead.id)
    if preview is None or await suppression_kind(session, lead) is not None or preview_expired(preview, lead):
        return pages.not_found()
    if not has_unofficial_label((preview.files or {}).get("index.html")):
        return pages.not_found()  # built before the unofficial label: hidden until rebuilt
    headers = preview_headers(state.settings)
    name = path.strip("/") or "index.html"
    if name in SCREENSHOT_NAMES.values():
        stored = preview.screenshot_desktop if name == SCREENSHOT_NAMES["desktop"] else preview.screenshot_mobile
        file = screenshot_file(stored, state.extras["data_dir"])
        if file is None:
            return pages.not_found()
        return FileResponse(file, media_type="image/png", headers=headers)
    content = (preview.files or {}).get(name)
    if not isinstance(content, str):
        return pages.not_found()
    if visitor is not None and name == "index.html":
        try:
            if await record_view(session, lead, visitor):
                await session.commit()
        except Exception:  # noqa: BLE001 - counting a view must never stop the page from being served
            log.warning("could not record a preview view", exc_info=True)
            await session.rollback()
    media_type = mimetypes.guess_type(name)[0] or "text/plain"
    if media_type.startswith("text/") or media_type in ("application/javascript", "application/json"):
        media_type += "; charset=utf-8"
    return Response(content, media_type=media_type, headers=headers)


@router.get("/preview/{slug}")
async def preview(slug: str, request: Request, state: StateDep, session: SessionDep) -> Response:
    """The latest QA-passed preview of a lead (404 page otherwise). Opening the page counts a view of a pitched
    business (wse.app.outreach.views): the "call now" signal."""
    return await _serve_preview(state, session, slug, "", visitor=request.headers)


@router.get("/preview/{slug}/{path:path}")
async def preview_file(slug: str, path: str, request: Request, state: StateDep, session: SessionDep) -> Response:
    return await _serve_preview(state, session, slug, path, visitor=request.headers)


async def _record_claim(session: Any, lead: BusinessLead, target: str) -> None:
    """One CHECKOUT_STARTED event per lead and UTC day (repeat clicks and link scanners are not counted again)."""
    day = utcnow().astimezone(UTC).date().isoformat()
    external_id = f"claim:{lead.id}:{day}"
    if await session.scalar(select(ConversionEvent.id).where(ConversionEvent.external_id == external_id)):
        return
    try:
        async with session.begin_nested():
            session.add(ConversionEvent(lead_id=lead.id, campaign_id=lead.campaign_id,
                                        kind=ConversionKind.CHECKOUT_STARTED, source="claim_page",
                                        external_id=external_id, payload={"target": target}))
    except IntegrityError:
        pass


def _claim_kind(settings: Settings) -> str | None:
    """How a claim is completed with these settings: stripe | payment_link | booking, or None (not available)."""
    if settings.stripe_secret_key:
        return "stripe"
    if settings.stripe_payment_link:
        return "payment_link"
    return "booking" if settings.cal_booking_url else None


@router.get("/claim/{slug}")
async def claim_page(slug: str, state: StateDep, session: SessionDep) -> Response:
    """The claim link's confirmation page: the business, the offer and its price, and one button. Opening it changes
    nothing (regression: a GET created a Stripe Checkout Session and counted "checkout started", so email security
    scanners that open every link inflated both)."""
    lead = await session.scalar(select(BusinessLead).where(BusinessLead.slug == slug))
    if lead is None or lead.state == LeadState.DISQUALIFIED:
        return pages.not_found()
    if lead.state == LeadState.CLOSED:
        return pages.claim_closed()
    kind = _claim_kind(state.settings)
    if kind is None:
        return pages.claim_unavailable(state.settings.operator_reply_email)
    terms = None
    if kind in ("stripe", "payment_link"):  # a Payment Link must charge the OFFER price (checked on payment)
        try:
            terms = offer_terms(state.settings.offer)
        except ConfigError:
            if kind == "stripe":
                kind = "payment_link" if state.settings.stripe_payment_link else "booking"
    includes = offers.includes(state.settings.offer) if terms is not None else ""
    return pages.claim_confirm(lead.name, kind, terms, includes)


@router.post("/claim/{slug}")
async def claim(slug: str, state: StateDep, session: SessionDep) -> Response:
    """The confirm button: record the claim and send the owner to Stripe Checkout (session or payment link) or the
    booking page."""
    settings = state.settings
    lead = await session.scalar(select(BusinessLead).where(BusinessLead.slug == slug))
    if lead is None or lead.state == LeadState.DISQUALIFIED:
        return pages.not_found()
    if lead.state == LeadState.CLOSED:
        return pages.claim_closed()
    target: str | None = None
    kind = "none"
    if settings.stripe_secret_key:
        try:
            result = await create_checkout(session, lead, settings, offer=state.settings.offer, http=state.http)
            target, kind = result.url, "stripe"
        except (ConfigError, ChannelError) as exc:
            log.warning("claim: checkout session unavailable (%s)", type(exc).__name__)
    if target is None and settings.stripe_payment_link:
        try:
            target, kind = payment_link_url(settings.stripe_payment_link, client_reference(lead)), "payment_link"
        except ConfigError as exc:
            log.warning("claim: payment link unusable (%s)", type(exc).__name__)
    if target is None and settings.cal_booking_url:
        target, kind = settings.cal_booking_url, "booking"
    if kind != "stripe":  # create_checkout records its own CHECKOUT_STARTED event for a session
        await _record_claim(session, lead, kind)
    await session.commit()
    if target is None:
        return pages.claim_unavailable(settings.operator_reply_email)
    return RedirectResponse(target, status_code=303, headers=REDIRECT_HEADERS)


@router.get("/checkout/success")
async def checkout_success() -> Response:
    """Where Stripe Checkout returns the customer after paying (regression: this page did not exist, so a customer
    who had just paid saw "Page not found"). It reads nothing from the query and changes nothing: the signed
    webhook records the payment."""
    return pages.checkout_success()


@router.get("/remove/{slug}")
async def remove_page(slug: str, session: SessionDep) -> Response:
    """Confirmation page for taking a preview down (a GET never removes anything: link scanners fetch links)."""
    if await session.scalar(select(BusinessLead.id).where(BusinessLead.slug == slug)) is None:
        return pages.not_found()
    return pages.remove_confirm()


@router.post("/remove/{slug}")
async def remove_post(slug: str, session: SessionDep) -> Response:
    lead = await session.scalar(select(BusinessLead).where(BusinessLead.slug == slug))
    if lead is None:
        return pages.not_found()
    try:
        result = await remove_preview(session, lead)
        await session.commit()
    except Exception as exc:  # never show a trace on a public page
        await session.rollback()
        log.error("preview removal failed (%s)", type(exc).__name__)
        return pages.page("Remove this preview", ["We could not process this right now. Reply \"remove\" to the "
                                                  "message you received and we will take it down."], status=503)
    return pages.remove_customer() if result == "customer" else pages.remove_done()


@router.get("/u/{token}")
async def unsubscribe_page(token: str, state: StateDep) -> Response:
    """Confirmation page (a GET never unsubscribes: link scanners fetch every link)."""
    if verify_unsubscribe_token(token, state.settings) is None:
        return pages.unsubscribe_invalid()
    return pages.unsubscribe_confirm()


@router.post("/u/{token}")
async def unsubscribe_post(token: str, state: StateDep, session: SessionDep) -> Response:
    """The confirm button and RFC 8058 one-click (``List-Unsubscribe=One-Click``) both land here."""
    try:
        result = await unsubscribe(session, token, state.settings)
        await session.commit()
    except Exception as exc:  # never show a trace on a public page
        await session.rollback()
        log.error("unsubscribe failed (%s)", type(exc).__name__)
        return pages.page("Unsubscribe", ["We could not process this right now. Reply \"unsubscribe\" to the "
                                          "message you received and we will remove you right away."], status=503)
    if result.status in ("unsubscribed", "already"):
        return pages.unsubscribe_done()
    return pages.unsubscribe_invalid()


__all__ = ["UI_CSP", "UI_HEADERS", "preview_headers", "router"]
