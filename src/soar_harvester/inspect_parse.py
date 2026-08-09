from __future__ import annotations

import json
from collections.abc import Iterable
from html.parser import HTMLParser
from typing import Any, Literal

from soar_harvester.inspect_models import (
    NormalizedGeoModel,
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
            if not isinstance(ring, list) or len(ring) < 4:
                return None
            normalized_ring = []
            for point in ring:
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
                normalized_ring.append([lon, lat])
            if normalized_ring[0] != normalized_ring[-1]:
                return None
            rings.append(normalized_ring)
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
                if not isinstance(ring, list) or len(ring) < 4:
                    return None
                normalized_ring = []
                for point in ring:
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
                    normalized_ring.append([lon, lat])
                if normalized_ring[0] != normalized_ring[-1]:
                    return None
                rings.append(normalized_ring)
            polygons.append(rings)
        return {"type": "MultiPolygon", "coordinates": polygons}
    return None


def _bounds_from_points(points: list[list[float]]) -> dict[str, dict[str, float]]:
    lons = [point[0] for point in points]
    lats = [point[1] for point in points]
    return {
        "ne": {"lat": max(lats), "lon": max(lons)},
        "sw": {"lat": min(lats), "lon": min(lons)},
    }


def _center_from_bounds(bounds: dict[str, dict[str, float]]) -> dict[str, float] | None:
    ne = bounds.get("ne")
    sw = bounds.get("sw")
    if not ne or not sw:
        return None
    return {
        "lat": (ne["lat"] + sw["lat"]) / 2.0,
        "lon": (ne["lon"] + sw["lon"]) / 2.0,
    }


def _rectangle_from_bounds(bounds: dict[str, dict[str, float]]) -> dict[str, Any]:
    ne = bounds["ne"]
    sw = bounds["sw"]
    return {
        "type": "Polygon",
        "coordinates": [[
            [sw["lon"], sw["lat"]],
            [ne["lon"], sw["lat"]],
            [ne["lon"], ne["lat"]],
            [sw["lon"], ne["lat"]],
            [sw["lon"], sw["lat"]],
        ]],
    }


def _extract_geometry_candidate(payload: dict[str, Any]) -> dict[str, Any] | None:
    geometry_geojson = payload.get("geometryGeoJson")
    if isinstance(geometry_geojson, str):
        try:
            parsed = json.loads(geometry_geojson)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            normalized = _geometry(parsed)
            if normalized is not None:
                return normalized
    for key in ("geometry", "geo", "footprint"):
        if key in payload and isinstance(payload[key], dict):
            return payload[key]
    return None


def _extract_bounds_candidate(payload: dict[str, Any]) -> dict[str, Any] | None:
    bbox_wkt = payload.get("bboxWKT")
    if isinstance(bbox_wkt, str):
        normalized = _bounds_from_wkt(bbox_wkt)
        if normalized is not None:
            return normalized
    for key in ("bounds", "bbox", "bounding_box"):
        if key in payload and isinstance(payload[key], dict):
            return payload[key]
    return None


def _geometry_from_wkt(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    upper = text.upper()
    if upper.startswith("POLYGON((") and text.endswith("))"):
        inner = text[text.find("((") + 2 : -2]
        ring = []
        for chunk in inner.split(","):
            parts = chunk.strip().split()
            if len(parts) < 2:
                return None
            try:
                lon = float(parts[0])
                lat = float(parts[1])
            except ValueError:
                return None
            if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
                return None
            ring.append([lon, lat])
        if len(ring) < 4 or ring[0] != ring[-1]:
            return None
        return {"type": "Polygon", "coordinates": [ring]}
    if upper.startswith("MULTIPOLYGON(((") and text.endswith(")))"):
        return None
    return None


def _bounds_from_wkt(value: Any) -> dict[str, dict[str, float]] | None:
    geometry = _geometry_from_wkt(value)
    if geometry is None or geometry.get("type") != "Polygon":
        return None
    ring = geometry["coordinates"][0]
    return _bounds_from_points(ring)


def _extract_center_candidate(payload: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("center", "centroid", "location"):
        candidate = payload.get(key)
        if isinstance(candidate, dict):
            return candidate
    return None


def _extract_geo_from_payload(
    payload: dict[str, Any],
    *,
    source: Literal["api", "leaflet", "page_state", "viewport", "derived", "unknown"],
    allow_viewport: bool,
) -> NormalizedGeoModel | None:
    geometry = _extract_geometry_candidate(payload)
    if geometry is not None:
        center_value = None
        if geometry.get("type") == "Point":
            coordinates = geometry.get("coordinates")
            if isinstance(coordinates, list) and len(coordinates) == 2:
                center_value = {"lon": coordinates[0], "lat": coordinates[1]}
        bounds_value = _extract_bounds_candidate(payload)
        if center_value is None and bounds_value is not None:
            center_value = _center_from_bounds(bounds_value)
        if center_value is None and geometry.get("type") == "Polygon":
            coordinates = geometry.get("coordinates")
            if isinstance(coordinates, list) and coordinates:
                ring = coordinates[0]
                if isinstance(ring, list):
                    center_value = _center_from_bounds(_bounds_from_points(ring))
        geo = NormalizedGeoModel(
            center=center_value,
            bounds=bounds_value,
            footprint=geometry,
            geo_source=source,
            geo_confidence="exact",
        )
        if geo.footprint is not None:
            return geo
    bounds_value = _extract_bounds_candidate(payload)
    if bounds_value is not None:
        geo = NormalizedGeoModel(
            center=_center_from_bounds(bounds_value),
            bounds=bounds_value,
            footprint=_rectangle_from_bounds(bounds_value),
            geo_source="derived",
            geo_confidence="derived",
        )
        if geo.bounds is not None:
            return geo
    center_value = _extract_center_candidate(payload)
    if center_value is not None:
        geo = NormalizedGeoModel(
            center=center_value,
            geo_source=source,
            geo_confidence=(
                "approximate"
                if source == "viewport" and allow_viewport
                else "exact"
            ),
        )
        if geo.center is not None and (source != "viewport" or allow_viewport):
            return geo
    if allow_viewport and source == "viewport":
        viewport = payload.get("viewport")
        if isinstance(viewport, dict):
            center = viewport.get("center")
            if isinstance(center, dict):
                geo = NormalizedGeoModel(
                    center=center,
                    geo_source="viewport",
                    geo_confidence="approximate",
                )
                if geo.center is not None:
                    return geo
    return None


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


def normalize_listing_geo(
    *,
    payload: dict[str, Any],
) -> NormalizedGeoModel | None:
    payload = _extract_metadata(payload)
    geo = _extract_geo_from_payload(payload, source="api", allow_viewport=False)
    if geo is not None:
        return geo
    return None


def _page_state_geo_source(runtime: dict[str, Any]) -> Literal["leaflet", "page_state"]:
    return "leaflet" if runtime.get("leaflet") is not None else "page_state"


def parse_listing_payload(
    *,
    listing_id: str,
    payload: dict[str, Any],
    source: Literal["api/network", "dom", "leaflet/runtime"],
) -> SoarListingRecord:
    metadata = normalize_listing_payload(listing_id=listing_id, payload=payload)
    geo = None
    if source == "api/network":
        geo = normalize_listing_geo(payload=payload)
    elif source == "leaflet/runtime":
        geo = _extract_geo_from_payload(
            payload,
            source="leaflet",
            allow_viewport=False,
        )
    elif source == "dom":
        geo = _extract_geo_from_payload(
            payload,
            source="page_state",
            allow_viewport=True,
        )
    return SoarListingRecord(
        metadata=metadata,
        geo=geo,
        raw_payload=payload,
        source=source,
    )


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
    if runtime.get("page_state") is not None:
        merged["page_state"] = runtime["page_state"]
    if runtime.get("viewport") is not None:
        merged["viewport"] = runtime["viewport"]
    if canonical_url is not None:
        merged.setdefault("canonical_url", canonical_url)
    if title is not None:
        merged.setdefault("title", title)
    if description is not None:
        merged.setdefault("description", description)

    normalized = normalize_listing_payload(listing_id=listing_id, payload=merged)
    geo = None
    page_state = runtime.get("page_state")
    leaflet = runtime.get("leaflet")
    if isinstance(leaflet, dict):
        geo = _extract_geo_from_payload(leaflet, source="leaflet", allow_viewport=False)
    if geo is None and isinstance(page_state, dict):
        geo = _extract_geo_from_payload(
            page_state,
            source="page_state",
            allow_viewport=False,
        )
    if geo is None:
        geo = _extract_geo_from_payload(merged, source="api", allow_viewport=False)
    if geo is None and isinstance(runtime.get("viewport"), dict):
        viewport = runtime["viewport"]
        center = viewport.get("center")
        if isinstance(center, dict):
            geo = NormalizedGeoModel(
                center=center,
                geo_source="viewport",
                geo_confidence="approximate",
            )
    return SoarListingRecord(
        metadata=normalized,
        geo=geo,
        raw_payload=merged,
        source="browser",
    )


def observation_to_json(observation: SoarListingRecord) -> dict[str, Any]:
    return observation.model_dump(mode="json")
