from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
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


@dataclass(slots=True, frozen=True)
class DiscoveryCatalogEntry:
    source_id: str
    discovered_at: datetime
    last_seen_at: datetime
    discovery_source: str
    summary: dict[str, Any] | None = None


@dataclass(slots=True)
class DiscoveryRunResult:
    pages_fetched: int
    ids_seen: int
    new_ids: int
    existing_ids: int
    first_sampled_ids: list[str]
    last_sampled_ids: list[str]
    stop_reason: str
    entries: list[DiscoveryCatalogEntry]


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


def _as_str(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return str(value)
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


def _current_utc() -> datetime:
    return datetime.now(UTC)


def _summary_from_item(item: dict[str, Any]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for key in ("title", "label", "userName", "listingType", "seoTitle"):
        value = item.get(key)
        if isinstance(value, str):
            summary[key] = value
    return summary


def _normalize_page_size(page_size: int, max_page_size: int) -> int:
    if page_size < 1:
        return 1
    return min(page_size, max_page_size)


async def enumerate_catalog_pages(
    client: httpx.AsyncClient,
    *,
    endpoint: str,
    page_size: int,
    limit: int | None = None,
    max_page_size: int = 200,
) -> DiscoveryRunResult:
    page_size = _normalize_page_size(page_size, max_page_size)
    now = _current_utc()
    offset = 0
    pages_fetched = 0
    seen_ids: set[str] = set()
    seen_page_signatures: set[tuple[str, ...]] = set()
    first_sampled_ids: list[str] = []
    last_sampled_ids: list[str] = []
    entries: list[DiscoveryCatalogEntry] = []
    stop_reason = "exhausted"

    while True:
        if limit is not None and len(seen_ids) >= limit:
            stop_reason = "limit-reached"
            break

        effective_limit = page_size
        if limit is not None:
            effective_limit = min(effective_limit, limit - len(seen_ids))
            if effective_limit < 1:
                stop_reason = "limit-reached"
                break

        page_endpoint = (
            f"{endpoint}&limit={effective_limit}&offset={offset}"
            if "?" in endpoint
            else f"{endpoint}?limit={effective_limit}&offset={offset}"
        )
        page = await fetch_discovery_page(client, endpoint=page_endpoint)
        pages_fetched += 1
        ids_in_page = [
            item.id for item in page.listings if item.id is not None
        ]
        page_signature = tuple(str(item_id) for item_id in ids_in_page)
        if page_signature in seen_page_signatures:
            stop_reason = "repeated-page"
            break
        seen_page_signatures.add(page_signature)

        if not ids_in_page:
            stop_reason = "empty-page"
            break

        page_new_ids = 0
        for item in page.listings:
            if item.id is None:
                continue
            source_id = str(item.id)
            if source_id in seen_ids:
                continue
            seen_ids.add(source_id)
            page_new_ids += 1
            if len(first_sampled_ids) < 5:
                first_sampled_ids.append(source_id)
            last_sampled_ids.append(source_id)
            if len(last_sampled_ids) > 5:
                last_sampled_ids.pop(0)
            entries.append(
                DiscoveryCatalogEntry(
                    source_id=source_id,
                    discovered_at=now,
                    last_seen_at=now,
                    discovery_source="frontend-feed",
                    summary={
                        **_summary_from_item(
                            next(
                                raw
                                for raw in page.raw_payload.get("listings", [])
                                if isinstance(raw, dict)
                                and _as_str(raw.get("id")) == source_id
                            )
                        ),
                        **(
                            {"nextCursor": page.next_cursor}
                            if page.next_cursor is not None
                            else {}
                        ),
                    }
                    or None,
                )
            )
            if limit is not None and len(seen_ids) >= limit:
                stop_reason = "limit-reached"
                break

        if page_new_ids == 0:
            stop_reason = "no-new-ids"
            break

        if page.next_cursor is None:
            stop_reason = "pagination-exhausted"
            break

        if isinstance(page.next_cursor, int):
            offset = page.next_cursor
        elif isinstance(page.next_cursor, str) and page.next_cursor.isdigit():
            offset = int(page.next_cursor)
        else:
            offset += page_size

        if len(page.listings) < effective_limit:
            stop_reason = "pagination-exhausted"
            break

    return DiscoveryRunResult(
        pages_fetched=pages_fetched,
        ids_seen=len(seen_ids),
        new_ids=len(entries),
        existing_ids=0,
        first_sampled_ids=first_sampled_ids,
        last_sampled_ids=last_sampled_ids,
        stop_reason=stop_reason,
        entries=entries,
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
