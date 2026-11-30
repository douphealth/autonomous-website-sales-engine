"""HTTP routes, one module per area."""
from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession

from ..deps import AppState, get_session, get_state

StateDep = Annotated[AppState, Depends(get_state)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]

__all__ = ["SessionDep", "StateDep"]
