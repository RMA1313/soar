from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx


@dataclass(slots=True)
class DiscoveryListingSummary:
    id: int | None
    title: str | None = None
    user_name: str | None = None
    listing_type: str | None = None
    seo_title: str | None = None


@dataclass(slots=True)
class DiscoveryPage:
    endpoint: str
    method: str
    listings: list[DiscoveryListingSummary]
    next_cursor: str | int | None
    location_hints: list[Any]
    raw_payload: dict[str, Any]


_SENSITIVE_KEYS = {
    "access_token",
    "auth",
    "authorization",
    "code",
    "expires",
    "signature",
    "sig",
    "token",
    "x-amz-signature",
}


def sanitize_endpoint(url: str) -> str:
    split = urlsplit(url)
    pairs = []
    for key, raw_value in parse_qsl(split.query, keep_blank_values=True):
        redacted = "<redacted>" if key.lower() in _SENSITIVE_KEYS else raw_value
        pairs.append((key, redacted))
    return urlunsplit(
        (split.scheme, split.netloc, split.path, urlencode(pairs), split.fragment)
    )


def _as_int(value: Any) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def parse_discovery_response(
    *,
    endpoint: str,
    method: str,
    payload: dict[str, Any],
) -> DiscoveryPage:
    listings_raw = payload.get("listings")
    if not isinstance(listings_raw, list):
        listings_raw = payload.get("list")
    if not isinstance(listings_raw, list):
        raise ValueError("Discovery payload must include a listings or list array.")

    listings: list[DiscoveryListingSummary] = []
    for item in listings_raw:
        if not isinstance(item, dict):
            continue
        listing_id = _as_int(item.get("id"))
        if listing_id is not None:
            listings.append(
                DiscoveryListingSummary(
                    id=listing_id,
                    title=(
                        item.get("title")
                        if isinstance(item.get("title"), str)
                        else item.get("label")
                        if isinstance(item.get("label"), str)
                        else None
                    ),
                    user_name=(
                        item.get("userName")
                        if isinstance(item.get("userName"), str)
                        else None
                    ),
                    listing_type=(
                        item.get("listingType")
                        if isinstance(item.get("listingType"), str)
                        else None
                    ),
                    seo_title=(
                        item.get("seoTitle")
                        if isinstance(item.get("seoTitle"), str)
                        else None
                    ),
                )
            )
            continue
        label = item.get("label")
        if isinstance(label, str):
            listings.append(DiscoveryListingSummary(id=None, title=label))

    next_cursor = payload.get("nextCursor")
    location_hints = payload.get("locationHints")
    if not isinstance(location_hints, list):
        location_hints = []
    return DiscoveryPage(
        endpoint=sanitize_endpoint(endpoint),
        method=method.upper(),
        listings=listings,
        next_cursor=next_cursor if isinstance(next_cursor, (str, int)) else None,
        location_hints=location_hints,
        raw_payload=payload,
    )


async def fetch_discovery_page(
    client: httpx.AsyncClient,
    *,
    endpoint: str,
    method: str = "GET",
) -> DiscoveryPage:
    if method.upper() != "GET":
        raise ValueError("Only GET discovery endpoints are supported.")
    response = await client.get(endpoint)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Discovery response must be a JSON object.")
    return parse_discovery_response(endpoint=endpoint, method=method, payload=payload)
