from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

import httpx

from soar_harvester.db import make_session_factory
from soar_harvester.image_downloader import (
    DownloadedImageAsset,
    ImageDownloadAuthError,
    ImageDownloadError,
    download_original_image,
    resolve_original_asset_source,
)
from soar_harvester.inspect_browser import with_persistent_context
from soar_harvester.inspect_models import NormalizedGeoModel, NormalizedListingMetadata
from soar_harvester.inspect_normalize import normalize_listing_id
from soar_harvester.inspect_parse import (
    parse_listing_observation,
    parse_listing_payload,
)
from soar_harvester.persistence import ListingWrite, upsert_listing
from soar_harvester.raw_snapshot import save_raw_snapshot
from soar_harvester.soar_client import (
    SoarClient,
    SoarClientError,
    SoarListingAuthError,
    SoarListingNotFoundError,
    SoarListingResponseError,
    SoarListingTimeoutError,
)

FetchStage = Literal[
    "fetch",
    "snapshot",
    "normalize",
    "geo",
    "image",
    "validation",
    "persistence",
]


class FetchPipelineError(RuntimeError):
    def __init__(self, stage: FetchStage, message: str) -> None:
        super().__init__(message)
        self.stage = stage


@dataclass(slots=True, frozen=True)
class FetchPipelineResult:
    listing_id: str
    title: str | None
    geo_summary: str
    image_path: str | None
    image_dimensions: str | None
    image_bytes: int | None
    sha256: str | None
    persisted: bool
    download_status: str
    acquisition_path: str
    raw_snapshot_path: str | None
    image_skipped: bool


def _geo_summary(geo: NormalizedGeoModel | None) -> str:
    if geo is None:
        return "none"
    parts: list[str] = [geo.geo_source, geo.geo_confidence]
    if geo.center is not None:
        parts.append(f"center={geo.center['lat']:.6f},{geo.center['lon']:.6f}")
    return " / ".join(parts)


def _validate_pipeline_result(
    *,
    listing_id: str,
    metadata: NormalizedListingMetadata,
    geo: NormalizedGeoModel | None,
    image: DownloadedImageAsset | None,
    persisted_path: Path | None,
) -> None:
    if metadata.listing_id != listing_id:
        raise FetchPipelineError("validation", "Normalized listing id mismatch.")
    if geo is not None and geo.center is not None:
        lat = geo.center["lat"]
        lon = geo.center["lon"]
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise FetchPipelineError("validation", "Invalid normalized geo center.")
    if image is not None:
        if image.path.suffix == ".part":
            raise FetchPipelineError(
                "validation", "Persisted image path cannot end in .part."
            )
        if not image.path.exists():
            raise FetchPipelineError("validation", "Downloaded image is missing.")
        if image.bytes_written != image.path.stat().st_size:
            raise FetchPipelineError(
                "validation", "Downloaded image metadata mismatch."
            )
    if persisted_path is not None and persisted_path.suffix == ".part":
        raise FetchPipelineError("validation", "Raw snapshot path cannot end in .part.")


async def _browser_listing_payload(
    settings: Any, listing_id: str
) -> tuple[dict[str, Any], str]:
    description_query = (
        "document.querySelector('meta[name=\"description\"]')?.content ?? null,"
    )

    async def _handler(page: Any) -> tuple[dict[str, Any], str]:
        response_task = page.wait_for_event(
            "response",
            predicate=lambda response: (
                f"/v1/listings/{listing_id}" in response.url
                and response.request.resource_type in {"fetch", "xhr"}
            ),
            timeout=30000,
        )
        await page.goto(
            f"{settings.soar_base_url.rstrip('/')}/maps/{listing_id}",
            wait_until="domcontentloaded",
        )
        listing_response = await response_task
        responses: list[dict[str, Any]] = []

        async def _on_response(response: Any) -> None:
            if f"/v1/listings/{listing_id}" not in response.url:
                return
            if response.request.resource_type not in {"fetch", "xhr"}:
                return
            try:
                body = await response.json()
            except Exception:
                body = None
            responses.append({"url": response.url, "json": body})

        page.on("response", _on_response)
        try:
            body = await listing_response.json()
        except Exception as exc:
            raise FetchPipelineError(
                "fetch",
                (
                    "Browser fallback found the listing response, but it was "
                    "not valid JSON."
                ),
            ) from exc
        responses.append({"url": listing_response.url, "json": body})
        observation = parse_listing_observation(
            listing_id=listing_id,
            responses=responses,
            dom_html=await page.content(),
            runtime=await page.evaluate(
                "() => ({"
                " canonical_url:"
                " document.querySelector('link[rel=\"canonical\"]')?.href ?? null,"
                " title: document.title || null,"
                f" description: {description_query}"
                " })"
            ),
        )
        return observation.raw_payload, "browser"

    return cast(
        tuple[dict[str, Any], str],
        await with_persistent_context(settings, _handler),
    )


