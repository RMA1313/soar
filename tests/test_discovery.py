from __future__ import annotations

import httpx
import pytest

from soar_harvester.discovery import (
    fetch_discovery_page,
    parse_discovery_response,
    sanitize_endpoint,
)


def test_sanitize_endpoint_redacts_sensitive_query_values() -> None:
    url = "https://api-beta.soar.earth/v1/listings?token=secret&limit=5&offset=0"
    assert sanitize_endpoint(url) == (
        "https://api-beta.soar.earth/v1/listings?token=%3Credacted%3E&limit=5&offset=0"
    )


def test_parse_discovery_response_parses_listing_feed() -> None:
    page = parse_discovery_response(
        endpoint="/v1/listings?limit=2&offset=0",
        method="get",
        payload={
            "listings": [
                {
                    "id": 142286,
                    "title": "Destruction at Taman Oil Depot",
                    "userName": "Artanis 04",
                    "listingType": "GIF",
                    "seoTitle": "example-slug-142286",
                },
                {"id": "142284", "title": "Second listing"},
            ],
            "nextCursor": 25,
            "locationHints": [],
        },
    )

    assert page.method == "GET"
    assert page.next_cursor == 25
    assert [item.id for item in page.listings] == [142286, 142284]
    assert page.listings[0].user_name == "Artanis 04"
    assert page.listings[0].listing_type == "GIF"
    assert page.listings[0].seo_title == "example-slug-142286"


def test_parse_discovery_response_parses_autocomplete_list() -> None:
    page = parse_discovery_response(
        endpoint="/v1/platform/autocomplete?text=wildfire&types=SEARCH&limit=10",
        method="GET",
        payload={
            "list": [
                {"id": 142286, "label": "Destruction at Taman Oil Depot"},
                {"label": "Wildfire"},
            ]
        },
    )

    assert [item.id for item in page.listings] == [142286, None]
    assert page.listings[0].title == "Destruction at Taman Oil Depot"
    assert page.listings[1].title == "Wildfire"


def test_parse_discovery_response_rejects_malformed_payload() -> None:
    with pytest.raises(ValueError):
        parse_discovery_response(
            endpoint="/v1/listings?limit=2",
            method="GET",
            payload={"items": []},
        )


def test_parse_discovery_response_handles_empty_feed() -> None:
    page = parse_discovery_response(
        endpoint="/v1/listings?limit=2",
        method="GET",
        payload={"listings": [], "nextCursor": None, "locationHints": None},
    )

    assert page.listings == []
    assert page.next_cursor is None
    assert page.location_hints == []


@pytest.mark.asyncio
async def test_fetch_discovery_page_uses_direct_httpx() -> None:
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["query"] = request.url.query.decode()
        return httpx.Response(
            200,
            json={
                "listings": [{"id": 142286, "title": "Example"}],
                "nextCursor": "cursor-1",
                "locationHints": [],
            },
        )

    async with httpx.AsyncClient(
        base_url="https://api-beta.soar.earth",
        transport=httpx.MockTransport(handler),
    ) as client:
        page = await fetch_discovery_page(
            client,
            endpoint="/v1/listings?limit=5&offset=0&token=secret",
        )

    assert captured["method"] == "GET"
    assert captured["path"] == "/v1/listings"
    assert "token=secret" in captured["query"]
    assert page.endpoint.endswith("token=%3Credacted%3E")
    assert [item.id for item in page.listings] == [142286]
