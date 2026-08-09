from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any, Literal

from soar_harvester.inspect_models import (
    NormalizedListingMetadata,
    SoarListingRecord,
    _to_utc_datetime,
)
from soar_harvester.inspect_redact import redact_url


class _MetaParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta":
            return
        attrs_dict = {k: v for k, v in attrs if v is not None}
        key = attrs_dict.get("property") or attrs_dict.get("name")
        if key and "content" in attrs_dict:
            self.meta[key] = attrs_dict["content"] or ""


def _walk_json(value: Any) -> Iterable[Any]:
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _walk_json(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_json(item)


def _pick_text(values: Iterable[str]) -> str | None:
    for value in values:
        if value:
            return value
    return None


def _load_json_text(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _string(value: Any) -> str | None:
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None


def _number_to_utc(value: Any) -> datetime | None:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=UTC)
    return None


def _extract_uploader(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    uploader_name = _string(payload.get("uploader"))
    uploader_id = _string(payload.get("uploader_id"))
    if uploader_name is None:
        uploader_name = _string(payload.get("username")) or _string(
            payload.get("userName")
        )
    if uploader_id is None:
        uploader_id = _string(payload.get("user_id")) or _string(payload.get("userId"))
    return uploader_name, uploader_id


def _extract_tags(payload: dict[str, Any]) -> list[str] | None:
    tags = payload.get("tags")
    if not isinstance(tags, list):
        return None
    return [item for item in tags if isinstance(item, str)]


def _extract_dates(payload: dict[str, Any]) -> dict[str, Any]:
    source_dates: dict[str, Any] = {}
    for key in ("imagery_date", "published_at", "uploaded_at"):
        if key in payload:
            source_dates[key] = payload[key]
    for key in ("created", "createdAt"):
        if key in payload and "published_at" not in source_dates:
            source_dates["published_at"] = payload[key]
    for key in ("updatedAt", "uploadedAt"):
        if key in payload and "uploaded_at" not in source_dates:
            source_dates["uploaded_at"] = payload[key]
    if "dates" in payload and isinstance(payload["dates"], list) and payload["dates"]:
        source_dates.setdefault("imagery_date", payload["dates"][0])
    if "available_dates" in payload and isinstance(payload["available_dates"], list):
        source_dates["available_dates"] = (
            payload["available_dates"][0] if payload["available_dates"] else None
        )
    return source_dates


def _extract_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        return {**payload, **metadata}
    return payload


def normalize_listing_payload(
    *,
    listing_id: str,
    payload: dict[str, Any],
) -> NormalizedListingMetadata:
    payload = _extract_metadata(payload)

    uploader_name, uploader_id = _extract_uploader(payload)
    canonical_url = _string(payload.get("canonical_url")) or _string(payload.get("url"))
    title = _string(payload.get("title"))
    description = _string(payload.get("description"))
    tags = _extract_tags(payload)
    source_dates = _extract_dates(payload)

    imagery_date = _to_utc_datetime(source_dates.get("imagery_date"))
    published_at = _to_utc_datetime(source_dates.get("published_at"))
    uploaded_at = _to_utc_datetime(source_dates.get("uploaded_at"))
    cleaned_source_dates = {
        key: value
        for key, value in (
            ("imagery_date", imagery_date),
            ("published_at", published_at),
            ("uploaded_at", uploaded_at),
        )
        if value is not None
    }
    for key, value in source_dates.items():
        if key not in cleaned_source_dates:
            dt = _to_utc_datetime(value)
            if dt is not None:
                cleaned_source_dates[key] = dt

    if canonical_url is None:
        listing_url = _string(payload.get("image_url"))
        if listing_url and "listing-original/" in listing_url:
            canonical_url = redact_url(listing_url)

    return NormalizedListingMetadata(
        listing_id=listing_id,
        canonical_url=canonical_url,
        title=title,
        description=description,
        uploader_name=uploader_name,
        uploader_id=uploader_id,
        tags=tags or [],
        imagery_date=imagery_date,
        published_at=published_at,
        uploaded_at=uploaded_at,
        source_dates=cleaned_source_dates,
    )


def parse_listing_payload(
    *,
    listing_id: str,
    payload: dict[str, Any],
    source: Literal["api/network", "dom", "leaflet/runtime"],
) -> SoarListingRecord:
    metadata = normalize_listing_payload(listing_id=listing_id, payload=payload)
    return SoarListingRecord(metadata=metadata, raw_payload=payload, source=source)


def parse_listing_observation(
    *,
    listing_id: str,
    responses: list[dict[str, Any]],
    dom_html: str,
    runtime: dict[str, Any] | None = None,
) -> SoarListingRecord:
    meta = _MetaParser()
    meta.feed(dom_html)
    runtime = runtime or {}

    canonical_url = _pick_text(
        str(candidate)
        for candidate in (
            runtime.get("canonical_url"),
            meta.meta.get("og:url"),
            meta.meta.get("canonical"),
        )
        if candidate
    )
    title = _pick_text(
        str(candidate)
        for candidate in (
            runtime.get("title"),
            meta.meta.get("og:title"),
            meta.meta.get("title"),
        )
        if candidate
    )
    description = _pick_text(
        str(candidate)
        for candidate in (
            runtime.get("description"),
            meta.meta.get("og:description"),
            meta.meta.get("description"),
        )
        if candidate
    )

    payloads: list[dict[str, Any]] = []
    for response in responses:
        body = response.get("json")
        if isinstance(body, dict):
            payloads.extend(item for item in _walk_json(body) if isinstance(item, dict))
        url = response.get("url")
        if isinstance(url, str) and "listing-original/" in url:
            payloads.append({"image_url": url})

    merged: dict[str, Any] = {}
    for payload in payloads:
        merged.update(payload)
    if runtime.get("leaflet") is not None:
        merged["leaflet"] = runtime["leaflet"]
    if canonical_url is not None:
        merged.setdefault("canonical_url", canonical_url)
    if title is not None:
        merged.setdefault("title", title)
    if description is not None:
        merged.setdefault("description", description)

    normalized = normalize_listing_payload(listing_id=listing_id, payload=merged)
    return SoarListingRecord(
        metadata=normalized,
        raw_payload=merged,
        source="browser",
    )


def observation_to_json(observation: SoarListingRecord) -> dict[str, Any]:
    return observation.model_dump(mode="json")