async def _browser_cookie_provider(settings: Any) -> dict[str, str]:
    async def _handler(page: Any) -> dict[str, str]:
        await page.goto(settings.soar_base_url, wait_until="networkidle")
        cookies = await page.context.cookies()
        return {cookie["name"]: cookie["value"] for cookie in cookies}

    return await with_persistent_context(settings, _handler)


async def run_fetch_pipeline(
    *,
    settings: Any,
    value: str,
    force: bool = False,
) -> FetchPipelineResult:
    listing_id = normalize_listing_id(value)
    raw_payload: dict[str, Any]
    acquisition_path = "api"
    try:
        async with SoarClient(settings.soar_base_url) as client:
            result = await client.fetch_listing(listing_id)
        raw_payload = result.raw_payload
    except SoarListingNotFoundError:
        raise
    except SoarListingAuthError as exc:
        raise FetchPipelineError("fetch", str(exc)) from exc
    except SoarListingResponseError:
        raw_payload, acquisition_path = await _browser_listing_payload(
            settings, listing_id
        )
    except (
        SoarListingTimeoutError,
        SoarClientError,
        httpx.HTTPError,
    ):
        raw_payload, acquisition_path = await _browser_listing_payload(
            settings, listing_id
        )
    except Exception as exc:
        raise FetchPipelineError("fetch", "Failed to fetch listing.") from exc
    try:
        raw_snapshot = save_raw_snapshot(
            data_dir=settings.data_dir,
            listing_id=listing_id,
            payload=raw_payload,
            source_url=f"{settings.soar_base_url.rstrip('/')}/v1/listings/{listing_id}",
            acquisition_path=acquisition_path,
            fetched_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        )
    except Exception as exc:  # pragma: no cover - converted below
        raise FetchPipelineError("snapshot", "Failed to save raw snapshot.") from exc

    try:
        observation = parse_listing_payload(
            listing_id=listing_id,
            payload=raw_payload,
            source="api/network" if acquisition_path == "api" else "dom",
        )
        metadata = observation.metadata
    except Exception as exc:
        raise FetchPipelineError("normalize", "Failed to normalize metadata.") from exc

    try:
        geo = observation.geo
    except Exception as exc:
        raise FetchPipelineError("geo", "Failed to resolve geo.") from exc

    image: DownloadedImageAsset | None = None
    try:
        source = resolve_original_asset_source(raw_payload, listing_id)
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
        ) as http_client:
            try:
                image = await download_original_image(
                    settings=settings,
                    listing_id=listing_id,
                    asset_source=source,
                    client=http_client,
                    force=force,
                )
            except ImageDownloadAuthError:
                cookies = await _browser_cookie_provider(settings)

                async def _cookies() -> dict[str, str]:
                    return cookies

                image = await download_original_image(
                    settings=settings,
                    listing_id=listing_id,
                    asset_source=source,
                    client=http_client,
                    force=force,
                    cookie_provider=_cookies,
                )
    except ImageDownloadError as exc:
        raise FetchPipelineError("image", "Failed to download image.") from exc

    persisted = False
    try:
        write = ListingWrite(
            metadata=metadata,
            geo=geo,
            image=image,
            raw_snapshot_path=raw_snapshot.listing_json
            if raw_snapshot.listing_json.exists()
            else None,
            fetched_at=datetime.now(UTC),
        )
        session_factory = make_session_factory(settings.database_url)
        with session_factory.begin() as session:
            upsert_listing(session, write)
            persisted = True
    except FetchPipelineError:
        raise
    except Exception as exc:
        raise FetchPipelineError("persistence", "Failed to persist listing.") from exc

    _validate_pipeline_result(
        listing_id=listing_id,
        metadata=metadata,
        geo=geo,
        image=image,
        persisted_path=raw_snapshot.listing_json,
    )

    image_path = None if image is None else str(image.path)
    dimensions = None
    if image is not None and image.width is not None and image.height is not None:
        dimensions = f"{image.width}x{image.height}"
    return FetchPipelineResult(
        listing_id=listing_id,
        title=metadata.title,
        geo_summary=_geo_summary(geo),
        image_path=image_path,
        image_dimensions=dimensions,
        image_bytes=None if image is None else image.bytes_written,
        sha256=None if image is None else image.sha256 or None,
        persisted=persisted,
        download_status=None if image is None else image.status,
        acquisition_path=acquisition_path,
        raw_snapshot_path=str(raw_snapshot.listing_json),
        image_skipped=image is not None and image.status != "downloaded",
    )
