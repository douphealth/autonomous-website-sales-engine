"""Dashboard-managed settings and the setup checklist.

* ``GET /api/settings``: every dashboard-editable setting, grouped, with its effective value (always null for a
  secret), whether it is configured and where it comes from.
* ``PATCH /api/settings`` ``{values: {KEY: value | null}}``: save (null removes the dashboard value). Unknown or
  environment-only keys and values that do not parse answer 422 ``{detail: [{loc: ["values", KEY], msg}]}``;
  switching practice mode off answers 409 ``{detail, blockers}`` while a live blocker is still open.
* ``GET /api/setup``: the plain-language checklist from first start to going live (with the autopilot's paid
  budget and the alert health, so an unused web-search key and alerts that stopped arriving show as warnings).
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from wse.app.alerts import alert_health
from wse.app.autopilot import load_config
from wse.app.settings_store import (
    LiveBlocked,
    SettingsStore,
    SettingsValidationError,
    build_setup,
    go_live_blockers,
)

from ..auth import require_api
from ..deps import AppState
from ..schemas import LiveBlockedOut, SettingsOut, SettingsPatch, SetupOut
from . import SessionDep, StateDep

router = APIRouter(prefix="/api", dependencies=[Depends(require_api)], tags=["settings"])

MAX_KEYS_PER_PATCH = 100


def _store(state: AppState) -> SettingsStore:
    if state.store is None:
        raise HTTPException(503, "settings are not available yet")
    return state.store


@router.get("/settings", response_model=SettingsOut)
async def read_settings(state: StateDep) -> dict[str, Any]:
    store = _store(state)
    await store.maybe_refresh()
    return store.describe()


@router.patch("/settings", response_model=SettingsOut, responses={409: {"model": LiveBlockedOut}})
async def update_settings(body: SettingsPatch, state: StateDep) -> Any:
    store = _store(state)
    if len(body.values) > MAX_KEYS_PER_PATCH:
        raise HTTPException(422, f"at most {MAX_KEYS_PER_PATCH} settings per request")
    try:
        await store.update(body.values)
    except SettingsValidationError as exc:
        return JSONResponse({"detail": exc.errors}, status_code=422)
    except LiveBlocked as exc:
        return JSONResponse({"detail": "Practice mode stays on until everything live sending needs is in place.",
                             "blockers": exc.blockers}, status_code=409)
    return store.describe()


@router.get("/setup", response_model=SetupOut)
async def setup(state: StateDep, session: SessionDep) -> dict[str, Any]:
    if state.store is not None:
        await state.store.maybe_refresh()
    settings = state.settings
    blockers = await go_live_blockers(session, settings)
    config = await load_config(session)
    return build_setup(settings, blockers, autopilot_enabled=config.enabled, autopilot_configured=config.configured,
                       paid_budget_usd=config.paid_budget_usd_per_day, alert_health=await alert_health(session))


__all__ = ["router"]
