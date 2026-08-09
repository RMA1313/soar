from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from soar_harvester import cli
from soar_harvester.inspect_parse import parse_listing_payload
from soar_harvester.soar_client import (
    SoarClient,
    SoarListingAuthError,
    SoarListingNotFoundError,
    SoarListingResponseError,
    SoarListingTimeoutError,
)


def _transport(handler: Any) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_soar_client_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/listings/142107"
        return httpx.Response(
            200,
            json={
                "id": "142107",
                "uploader": "example-user",
                "tags": ["forest", "snow"],
                "dates": ["2024-01-01"],
                "image_url": "https://sp.soar.earth/listing-original/142107?token=secret",
                "geometry": {"type": "Point", "coordinates": [1, 2]},
            },
        )

    async with SoarClient(
        "https://api-beta.soar.earth",
        transport=_transport(handler),
    ) as client:
        result = await client.fetch_listing("142107")

    assert result.source == "api"
    assert result.raw_payload["id"] == "142107"
    assert result.observation.metadata.uploader_name == "example-user"
    assert result.observation.metadata.canonical_url is not None


@pytest.mark.asyncio
async def test_soar_client_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    async with SoarClient(
        "https://api-beta.soar.earth",
        transport=_transport(handler),
    ) as client:
        with pytest.raises(SoarListingNotFoundError):
            await client.fetch_listing("142107")


@pytest.mark.asyncio
async def test_soar_client_auth_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    async with SoarClient(
        "https://api-beta.soar.earth",
        transport=_transport(handler),
    ) as client:
        with pytest.raises(SoarListingAuthError):
            await client.fetch_listing("142107")


@pytest.mark.asyncio
async def test_soar_client_invalid_json() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="{not-json")

    async with SoarClient(
        "https://api-beta.soar.earth",
        transport=_transport(handler),
    ) as client:
        with pytest.raises(SoarListingResponseError):
            await client.fetch_listing("142107")


@pytest.mark.asyncio
async def test_soar_client_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    async with SoarClient(
        "https://api-beta.soar.earth",
        transport=_transport(handler),
    ) as client:
        with pytest.raises(SoarListingTimeoutError):
            await client.fetch_listing("142107")


@pytest.mark.asyncio
async def test_soar_client_malformed_payload() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=["not-an-object"])

    async with SoarClient(
        "https://api-beta.soar.earth",
        transport=_transport(handler),
    ) as client:
        with pytest.raises(SoarListingResponseError):
            await client.fetch_listing("142107")


@pytest.mark.asyncio
async def test_soar_client_html_response_reports_details() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text=(
                "<!doctype html><html><head><title>Soar | The New Atlas"
                "</title></head><body>app shell</body></html>"
            ),
        )

    async with SoarClient(
        "https://api-beta.soar.earth",
        transport=_transport(handler),
    ) as client:
        with pytest.raises(SoarListingResponseError) as excinfo:
            await client.fetch_listing("142107")

    assert "content_type='text/html; charset=utf-8'" in str(excinfo.value)


@pytest.mark.asyncio
async def test_soar_client_html_auth_page_raises_auth_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text="<!doctype html><html><body>Please sign in to continue</body></html>",
        )

    async with SoarClient(
        "https://api-beta.soar.earth",
        transport=_transport(handler),
    ) as client:
        with pytest.raises(SoarListingAuthError):
            await client.fetch_listing("142107")


def test_parse_sanitized_fixture_normalizes_listing() -> None:
    payload = json.loads(
        (
            Path(__file__).parent
            / "fixtures"
            / "soar_listing_142107_sanitized.json"
        ).read_text()
    )
    observation = parse_listing_payload(
        listing_id="142107", payload=payload, source="api/network"
    )
    assert observation.metadata.uploader_name == "example-user"
    assert observation.metadata.tags == ["forest", "snow"]
    assert observation.metadata.canonical_url is not None
    assert "token=%3Credacted%3E" in observation.metadata.canonical_url
    assert observation.geo is not None
    assert observation.geo.geo_source == "api"
    assert observation.geo.geo_confidence == "exact"
    assert observation.geo.center == {"lat": 29.667004, "lon": 52.4191625}
    assert observation.geo.footprint == {
        "type": "Polygon",
        "coordinates": [
            [
                [52.424544, 29.66289],
                [52.413781, 29.66289],
                [52.413781, 29.671118],
                [52.424544, 29.671118],
                [52.424544, 29.66289],
            ]
        ],
    }


def test_api_and_raw_snapshot_normalization_match() -> None:
    payload = json.loads(
        (
            Path(__file__).parent
            / "fixtures"
            / "soar_listing_142107_sanitized.json"
        ).read_text()
    )
    api_record = parse_listing_payload(
        listing_id="142107",
        payload=payload,
        source="api/network",
    )
    raw_record = parse_listing_payload(
        listing_id="142107",
        payload={**payload, "unknown_field": {"nested": True}},
        source="api/network",
    )
    assert api_record.metadata == raw_record.metadata
    assert api_record.geo == raw_record.geo


