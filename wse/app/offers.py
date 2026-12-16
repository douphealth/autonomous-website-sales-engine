"""The offers the engine sells (``wse.config`` ``pricing.offers``), in words.

One offer is sold at a time (``Settings.offer``, OFFER); its price and what it includes are stated in the pitch email,
on the preview's claim bar and on the claim page, so a business never meets the price for the first time at checkout.
"""

from __future__ import annotations

from typing import Any

from wse import config as engine_config


def spec(offer: str) -> tuple[dict[str, Any], str]:
    """The offer's settings and its currency. Raises ``KeyError`` for an unknown offer."""
    pricing = engine_config.settings()["pricing"]
    offers = pricing["offers"]
    if offer not in offers:
        raise KeyError(offer)
    return offers[offer], str(pricing["currency"]).lower()


def money(cents: int, currency: str) -> str:
    return f"${cents / 100:,.2f}" if currency == "usd" else f"{cents / 100:,.2f} {currency.upper()}"


def terms(offer: str) -> tuple[str, str]:
    """("Managed site, no setup fee", "$99.00 a month"), ("Launch site", "$499.00, paid once") ..."""
    data, currency = spec(offer)
    setup, monthly = int(data["setup_cents"]), int(data["monthly_cents"])
    if monthly and setup:
        price = f"{money(setup, currency)} to set up, then {money(monthly, currency)} a month"
    elif monthly:
        price = f"{money(monthly, currency)} a month"
    else:
        price = f"{money(setup, currency)}, paid once"
    return str(data["label"]), price


def includes(offer: str) -> str:
    """What the price covers, as one plain sentence fragment ("" when the offer names nothing)."""
    data, _ = spec(offer)
    return str(data.get("includes") or "").strip()


def summary(offer: str) -> str:
    """"Managed site, no setup fee: $99.00 a month" for the claim bar."""
    label, price = terms(offer)
    return f"{label}: {price}"


__all__ = ["includes", "money", "spec", "summary", "terms"]
