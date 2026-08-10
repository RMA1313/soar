from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    Index,
    Integer,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import UserDefinedType

from soar_harvester.db import Base


class Geometry(UserDefinedType[Any]):
    cache_ok = True

    def __init__(self, geometry_type: str, srid: int = 4326) -> None:
        self.geometry_type = geometry_type
        self.srid = srid

    def get_col_spec(self, **kw: Any) -> str:
        return f"geometry({self.geometry_type}, {self.srid})"


class Listing(Base):
    __tablename__ = "listings"
    __table_args__ = (
        UniqueConstraint("source", "source_id", name="uq_listings_source_source_id"),
        CheckConstraint(
            "image_path IS NULL OR image_path NOT LIKE '%.part'",
            name="ck_listings_image_path_not_part",
        ),
        Index("ix_listings_center", "center", postgresql_using="gist"),
        Index("ix_listings_footprint", "footprint", postgresql_using="gist"),
        Index("ix_listings_imagery_date", "imagery_date"),
        Index("ix_listings_status", "status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[str] = mapped_column(Text, nullable=False)
    canonical_url: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    uploader_name: Mapped[str | None] = mapped_column(Text)
    uploader_id: Mapped[str | None] = mapped_column(Text)
    tags: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    imagery_date: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_dates: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    center: Mapped[Any | None] = mapped_column(Geometry("Point"))
    footprint: Mapped[Any | None] = mapped_column(Geometry("Geometry"))
    north: Mapped[float | None] = mapped_column(Float)
    south: Mapped[float | None] = mapped_column(Float)
    east: Mapped[float | None] = mapped_column(Float)
    west: Mapped[float | None] = mapped_column(Float)
    geo_source: Mapped[str | None] = mapped_column(Text)
    geo_confidence: Mapped[str | None] = mapped_column(Text)
    image_path: Mapped[str | None] = mapped_column(Text)
    image_mime: Mapped[str | None] = mapped_column(Text)
    image_width: Mapped[int | None] = mapped_column(Integer)
    image_height: Mapped[int | None] = mapped_column(Integer)
    image_size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    image_sha256: Mapped[str | None] = mapped_column(Text)
    raw_snapshot_path: Mapped[str | None] = mapped_column(Text)
    metadata_fetched_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    image_downloaded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text)


class DiscoveryCatalog(Base):
    __tablename__ = "discovery_catalog"
    __table_args__ = (
        UniqueConstraint(
            "source", "source_id", name="uq_discovery_catalog_source_source_id"
        ),
        Index("ix_discovery_catalog_discovery_source", "discovery_source"),
        Index("ix_discovery_catalog_last_seen_at", "last_seen_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    source_id: Mapped[str] = mapped_column(Text, nullable=False)
    discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    discovery_source: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class DiscoveryEnumerationCheckpoint(Base):
    __tablename__ = "discovery_enumeration_checkpoint"
    __table_args__ = (
        UniqueConstraint(
            "source", name="uq_discovery_enumeration_checkpoint_source"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    current_offset: Mapped[int] = mapped_column(Integer, nullable=False)
    page_size: Mapped[int] = mapped_column(Integer, nullable=False)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_progress_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    completion_state: Mapped[str] = mapped_column(Text, nullable=False)
