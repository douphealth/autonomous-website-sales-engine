"""Cross-campaign identity aliases and indexes; preserve all lead and customer history.

Revision ID: 0005
Revises: 0004
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index("ix_business_leads_source_identity", "business_leads", ["source", "source_id"])
    op.create_index("ix_business_leads_dedupe_key", "business_leads", ["dedupe_key"])
    op.create_table(
        "business_identity_aliases",
        sa.Column("key", sa.String(300), nullable=False),
        sa.Column("lead_id", sa.String(32), nullable=False),
        sa.ForeignKeyConstraint(["lead_id"], ["business_leads.id"], ondelete="CASCADE",
                                name=op.f("fk_business_identity_aliases_lead_id_business_leads")),
        sa.PrimaryKeyConstraint("key", "lead_id", name=op.f("pk_business_identity_aliases")),
    )
    op.create_index(op.f("ix_business_identity_aliases_lead_id"), "business_identity_aliases", ["lead_id"])
    # Backfill primary provider identifiers and strong existing name/phone keys; no business rows are merged.
    # Both SQLite and PostgreSQL use || for string concatenation.
    op.execute("INSERT INTO business_identity_aliases (key, lead_id) "
               "SELECT 'src:' || source || ':' || source_id, id FROM business_leads "
               "WHERE source IN ('osm', 'overture', 'google') AND source_id <> ''")
    op.execute("INSERT INTO business_identity_aliases (key, lead_id) SELECT dedupe_key, id FROM business_leads "
               "WHERE source IN ('osm', 'overture', 'google') AND dedupe_key LIKE 'np:%'")
    # JSON arrays are dialect-specific; both variants also render in offline migration mode.
    dialect = op.get_context().dialect.name
    if dialect == "postgresql":
        op.execute("INSERT INTO business_identity_aliases (key, lead_id) "
                   "SELECT DISTINCT k.value, l.id FROM business_leads l CROSS JOIN LATERAL "
                   "json_array_elements_text(CASE WHEN json_typeof(l.provenance->'keys')='array' "
                   "THEN l.provenance->'keys' ELSE '[]'::json END) AS k(value) "
                   "WHERE l.source IN ('osm','overture','google') AND length(k.value) <= 300 "
                   "AND (k.value LIKE 'src:osm:%' OR k.value LIKE 'src:overture:%' OR k.value LIKE 'src:google:%') "
                   "ON CONFLICT DO NOTHING")
    elif dialect == "sqlite":
        op.execute("INSERT OR IGNORE INTO business_identity_aliases (key, lead_id) "
                   "SELECT j.value, l.id FROM business_leads l, json_each(l.provenance, '$.keys') j "
                   "WHERE l.source IN ('osm','overture','google') AND j.type='text' AND length(j.value) <= 300 "
                   "AND (j.value LIKE 'src:osm:%' OR j.value LIKE 'src:overture:%' OR j.value LIKE 'src:google:%')")


def downgrade() -> None:
    op.drop_index(op.f("ix_business_identity_aliases_lead_id"), table_name="business_identity_aliases")
    op.drop_table("business_identity_aliases")
    op.drop_index("ix_business_leads_dedupe_key", table_name="business_leads")
    op.drop_index("ix_business_leads_source_identity", table_name="business_leads")
