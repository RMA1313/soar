from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict
from html.parser import HTMLParser
from typing import Any

from soar_harvester.inspect_models import FieldValue, ListingObservation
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


def _epoch_to_iso(value: Any) -> str | None:
    if isinstance(value, (int, float)):
        from datetime import UTC, datetime

        return datetime.fromtimestamp(value, tz=UTC).isoformat().replace("+00:00", "Z")
    if isinstance(value, str) and value:
        return value
    return None


def parse_listing_observation(
    *,
    listing_id: str,
    responses: list[dict[str, Any]],
    dom_html: str,
    runtime: dict[str, Any] | None = None,
) -> ListingObservation:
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
            payloads.append({"original_image_url": url})

    fields: dict[str, FieldValue | None] = {
        "uploader": None,
        "tags": None,
        "available_dates": None,
        "original_image_url": None,
        "geographic_data": None,
    }
    fallback_original_image_url: str | None = None
    for payload in payloads:
        metadata = _load_json_text(payload.get("metadata"))
        if metadata is not None:
            payload = {**payload, **metadata}
        if fields["uploader"] is None:
            uploader = (
                payload.get("uploader")
                or payload.get("username")
                or payload.get("userName")
            )
            if isinstance(uploader, str) and uploader:
                fields["uploader"] = FieldValue(uploader, "api/network")
        if fields["tags"] is None:
            tags = payload.get("tags")
            if isinstance(tags, list):
                fields["tags"] = FieldValue(tags, "api/network")
        if fields["available_dates"] is None:
            dates = payload.get("available_dates") or payload.get("dates")
            if isinstance(dates, list):
                fields["available_dates"] = FieldValue(dates, "api/network")
            else:
                created = _epoch_to_iso(payload.get("created")) or _epoch_to_iso(
                    payload.get("createdAt")
                )
                updated = _epoch_to_iso(payload.get("updatedAt"))
                if created is not None or updated is not None:
                    fields["available_dates"] = FieldValue(
                        [value for value in (created, updated) if value is not None],
                        "api/network",
                    )
        if fields["original_image_url"] is None:
            image_url = (
                payload.get("original_image_url")
                or payload.get("image_url")
            )
            if isinstance(image_url, str) and image_url:
                fields["original_image_url"] = FieldValue(
                    redact_url(image_url),
                    "api/network",
                    "redacted",
                )
            elif fallback_original_image_url is None:
                preview_url = payload.get("previewUrl")
                if isinstance(preview_url, str) and preview_url:
                    fallback_original_image_url = preview_url
        if fields["original_image_url"] is None:
            listing_url = payload.get("url")
            if isinstance(listing_url, str) and "listing-original/" in listing_url:
                fields["original_image_url"] = FieldValue(
                    redact_url(listing_url),
                    "api/network",
                    "redacted",
                )
        if fields["geographic_data"] is None:
            geo = payload.get("geometry") or payload.get("geojson") or payload.get(
                "location"
            )
            if geo is None:
                geo = payload.get("geometryGeoJson") or payload.get("geometryWKT")
            if geo is not None:
                if isinstance(geo, str):
                    parsed_geo = _load_json_text(geo)
                    if parsed_geo is not None:
                        geo = parsed_geo
                fields["geographic_data"] = FieldValue(geo, "api/network")

    if fields["geographic_data"] is None:
        leaflet_state = runtime.get("leaflet")
        if leaflet_state is not None:
            fields["geographic_data"] = FieldValue(leaflet_state, "leaflet/runtime")

    for response in responses:
        url = response.get("url")
        if isinstance(url, str) and "listing-original/" in url:
            fields["original_image_url"] = FieldValue(
                redact_url(url),
                "api/network",
                "redacted",
            )
            break

    if fields["original_image_url"] is None and fallback_original_image_url is not None:
        fields["original_image_url"] = FieldValue(
            redact_url(fallback_original_image_url),
            "api/network",
            "redacted",
        )

    return ListingObservation(
        listing_id=listing_id,
        canonical_url=FieldValue(canonical_url, "dom") if canonical_url else None,
        title=FieldValue(title, "dom") if title else None,
        description=FieldValue(description, "dom") if description else None,
        uploader=fields["uploader"],
        tags=fields["tags"],
        available_dates=fields["available_dates"],
        original_image_url=fields["original_image_url"],
        geographic_data=fields["geographic_data"],
        raw_sources=responses,
    )


def observation_to_json(observation: ListingObservation) -> dict[str, Any]:
    return asdict(observation)
