"""Signed webhooks (no API token; the signature is the authentication). Both are idempotent and safe to replay.

* ``POST /api/webhooks/reply``: inbound replies, bounces and complaints (``X-WSE-Signature`` HMAC or Resend/Svix
  headers under ``REPLY_WEBHOOK_SECRET``; 503 while the secret is unset, 401 for a bad signature).
* ``POST /api/webhooks/stripe``: Stripe events (``Stripe-Signature`` under ``STRIPE_WEBHOOK_SECRET``; 503 while
  unset, 400 for a bad signature as Stripe's docs do, https://docs.stripe.com/webhooks#verify-events).

Bodies are limited to 1 MiB by the app (413 above that).
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from wse.app.outreach.errors import WebhookAuthError
from wse.app.outreach.inbound import handle_reply
from wse.app.outreach.orchestrator import cancel_pending
from wse.app.outreach.payments import handle_stripe_event
from wse.app.spend import SpendScope, spend_scope

from . import StateDep

log = logging.getLogger("api.webhooks")
router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])


@router.post("/reply")
async def reply_webhook(request: Request, state: StateDep) -> JSONResponse:
    settings = state.settings
    if not settings.reply_webhook_secret:
        return JSONResponse({"detail": "REPLY_WEBHOOK_SECRET is not configured"}, status_code=503)
    raw = await request.body()
    async with state.session_factory() as session:
        try:
            # The reply classifier may call a paid LLM: it reserves against the engine-wide cap (wse.app.spend).
            scope = SpendScope(state.session_factory, global_cap_usd=settings.paid_spend_cap_usd_per_day)
            async with spend_scope(scope):
                result = await handle_reply(session, raw, settings, headers=dict(request.headers),
                                            http=state.http)
            await session.commit()
        except WebhookAuthError:
            await session.rollback()
            return JSONResponse({"detail": "invalid or missing webhook signature"}, status_code=401)
        except ValueError as exc:
            await session.rollback()
            return JSONResponse({"detail": str(exc)[:200]}, status_code=400)
        except IntegrityError:  # a concurrent delivery of the same event won
            await session.rollback()
            return JSONResponse({"ok": True, "kind": "duplicate", "intent": None})
    log.info("reply webhook: %s", result.kind)
    return JSONResponse({"ok": True, "kind": result.kind, "intent": result.intent.value if result.intent else None})


#: Payment results after which the business gets no more pitches.
STOP_PITCHES = frozenset({"paid", "awaiting_payment", "already_refunded", "duplicate_charge"})


@router.post("/stripe")
async def stripe_webhook(request: Request, state: StateDep) -> JSONResponse:
    settings = state.settings
    if not settings.stripe_webhook_secret:
        return JSONResponse({"detail": "STRIPE_WEBHOOK_SECRET is not configured"}, status_code=503)
    raw = await request.body()
    async with state.session_factory() as session:
        try:
            result = await handle_stripe_event(session, raw, request.headers.get("stripe-signature"), settings)
            if result.status in STOP_PITCHES and result.lead_id is not None:
                # A paying customer (or one whose payment is settling, or already refunded) gets no more pitches:
                # unsent messages and open call tasks are cancelled.
                await cancel_pending(session, result.lead_id, reason=result.status)
            await session.commit()
        except WebhookAuthError:
            await session.rollback()
            return JSONResponse({"detail": "invalid or missing Stripe signature"}, status_code=400)
        except ValueError as exc:
            await session.rollback()
            return JSONResponse({"detail": str(exc)[:200]}, status_code=400)
        except IntegrityError:
            await session.rollback()
            return JSONResponse({"received": True, "status": "duplicate"})
    log.info("stripe webhook: %s", result.status)
    return JSONResponse({"received": True, "status": result.status})


__all__ = ["router"]