def test_geo_polygon_geometry_is_preserved() -> None:
    record = parse_listing_payload(
        listing_id="142107",
        payload={
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [
                        [51.0, 35.0],
                        [52.0, 35.0],
                        [52.0, 36.0],
                        [51.0, 36.0],
                        [51.0, 35.0],
                    ]
                ],
            }
        },
        source="api/network",
    )
    assert record.geo is not None
    assert record.geo.footprint == {
        "type": "Polygon",
        "coordinates": [
            [
                [51.0, 35.0],
                [52.0, 35.0],
                [52.0, 36.0],
                [51.0, 36.0],
                [51.0, 35.0],
            ]
        ],
    }
    assert record.geo.center == {"lat": 35.5, "lon": 51.5}


def test_normalization_handles_malformed_optional_fields_and_duplicates() -> None:
    record = parse_listing_payload(
        listing_id="142107",
        payload={
            "uploader": None,
            "uploader_id": "",
            "tags": ["forest", "forest", " snow ", None, 3],
            "createdAt": "2024-01-01T00:00:00-05:00",
            "updatedAt": 1704067200,
            "image_url": "https://cdn.example/listing-original/142107?token=secret",
        },
        source="api/network",
    )
    assert record.metadata.uploader_name is None
    assert record.metadata.uploader_id is None
    assert record.metadata.tags == ["forest", "snow"]
    assert record.metadata.published_at is not None
    assert record.metadata.published_at.tzinfo is not None
    assert record.metadata.uploaded_at is not None
    assert record.metadata.uploaded_at.tzinfo is not None
    assert record.metadata.canonical_url is not None


def test_inspect_prefers_api_then_browser_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class FakeResult:
        def __init__(self) -> None:
            self.observation = parse_listing_payload(
                listing_id="142107",
                payload={"uploader": "api-user"},
                source="api/network",
            )
            self.raw_payload = {"uploader": "api-user"}
            self.source = "api"

    class FakeClient:
        def __init__(self, base_url: str) -> None:
            self.base_url = base_url

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        async def fetch_listing(self, listing_id: str) -> FakeResult:
            calls.append("api")
            return FakeResult()

    async def fake_browser(settings: Any, handler: Any) -> dict[str, object]:
        calls.append("browser")
        return {"listing_id": "142107", "path": "browser"}

    monkeypatch.setattr(cli, "SoarClient", FakeClient)
    monkeypatch.setattr(cli, "with_persistent_context", fake_browser)
    runner = CliRunner()
    result = runner.invoke(cli.app, ["inspect", "142107", "--json"])
    assert result.exit_code == 0
    assert '"path": "api"' in result.stdout
    assert calls == ["api"]


def test_inspect_browser_fallback_when_api_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class FakeClient:
        def __init__(self, base_url: str) -> None:
            self.base_url = base_url

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        async def fetch_listing(self, listing_id: str) -> Any:
            calls.append("api")
            raise SoarListingResponseError("bad payload")

    async def fake_browser(settings: Any, handler: Any) -> dict[str, object]:
        calls.append("browser")
        return {"listing_id": "142107", "path": "browser"}

    monkeypatch.setattr(cli, "SoarClient", FakeClient)
    monkeypatch.setattr(cli, "with_persistent_context", fake_browser)
    runner = CliRunner()
    result = runner.invoke(cli.app, ["inspect", "142107", "--json"])
    assert result.exit_code == 0
    assert '"path": "browser"' in result.stdout
    assert calls == ["api", "browser"]


def test_inspect_save_raw_writes_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    saved: dict[str, Any] = {}

    class FakeResult:
        def __init__(self) -> None:
            self.observation = parse_listing_payload(
                listing_id="142107",
                payload={"uploader": "api-user"},
                source="api/network",
            )
            self.raw_payload = {
                "uploader": "api-user",
                "image_url": "https://cdn.example/listing-original/142107?token=secret",
            }
            self.source = "api"

    class FakeClient:
        def __init__(self, base_url: str) -> None:
            self.base_url = base_url

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        async def fetch_listing(self, listing_id: str) -> FakeResult:
            return FakeResult()

    def fake_save_raw_snapshot(**kwargs: Any) -> None:
        saved.update(kwargs)

    monkeypatch.setenv("SOAR_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "SoarClient", FakeClient)
    monkeypatch.setattr(cli, "save_raw_snapshot", fake_save_raw_snapshot)
    runner = CliRunner()
    result = runner.invoke(cli.app, ["inspect", "142107", "--save-raw", "--json"])

    assert result.exit_code == 0
    assert Path(saved["data_dir"]) == tmp_path
    assert saved["listing_id"] == "142107"
    assert saved["acquisition_path"] == "api"
    assert "token=secret" in saved["payload"]["image_url"]
