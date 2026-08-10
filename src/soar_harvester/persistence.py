from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from soar_harvester.db_models import (
    DiscoveryCatalog,
    DiscoveryEnumerationCheckpoint,
    Listing,
)
from soar_harvester.image_downloader import DownloadedImageAsset
from soar_harvester.inspect_models import NormalizedGeoModel, NormalizedListingMetadata
from soar_harvester.inspect_redact import redact_url


@dataclass(slots=True, frozen=True)
class ListingWrite:
    metadata: NormalizedListingMetadata
    geo: NormalizedGeoModel | None = None
    image: DownloadedImageAsset | None = None
    raw_snapshot_path: Path | None = None
    fetched_at: datetime | None = None
    checked_at: datetime | None = None
    metadata_fetched_at: datetime | None = None
    image_downloaded_at: datetime | None = None
    status: str = "complete"
    last_error: str | None = None


@dataclass(slots=True, frozen=True)
class DiscoveryCatalogWrite:
    source_id: str
    discovered_at: datetime
    last_seen_at: datetime
    discovery_source: str
    summary: dict[str, Any] | None = None


@dataclass(slots=True, frozen=True)
class DiscoveryEnumerationCheckpointWrite:
    source: str
    current_offset: int
    page_size: int
    started_at: datetime
    last_progress_at: datetime
    completion_state: str


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _utc_iso(value: datetime) -> str:
    normalized = _utc(value)
    assert normalized is not None
    return normalized.isoformat()


def _safe_url(value: str) -> str:
    split = urlsplit(redact_url(value))
    safe_query = urlencode(
        [
            (key, item)
            for key, item in parse_qsl(split.query, keep_blank_values=True)
            if item != "<redacted>"
        ]
    )
    return urlunsplit(
        (split.scheme, split.netloc, split.path, safe_query, split.fragment)
    )


def listing_values(item: ListingWrite) -> dict[str, Any]:
    now = _utc(item.checked_at) or datetime.now(UTC)
    metadata = item.metadata
    geo = item.geo
    bounds = geo.bounds if geo else None
    center = geo.center if geo else None
    image = item.image
    if image is not None and str(image.path).endswith(".part"):
        raise ValueError("image_path must not end with .part")
    return {
        "source": "soar",
        "source_id": metadata.listing_id,
        "canonical_url": (
            _safe_url(metadata.canonical_url) if metadata.canonical_url else None
        ),
        "title": metadata.title,
        "description": metadata.description,
        "uploader_name": metadata.uploader_name,
        "uploader_id": metadata.uploader_id,
        "tags": metadata.tags or None,
        "imagery_date": _utc(metadata.imagery_date),
        "published_at": _utc(metadata.published_at),
        "uploaded_at": _utc(metadata.uploaded_at),
        "source_dates": {
            key: _utc_iso(value) for key, value in metadata.source_dates.items()
        }
        or None,
        "center": (
            None if center is None else f"POINT({center['lon']} {center['lat']})"
        ),
        "footprint": None
        if geo is None or geo.footprint is None
        else json.dumps(geo.footprint),
        "north": None if bounds is None else bounds["ne"]["lat"],
        "south": None if bounds is None else bounds["sw"]["lat"],
        "east": None if bounds is None else bounds["ne"]["lon"],
        "west": None if bounds is None else bounds["sw"]["lon"],
        "geo_source": None if geo is None else geo.geo_source,
        "geo_confidence": None if geo is None else geo.geo_confidence,
        "image_path": None if image is None else str(image.path),
        "image_mime": None if image is None else image.mime_type,
        "image_width": None if image is None else image.width,
        "image_height": None if image is None else image.height,
        "image_size_bytes": None if image is None else image.bytes_written,
        "image_sha256": None if image is None else image.sha256 or None,
        "raw_snapshot_path": (
            None if item.raw_snapshot_path is None else str(item.raw_snapshot_path)
        ),
        "discovered_at": now,
        "fetched_at": _utc(item.fetched_at),
        "metadata_fetched_at": _utc(item.metadata_fetched_at),
        "image_downloaded_at": _utc(item.image_downloaded_at),
        "last_checked_at": now,
        "status": item.status,
        "last_error": item.last_error,
    }


