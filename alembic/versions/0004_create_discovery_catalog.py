"""create discovery catalog

Revision ID: 0004_create_discovery_catalog
Revises: 0003_lifecycle_fields
Create Date: 2026-08-09 00:10:00
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0004_create_discovery_catalog"
down_revision = "0003_lifecycle_fields"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "discovery_catalog",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("discovered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("discovery_source", sa.Text(), nullable=False),
        sa.Column("summary", sa.dialects.postgresql.JSONB()),
        sa.UniqueConstraint(
            "source", "source_id", name="uq_discovery_catalog_source_source_id"
        ),
    )
    op.create_index(
        "ix_discovery_catalog_discovery_source",
        "discovery_catalog",
        ["discovery_source"],
    )
    op.create_index(
        "ix_discovery_catalog_last_seen_at",
        "discovery_catalog",
        ["last_seen_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_discovery_catalog_last_seen_at", table_name="discovery_catalog")
    op.drop_index(
        "ix_discovery_catalog_discovery_source", table_name="discovery_catalog"
    )
    op.drop_table("discovery_catalog")
