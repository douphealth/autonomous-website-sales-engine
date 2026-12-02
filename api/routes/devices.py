"""Device pairing (:mod:`wse.app.devices`).

* ``POST /api/pair`` (public: the code is the credential) ``{code, name}`` -> ``{token, device}``: this browser's own
  key, returned once. Refused from an origin outside ``CORS_ORIGINS`` (403, like any other unsafe request). Errors
  add ``reason``: 400 "invalid", 410 "expired" or "used", 429 "locked" with ``Retry-After`` (too many failures from
  this client or in total; see :class:`wse.app.devices.PairingLimiter`). A caller that is already let in to the API
  (``Authorization`` with API_TOKEN or a device key, or this machine while API_TOKEN is unset) is never limited, so
  a signed-in browser swapping its key for a device key cannot be locked out by strangers.
* ``POST /api/devices/pairing-code`` -> 201 ``{code, expires_at, ttl_s}``: a code for another device.
* ``GET /api/devices`` -> ``{devices: [...], auth}``: active devices, newest first, ``current`` marking the one this
  request came from; ``auth`` says how this request was let in (master, device or loopback).
* ``DELETE /api/devices/{id}`` -> 204 (404 when unknown or already revoked). Revoking this very device is allowed.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from wse.app import devices

from ..auth import CROSS_ORIGIN_MESSAGE, client_ip, origin_allowed, require_api, resolve_auth
from ..schemas import DevicesOut, PairErrorOut, PairIn, PairingCodeOut, PairOut
from . import SessionDep, StateDep

public = APIRouter(prefix="/api", tags=["devices"])
router = APIRouter(prefix="/api", dependencies=[Depends(require_api)], tags=["devices"])

REDEEM_MESSAGES = {
    "invalid": "That pairing code is not right. Check it, or make a new one.",
    "expired": "That pairing code has expired. Make a new one.",
    "used": "That pairing code was already used. Make a new one.",
}


def _locked(wait_s: int) -> JSONResponse:
    minutes = max(1, -(-wait_s // 60))
    detail = (f"Too many wrong pairing codes. Wait {minutes} minute{'s' if minutes != 1 else ''} and try again.")
    return JSONResponse({"detail": detail, "reason": "locked"}, status_code=429,
                        headers={"Retry-After": str(wait_s), "Cache-Control": "no-store"})


@public.post("/pair", response_model=PairOut, responses={
    400: {"model": PairErrorOut}, 410: {"model": PairErrorOut}, 429: {"model": PairErrorOut}})
async def pair(body: PairIn, request: Request, state: StateDep, session: SessionDep) -> Any:
    """Trade a pairing code for this device's own API key."""
    settings = state.settings
    if not origin_allowed(request, settings):
        raise HTTPException(403, CROSS_ORIGIN_MESSAGE)
    # A caller already let in to the API (key, device key, or this machine) can make codes itself, so guessing gains
    # it nothing: it skips the limiter, and a lock set off by strangers never blocks it.
    limited = await resolve_auth(request) is None
    limiter = state.pair_limiter
    ip = client_ip(request, settings)
    stamp = 0.0
    if limited:
        wait_s = limiter.retry_after(ip)
        if wait_s:
            return _locked(wait_s)
        stamp = limiter.failure(ip)  # counted now (a parallel burst cannot slip past); taken back below on success
    try:
        device, key = await devices.redeem_code(session, body.code, body.name)
    except devices.RedeemError as exc:
        return JSONResponse({"detail": REDEEM_MESSAGES[exc.reason], "reason": exc.reason},
                            status_code=400 if exc.reason == "invalid" else 410,
                            headers={"Cache-Control": "no-store"})
    if limited:
        limiter.forgive(ip, stamp)
    out = PairOut.model_validate({"token": key, "device": {"id": device.id, "name": device.name,
                                                            "created_at": device.created_at}})
    return JSONResponse(out.model_dump(mode="json"), headers={"Cache-Control": "no-store"})


@router.post("/devices/pairing-code", response_model=PairingCodeOut, status_code=201)
async def create_pairing_code(request: Request, session: SessionDep) -> Any:
    """A new single-use code (15 minutes) to connect another browser or phone."""
    actor: dict[str, Any] = {"auth": getattr(request.state, "auth", None)}
    if getattr(request.state, "device_id", None):
        actor["device_id"] = request.state.device_id
    issued = await devices.create_pairing_code(session, created_by="dashboard", detail=actor)
    out = PairingCodeOut(code=issued.code, expires_at=issued.expires_at, ttl_s=issued.ttl_s)
    return JSONResponse(out.model_dump(mode="json"), status_code=201, headers={"Cache-Control": "no-store"})


@router.get("/devices", response_model=DevicesOut)
async def list_devices(request: Request, session: SessionDep) -> dict[str, Any]:
    current = getattr(request.state, "device_id", None)
    rows = await devices.list_devices(session)
    return {
        "devices": [{"id": d.id, "name": d.name, "created_at": d.created_at, "last_used_at": d.last_used_at,
                     "current": d.id == current} for d in rows],
        "auth": getattr(request.state, "auth", "loopback"),
    }


@router.delete("/devices/{device_id}", status_code=204, response_class=Response)
async def revoke_device(device_id: str, request: Request, state: StateDep, session: SessionDep) -> Response:
    """Revoke a device's key at once (this browser's own key included)."""
    by: dict[str, Any] = {"auth": getattr(request.state, "auth", None)}
    if getattr(request.state, "device_id", None):
        by["by_device_id"] = request.state.device_id
    if not await devices.revoke_device(session, device_id, detail=by):
        raise HTTPException(404, "no such device")
    state.devices.forget(device_id)
    return Response(status_code=204)


__all__ = ["public", "router"]
