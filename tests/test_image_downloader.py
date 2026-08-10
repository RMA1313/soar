from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from soar_harvester.cli import app
from soar_harvester.image_downloader import (
    AssetSource,
    ImageDownloadAuthError,
    ImageDownloadError,
    ImageDownloadNotFoundError,
    ImageDownloadResponseError,
    ImageDownloadTimeoutError,
    download_original_image,
    resolve_listing_asset_source,
    resolve_original_asset_source,
)
from soar_harvester.settings import Settings


def _transport(handler: Any) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _settings(tmp_path: Path) -> Settings:
    return Settings(data_dir=str(tmp_path), soar_base_url="https://beta.soar.earth")


def _png_bytes() -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + (2).to_bytes(4, "big")
        + (3).to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
        + b"\x00\x00\x00\x00"
    )


def _gif_bytes() -> bytes:
    return (
        b"GIF89a"
        + (4).to_bytes(2, "little")
        + (5).to_bytes(2, "little")
        + b"\x80\x00\x00"
        + b"\x00" * 10
    )


@pytest.mark.asyncio
async def test_download_png_streaming(tmp_path: Path) -> None:
    body = _png_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/asset.png"
        return httpx.Response(200, headers={"content-type": "image/png"}, content=body)

    settings = _settings(tmp_path)
    async with httpx.AsyncClient(transport=_transport(handler)) as client:
        asset = await download_original_image(
            settings=settings,
            listing_id="142107",
            asset_source=AssetSource("https://example.test/asset.png"),
            client=client,
        )

    assert asset.status == "downloaded"
    assert asset.mime_type == "image/png"
    assert asset.path.suffix == ".png"
    assert asset.width == 2
    assert asset.height == 3
    assert asset.bytes_written == len(body)
    assert asset.sha256 == hashlib.sha256(body).hexdigest()
    assert asset.path.read_bytes() == body


@pytest.mark.asyncio
async def test_download_gif_streaming(tmp_path: Path) -> None:
    body = _gif_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "image/gif"}, content=body)

    settings = _settings(tmp_path)
    async with httpx.AsyncClient(transport=_transport(handler)) as client:
        asset = await download_original_image(
            settings=settings,
            listing_id="142107",
            asset_source=AssetSource("https://example.test/asset.gif"),
            client=client,
        )

    assert asset.mime_type == "image/gif"
    assert asset.path.suffix == ".gif"
    assert asset.width == 4
    assert asset.height == 5


@pytest.mark.asyncio
async def test_download_skips_existing_file(tmp_path: Path) -> None:
    existing = tmp_path / "images" / "142107" / "original.gif"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_bytes(b"existing")

    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(
            200,
            content=_gif_bytes(),
            headers={"content-type": "image/gif"},
        )

    settings = _settings(tmp_path)
    async with httpx.AsyncClient(transport=_transport(handler)) as client:
        asset = await download_original_image(
            settings=settings,
            listing_id="142107",
            asset_source=AssetSource("https://example.test/asset.gif"),
            client=client,
        )

    assert asset.status == "skipped"
    assert asset.path == existing
    assert not called


@pytest.mark.asyncio
async def test_download_force_overwrites_existing_file(tmp_path: Path) -> None:
    existing = tmp_path / "images" / "142107" / "original.gif"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_bytes(b"existing")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=_gif_bytes(),
            headers={"content-type": "image/gif"},
        )

    settings = _settings(tmp_path)
    async with httpx.AsyncClient(transport=_transport(handler)) as client:
        asset = await download_original_image(
            settings=settings,
            listing_id="142107",
            asset_source=AssetSource("https://example.test/asset.gif"),
            client=client,
            force=True,
        )

    assert asset.status == "downloaded"
    assert asset.path == existing
    assert asset.path.read_bytes() == _gif_bytes()


@pytest.mark.asyncio
async def test_download_rejects_empty_content(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "image/png"}, content=b"")

    settings = _settings(tmp_path)
    async with httpx.AsyncClient(transport=_transport(handler)) as client:
        with pytest.raises(ImageDownloadResponseError):
            await download_original_image(
                settings=settings,
                listing_id="142107",
                asset_source=AssetSource("https://example.test/asset.png"),
                client=client,
                force=True,
            )


@pytest.mark.asyncio
async def test_download_rejects_invalid_mime(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"nope",
        )

    settings = _settings(tmp_path)
    async with httpx.AsyncClient(transport=_transport(handler)) as client:
        with pytest.raises(ImageDownloadResponseError):
            await download_original_image(
                settings=settings,
                listing_id="142107",
                asset_source=AssetSource("https://example.test/asset.png"),
                client=client,
                force=True,
            )


