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


class SoarListingRecord(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    metadata: NormalizedListingMetadata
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
