from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _to_utc_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return (
            value.astimezone(UTC)
            if value.tzinfo is not None
            else value.replace(tzinfo=UTC)
        )
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=UTC)
    if isinstance(value, str) and value:
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return (
            parsed.astimezone(UTC)
            if parsed.tzinfo is not None
            else parsed.replace(tzinfo=UTC)
        )
    return None


def _normalize_tags(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    tags: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        tag = item.strip()
        if not tag or tag in seen:
            continue
        seen.add(tag)
        tags.append(tag)
    return tags


def _position(value: Any) -> dict[str, float] | None:
    if not isinstance(value, dict):
        return None
    lat = value.get("lat", value.get("latitude"))
    lon = value.get("lon", value.get("longitude"))
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
        return None
    lat_f = float(lat)
    lon_f = float(lon)
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
        return None
    return {"lat": lat_f, "lon": lon_f}


def _ring(value: Any) -> list[list[float]] | None:
    if not isinstance(value, list) or len(value) < 4:
        return None
    normalized: list[list[float]] = []
    for point in value:
        if (
            not isinstance(point, list)
            or len(point) < 2
            or not isinstance(point[0], (int, float))
            or not isinstance(point[1], (int, float))
        ):
            return None
        lon = float(point[0])
        lat = float(point[1])
        if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
            return None
        normalized.append([lon, lat])
    if normalized[0] != normalized[-1]:
        return None
    return normalized


def _geometry(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    geom_type = value.get("type")
    if geom_type == "Point":
        coordinates = value.get("coordinates")
        if (
            not isinstance(coordinates, list)
            or len(coordinates) != 2
            or not isinstance(coordinates[0], (int, float))
            or not isinstance(coordinates[1], (int, float))
        ):
            return None
        lon = float(coordinates[0])
        lat = float(coordinates[1])
        if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
            return None
        return {"type": "Point", "coordinates": [lon, lat]}
    if geom_type == "Polygon":
        coordinates = value.get("coordinates")
        if not isinstance(coordinates, list):
            return None
        rings = []
        for ring in coordinates:
            normalized = _ring(ring)
            if normalized is None:
                return None
            rings.append(normalized)
        return {"type": "Polygon", "coordinates": rings}
    if geom_type == "MultiPolygon":
        coordinates = value.get("coordinates")
        if not isinstance(coordinates, list):
            return None
        polygons = []
        for polygon in coordinates:
            if not isinstance(polygon, list):
                return None
            rings = []
            for ring in polygon:
                normalized = _ring(ring)
                if normalized is None:
                    return None
                rings.append(normalized)
            polygons.append(rings)
        return {"type": "MultiPolygon", "coordinates": polygons}
    return None


class NormalizedListingMetadata(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    listing_id: str
    canonical_url: str | None = None
    title: str | None = None
    description: str | None = None
    uploader_name: str | None = None
    uploader_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    imagery_date: datetime | None = None
    published_at: datetime | None = None
    uploaded_at: datetime | None = None
    source_dates: dict[str, datetime] = Field(default_factory=dict)

    @field_validator(
        "canonical_url",
        "title",
        "description",
        "uploader_name",
        "uploader_id",
        mode="before",
    )
    @classmethod
    def _clean_optional_text(cls, value: Any) -> str | None:
        if isinstance(value, str):
            text = value.strip()
            return text or None
        return None

    @field_validator("tags", mode="before")
    @classmethod
    def _clean_tags(cls, value: Any) -> list[str]:
        return _normalize_tags(value) or []

    @field_validator("imagery_date", "published_at", "uploaded_at", mode="before")
    @classmethod
    def _clean_dates(cls, value: Any) -> datetime | None:
        return _to_utc_datetime(value)

    @field_validator("source_dates", mode="before")
    @classmethod
    def _clean_source_dates(cls, value: Any) -> dict[str, datetime]:
        if not isinstance(value, dict):
            return {}
        cleaned: dict[str, datetime] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                continue
            dt = _to_utc_datetime(item)
            if dt is not None:
                cleaned[key] = dt
        return cleaned


class NormalizedGeoModel(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    center: dict[str, float] | None = None
    bounds: dict[str, dict[str, float]] | None = None
    footprint: dict[str, Any] | None = None
    geo_source: Literal[
        "api",
        "leaflet",
        "page_state",
        "viewport",
        "derived",
        "unknown",
    ] = "unknown"
    geo_confidence: Literal["exact", "derived", "approximate"] = "exact"

    @field_validator("center", mode="before")
    @classmethod
    def _clean_center(cls, value: Any) -> dict[str, float] | None:
        return _position(value)

    @field_validator("bounds", mode="before")
    @classmethod
    def _clean_bounds(cls, value: Any) -> dict[str, dict[str, float]] | None:
        if not isinstance(value, dict):
            return None
        ne = _position(value.get("ne"))
        sw = _position(value.get("sw"))
        if ne is None or sw is None:
            return None
        return {"ne": ne, "sw": sw}

    @field_validator("footprint", mode="before")
    @classmethod
    def _clean_footprint(cls, value: Any) -> dict[str, Any] | None:
        return _geometry(value)


class SoarListingRecord(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    metadata: NormalizedListingMetadata
    geo: NormalizedGeoModel | None = None
    raw_payload: dict[str, Any]
    source: Literal[
        "api",
        "browser",
        "raw-snapshot",
        "api/network",
        "dom",
        "leaflet/runtime",
    ]


@dataclass(slots=True)
class SoarListingResult:
    observation: SoarListingRecord
    raw_payload: dict[str, Any]
    source: Literal["api", "browser"]
