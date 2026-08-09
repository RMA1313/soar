from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict
from html.parser import HTMLParser
from typing import Any, Literal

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


def _extract_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _coerce_raw_payload(payload: Any) -> dict[str, Any] | None:
    return payload if isinstance(payload, dict) else None


def parse_listing_payload(
    *,
    listing_id: str,
    payload: dict[str, Any],
    source: Literal["api/network", "dom", "leaflet/runtime"],
) -> ListingObservation:
    fields: dict[str, FieldValue | None] = {
        "uploader": None,
        "tags": None,
        "available_dates": None,
        "original_image_url": None,
        "geographic_data": None,
    }
    metadata = _coerce_raw_payload(payload.get("metadata"))
    if metadata is not None:
        payload = {**payload, **metadata}

    uploader = _extract_text(payload.get("uploader")) or _extract_text(
        payload.get("username")
    ) or _extract_text(payload.get("userName"))
    if uploader is not None:
        fields["uploader"] = FieldValue(uploader, source)

    tags = payload.get("tags")
    if isinstance(tags, list):
        fields["tags"] = FieldValue(tags, source)

    dates = payload.get("available_dates") or payload.get("dates")
    if isinstance(dates, list):
        fields["available_dates"] = FieldValue(dates, source)
    else:
        created = _epoch_to_iso(payload.get("created")) or _epoch_to_iso(
            payload.get("createdAt")
        )
        updated = _epoch_to_iso(payload.get("updatedAt"))
        if created is not None or updated is not None:
            fields["available_dates"] = FieldValue(
                [value for value in (created, updated) if value is not None],
                source,
            )

    image_url = _extract_text(payload.get("original_image_url")) or _extract_text(
        payload.get("image_url")
    )
    if image_url is not None:
        fields["original_image_url"] = FieldValue(
            redact_url(image_url),
            source,
            "redacted",
        )
    else:
        listing_url = _extract_text(payload.get("url"))
        if listing_url is not None and "listing-original/" in listing_url:
            fields["original_image_url"] = FieldValue(
                redact_url(listing_url),
                source,
                "redacted",
            )

    geo = payload.get("geometry") or payload.get("geojson") or payload.get("location")
    if geo is None:
        geo = payload.get("geometryGeoJson") or payload.get("geometryWKT")
    if isinstance(geo, str):
        parsed_geo = _load_json_text(geo)
        if parsed_geo is not None:
            geo = parsed_geo
    if geo is not None:
        fields["geographic_data"] = FieldValue(geo, source)

    return ListingObservation(
        listing_id=listing_id,
        uploader=fields["uploader"],
        tags=fields["tags"],
        available_dates=fields["available_dates"],
        original_image_url=fields["original_image_url"],
        geographic_data=fields["geographic_data"],
    )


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
        if fields["uploader"] is None:
            observation = parse_listing_payload(
                listing_id=listing_id, payload=payload, source="api/network"
            )
            fields["uploader"] = observation.uploader
            fields["tags"] = observation.tags
            fields["available_dates"] = observation.available_dates
            fields["original_image_url"] = observation.original_image_url
            fields["geographic_data"] = observation.geographic_data
            preview_url = payload.get("previewUrl")
            if isinstance(preview_url, str) and preview_url:
                fallback_original_image_url = preview_url
        else:
            observation = parse_listing_payload(
                listing_id=listing_id, payload=payload, source="api/network"
            )
            for name in fields:
                if fields[name] is None:
                    fields[name] = getattr(observation, name)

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
