"""Synthetic model builders: fictional businesses, 555-01xx numbers, .invalid/.test domains."""
from __future__ import annotations

from typing import Any

from wse.app.models import BusinessLead, Campaign, new_id


def make_campaign(**over: Any) -> Campaign:
    values: dict[str, Any] = {
        "id": new_id(), "name": "Fixture campaign", "region_query": "Exampleville, OH",
        "region_label": "Exampleville, Ohio (fixture)", "min_lon": -83.10, "min_lat": 39.90, "max_lon": -82.90,
        "max_lat": 40.10, "profession": "plumbing", "dry_run": True, "limits": {"max_leads": 50},
    }
    values.update(over)
    return Campaign(**values)


def make_lead(campaign: Campaign, i: int = 1, **over: Any) -> BusinessLead:
    values: dict[str, Any] = {
        "id": new_id(), "campaign_id": campaign.id, "source": "fixture", "source_id": f"fx-{i}",
        "dedupe_key": f"fixture:{i}", "name": f"Example Plumbing {i}",
        "slug": f"example-plumbing-{i}-{campaign.id[:8]}",
        "category": "plumbing", "profession": "plumbing", "street": "100 Example St", "city": "Exampleville",
        "region": "OH", "postcode": "43215", "country": "US", "lat": 39.96, "lon": -82.99,
        "phone": f"(614) 555-01{i % 100:02d}", "email": f"owner{i}@example-plumbing.invalid",
        "socials": [], "provenance": {"source": "fixture"},
    }
    values.update(over)
    return BusinessLead(**values)