def upsert_listing(session: Session, item: ListingWrite) -> Listing:
    values = listing_values(item)
    center_wkt = values.pop("center")
    footprint_json = values.pop("footprint")
    statement = insert(Listing).values(
        **values,
        center=(
            None
            if center_wkt is None
            else func.ST_GeomFromText(center_wkt, 4326)
        ),
        footprint=(
            None
            if footprint_json is None
            else func.ST_SetSRID(func.ST_GeomFromGeoJSON(footprint_json), 4326)
        ),
    )
    excluded = statement.excluded
    preserve_when_missing = {
        column.name: func.coalesce(getattr(excluded, column.name), column)
        for column in Listing.__table__.columns
        if column.name
        not in {
            "id",
            "source",
            "source_id",
            "discovered_at",
            "last_checked_at",
            "status",
            "last_error",
            "metadata_fetched_at",
            "image_downloaded_at",
        }
    }
    upsert_statement = statement.on_conflict_do_update(
        constraint="uq_listings_source_source_id",
        set_={
            **preserve_when_missing,
            "last_checked_at": excluded.last_checked_at,
            "status": excluded.status,
            "last_error": excluded.last_error,
        },
    ).returning(Listing)
    return session.scalars(upsert_statement).one()


def get_listing(session: Session, source_id: str) -> dict[str, Any] | None:
    row = (
        session.execute(
            select(
                *[
                    column
                    for column in Listing.__table__.columns
                    if column.name not in {"center", "footprint"}
                ],
                func.ST_AsGeoJSON(Listing.center).label("center"),
                func.ST_AsGeoJSON(Listing.footprint).label("footprint"),
            ).where(
                Listing.source == "soar",
                Listing.source_id == source_id,
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    result = dict(row)
    for key in ("center", "footprint"):
        if result[key] is not None:
            result[key] = json.loads(result[key])
    return result


def discovery_catalog_values(item: DiscoveryCatalogWrite) -> dict[str, Any]:
    return {
        "source": "soar",
        "source_id": item.source_id,
        "discovered_at": _utc(item.discovered_at) or datetime.now(UTC),
        "last_seen_at": _utc(item.last_seen_at) or datetime.now(UTC),
        "discovery_source": item.discovery_source,
        "summary": item.summary,
    }


def upsert_discovery_catalog(
    session: Session, item: DiscoveryCatalogWrite
) -> DiscoveryCatalog:
    values = discovery_catalog_values(item)
    statement = insert(DiscoveryCatalog).values(**values)
    excluded = statement.excluded
    upsert_statement = statement.on_conflict_do_update(
        constraint="uq_discovery_catalog_source_source_id",
        set_={
            "last_seen_at": excluded.last_seen_at,
            "discovery_source": excluded.discovery_source,
            "summary": func.coalesce(excluded.summary, DiscoveryCatalog.summary),
        },
    ).returning(DiscoveryCatalog)
    return session.scalars(upsert_statement).one()


def discovery_enumeration_checkpoint_values(
    item: DiscoveryEnumerationCheckpointWrite,
) -> dict[str, Any]:
    return {
        "source": item.source,
        "current_offset": item.current_offset,
        "page_size": item.page_size,
        "started_at": _utc(item.started_at) or datetime.now(UTC),
        "last_progress_at": _utc(item.last_progress_at) or datetime.now(UTC),
        "completion_state": item.completion_state,
    }


def upsert_discovery_enumeration_checkpoint(
    session: Session, item: DiscoveryEnumerationCheckpointWrite
) -> DiscoveryEnumerationCheckpoint:
    values = discovery_enumeration_checkpoint_values(item)
    statement = insert(DiscoveryEnumerationCheckpoint).values(**values)
    excluded = statement.excluded
    upsert_statement = statement.on_conflict_do_update(
        constraint="uq_discovery_enumeration_checkpoint_source",
        set_={
            "current_offset": excluded.current_offset,
            "page_size": excluded.page_size,
            "started_at": excluded.started_at,
            "last_progress_at": excluded.last_progress_at,
            "completion_state": excluded.completion_state,
        },
    ).returning(DiscoveryEnumerationCheckpoint)
    return session.scalars(upsert_statement).one()