@pytest.mark.asyncio
async def test_download_401_403_404_timeout_transport_and_stream_cleanup(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)

    async def run_case(response: httpx.Response | Exception) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if isinstance(response, Exception):
                raise response
            return response

        async with httpx.AsyncClient(transport=_transport(handler)) as client:
            if isinstance(response, httpx.Response) and response.status_code == 404:
                with pytest.raises(ImageDownloadNotFoundError):
                    await download_original_image(
                        settings=settings,
                        listing_id="142107",
                        asset_source=AssetSource("https://example.test/asset.png"),
                        client=client,
                        force=True,
                    )
            elif isinstance(response, httpx.Response) and response.status_code in {
                401,
                403,
            }:
                with pytest.raises(ImageDownloadAuthError):
                    await download_original_image(
                        settings=settings,
                        listing_id="142107",
                        asset_source=AssetSource("https://example.test/asset.png"),
                        client=client,
                        force=True,
                    )
            elif isinstance(response, httpx.Response) and response.status_code == 500:
                with pytest.raises(ImageDownloadResponseError):
                    await download_original_image(
                        settings=settings,
                        listing_id="142107",
                        asset_source=AssetSource("https://example.test/asset.png"),
                        client=client,
                        force=True,
                    )
            elif isinstance(response, httpx.TimeoutException):
                with pytest.raises(ImageDownloadTimeoutError):
                    await download_original_image(
                        settings=settings,
                        listing_id="142107",
                        asset_source=AssetSource("https://example.test/asset.png"),
                        client=client,
                        force=True,
                    )
            else:
                with pytest.raises(ImageDownloadError):
                    await download_original_image(
                        settings=settings,
                        listing_id="142107",
                        asset_source=AssetSource("https://example.test/asset.png"),
                        client=client,
                        force=True,
                    )

    await run_case(httpx.Response(404))
    await run_case(httpx.Response(401))
    await run_case(httpx.Response(403))
    await run_case(
        httpx.Response(
            500,
            headers={"content-type": "image/png"},
            content=_png_bytes(),
        )
    )
    await run_case(
        httpx.ReadTimeout(
            "timed out",
            request=httpx.Request("GET", "https://example.test/asset.png"),
        )
    )


@pytest.mark.asyncio
async def test_download_cleans_part_on_interrupted_stream(tmp_path: Path) -> None:
    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> Any:
            yield _png_bytes()[:20]
            raise httpx.ReadError("boom")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "image/png"},
            stream=BrokenStream(),
        )

    settings = _settings(tmp_path)
    part_path = tmp_path / "images" / "142107" / "original.part"
    async with httpx.AsyncClient(transport=_transport(handler)) as client:
        with pytest.raises(ImageDownloadError):
            await download_original_image(
                settings=settings,
                listing_id="142107",
                asset_source=AssetSource("https://example.test/asset.png"),
                client=client,
                force=True,
            )

    assert not part_path.exists()


def test_resolve_original_asset_source_prefers_payload_url() -> None:
    source = resolve_original_asset_source(
        {"image_url": "https://cdn.example/listing-original/142107?token=secret"},
        "142107",
    )
    assert source.url.endswith("token=secret")
    assert source.requires_auth


def test_resolve_listing_asset_source_uses_payload_url() -> None:
    resolved = resolve_listing_asset_source(
        {
            "listingType": "VIDEO",
            "image_url": "https://cdn.example/listing-original/142107?token=secret",
        },
        "142107",
    )
    assert resolved.status == "original_image"
    assert resolved.source is not None
    assert resolved.source.url.endswith("token=secret")
    assert resolved.source.requires_auth


def test_resolve_listing_asset_source_ignores_generic_url_for_wms() -> None:
    resolved = resolve_listing_asset_source(
        {
            "listingType": "WMS",
            "url": "https://short-preview.soar.earth/prod/wms/legend/9.png",
        },
        "9",
    )
    assert resolved.status == "no_original_asset"
    assert resolved.source is None
    assert resolved.kind == "unknown"


@pytest.mark.parametrize(
    ("payload", "expected_status", "has_source"),
    [
        (
            {
                "listingType": "GIF",
                "filename": "listing/prod/9/original.gif",
                "isAccessibleToCurrentUser": True,
            },
            "original_image",
            True,
        ),
        (
            {
                "listingType": "IMAGE",
                "filename": "listing/prod/9/original.jpg",
                "filenameOptimized": "listing/prod/9/optimized.avif",
                "isAccessibleToCurrentUser": True,
            },
            "original_image",
            True,
        ),
        (
            {"listingType": "COG", "tileUrl": "https://example.test/tile"},
            "cog",
            False,
        ),
        (
            {"listingType": "TILE_LAYER", "tileUrl": "https://example.test/tile"},
            "tile_layer",
            False,
        ),
        (
            {"listingType": "WMS", "serverUrl": "https://example.test/wms"},
            "wms",
            False,
        ),
        (
            {"listingType": "WMS", "legendUrl": "https://example.test/legend.png"},
            "wms",
            False,
        ),
        (
            {"listingType": "WMS", "previewUrl": "https://example.test/preview.png"},
            "wms",
            False,
        ),
        (
            {"listingType": "WMS"},
            "no_original_asset",
            False,
        ),
        (
            {"listingType": "WMTS", "serverUrl": "https://example.test/wmts"},
            "wmts",
            False,
        ),
        (
            {
                "listingType": "EXTERNAL_TILE_LAYER",
                "tileUrl": "https://example.test/tms",
            },
            "external_tile_layer",
            False,
        ),
        (
            {"listingType": "COLLECTION", "filename": "listing/prod/9/thumb.jpg"},
            "metadata_only",
            False,
        ),
    ],
)
def test_resolve_listing_asset_source_classifies_known_types(
    payload: dict[str, Any], expected_status: str, has_source: bool
) -> None:
    resolved = resolve_listing_asset_source(payload, "9")
    assert resolved.status == expected_status
    assert (resolved.source is not None) is has_source


def test_resolve_listing_asset_source_marks_wms_inaccessible_when_gated() -> None:
    resolved = resolve_listing_asset_source(
        {
            "listingType": "WMS",
            "serverUrl": "https://example.test/wms",
            "isAccessibleToCurrentUser": False,
        },
        "9",
    )
    assert resolved.status == "inaccessible"
    assert resolved.source is None


def test_resolve_listing_asset_source_reports_verified_wms_original() -> None:
    resolved = resolve_listing_asset_source(
        {
            "listingType": "WMS",
            "original_image_url": "https://cdn.example/original.png?signature=abc",
        },
        "9",
    )
    assert resolved.status == "original_image"
    assert resolved.kind == "original_asset"
    assert resolved.source is not None
    assert resolved.source.requires_auth


def test_download_command_help_includes_new_command() -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "download" in result.output
