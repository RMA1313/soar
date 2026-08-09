"""add listing lifecycle fields

Revision ID: 0003_lifecycle_fields
Revises: 0002_create_listings
Create Date: 2026-08-09 00:00:01
"""

from __future__ import annotations

from alembic import op

revision = "0003_lifecycle_fields"
down_revision = "0002_create_listings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS metadata_fetched_at "
        "TIMESTAMP WITH TIME ZONE"
    )
    op.execute(
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS image_downloaded_at "
        "TIMESTAMP WITH TIME ZONE"
    )
    op.execute(
        "ALTER TABLE listings ADD COLUMN IF NOT EXISTS last_checked_at "
        "TIMESTAMP WITH TIME ZONE"
    )
    op.execute(
        "UPDATE listings SET last_checked_at = NOW() "
        "WHERE last_checked_at IS NULL"
    )
    op.alter_column("listings", "last_checked_at", nullable=False)


def downgrade() -> None:
    op.drop_column("listings", "last_checked_at")
    op.drop_column("listings", "image_downloaded_at")
    op.drop_column("listings", "metadata_fetched_at")
