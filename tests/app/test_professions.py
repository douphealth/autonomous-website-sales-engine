"""Shared profession registry: keys, aliases and engine trade links."""

from __future__ import annotations

import pytest

from wse import config
from wse.app import professions
from wse.app.professions import Family


def test_keys_are_unique_and_complete() -> None:
    assert len(set(professions.KEYS)) == len(professions.KEYS)
    for required in ("plumber", "electrician", "restaurant", "dentist", "roofer", "hvac", "auto_repair"):
        assert required in professions.PROFESSIONS


@pytest.mark.parametrize(
    ("text", "key"),
    [("Plumbers", "plumber"), ("plumbing", "plumber"), ("HVAC", "hvac"), ("heating and cooling", "hvac"),
     ("auto repair", "auto_repair"), ("Auto-Repair", "auto_repair"), ("mechanic", "auto_repair"),
     ("Dentists", "dentist"), ("restaurant", "restaurant"), ("general contractor", "general_contractor")],
)
def test_resolve_free_text(text: str, key: str) -> None:
    found = professions.resolve(text)
    assert found is not None
    assert found.key == key


def test_unknown_text_resolves_to_none() -> None:
    assert professions.resolve("") is None
    assert professions.resolve("astronaut") is None


def test_engine_trades_exist_and_tiers_are_bounded() -> None:
    for p in professions.PROFESSIONS.values():
        assert 1 <= p.value_tier <= 5
        assert isinstance(p.family, Family)
        if p.engine_trade is not None:
            assert p.engine_trade in config.TRADE_CATEGORIES, p.key
