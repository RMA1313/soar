from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

SourceKind = Literal["api/network", "dom", "leaflet/runtime"]


@dataclass(slots=True)
class FieldValue:
    value: Any
    source: SourceKind
    source_detail: str | None = None


@dataclass(slots=True)
class ListingObservation:
    listing_id: str | None = None
    canonical_url: FieldValue | None = None
    title: FieldValue | None = None
    description: FieldValue | None = None
    uploader: FieldValue | None = None
    tags: FieldValue | None = None
    available_dates: FieldValue | None = None
    original_image_url: FieldValue | None = None
    geographic_data: FieldValue | None = None
    raw_sources: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class SoarListingResult:
    observation: ListingObservation
    raw_payload: dict[str, Any]
    source: Literal["api", "browser"]
