"""create listings

Revision ID: 0002_create_listings
Revises: 0001_enable_postgis
Create Date: 2026-08-09 00:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0002_create_listings"
down_revision = "0001_enable_postgis"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "listings",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("source_id", sa.Text(), nullable=False),
        sa.Column("canonical_url", sa.Text()),
        sa.Column("title", sa.Text()),
        sa.Column("description", sa.Text()),
        sa.Column("uploader_name", sa.Text()),
        sa.Column("uploader_id", sa.Text()),
        sa.Column("tags", postgresql.ARRAY(sa.Text())),
        sa.Column("imagery_date", sa.DateTime(timezone=True)),
        sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("uploaded_at", sa.DateTime(timezone=True)),
        sa.Column("source_dates", postgresql.JSONB()),
        sa.Column("north", sa.Float()),
        sa.Column("south", sa.Float()),
        sa.Column("east", sa.Float()),
        sa.Column("west", sa.Float()),
        sa.Column("geo_source", sa.Text()),
        sa.Column("geo_confidence", sa.Text()),
        sa.Column("image_path", sa.Text()),
        sa.Column("image_mime", sa.Text()),
        sa.Column("image_width", sa.Integer()),
        sa.Column("image_height", sa.Integer()),
        sa.Column("image_size_bytes", sa.BigInteger()),
        sa.Column("image_sha256", sa.Text()),
        sa.Column("raw_snapshot_path", sa.Text()),
        sa.Column("discovered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True)),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("last_error", sa.Text()),
        sa.UniqueConstraint(
            "source", "source_id", name="uq_listings_source_source_id"
        ),
    )
    op.execute("ALTER TABLE listings ADD COLUMN center geometry(Point, 4326)")
    op.execute("ALTER TABLE listings ADD COLUMN footprint geometry(Geometry, 4326)")
    op.create_index(
        "ix_listings_center", "listings", ["center"], postgresql_using="gist"
    )
    op.create_index(
        "ix_listings_footprint", "listings", ["footprint"], postgresql_using="gist"
    )
    op.create_index("ix_listings_imagery_date", "listings", ["imagery_date"])
    op.create_index("ix_listings_status", "listings", ["status"])


def downgrade() -> None:
    op.drop_table("listings")
