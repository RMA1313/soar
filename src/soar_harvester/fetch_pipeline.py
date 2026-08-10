from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

import httpx

from soar_harvester.db import make_session_factory
from soar_harvester.image_downloader import (
    AssetClassification,
    AssetSourceKind,
    DownloadedImageAsset,
    ImageDownloadAuthError,
    download_original_image,
    inspect_downloaded_image,
    resolve_listing_asset_source,
)
from soar_harvester.inspect_browser import with_persistent_context
from soar_harvester.inspect_models import NormalizedGeoModel, NormalizedListingMetadata
from soar_harvester.inspect_normalize import normalize_listing_id
from soar_harvester.inspect_parse import (
    parse_listing_observation,
    parse_listing_payload,
)
from soar_harvester.persistence import ListingWrite, get_listing, upsert_listing
from soar_harvester.progress import ProgressReporter
from soar_harvester.raw_snapshot import load_raw_snapshot, save_raw_snapshot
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
    download_status: str | None
    asset_status: str
    acquisition_path: str
    raw_snapshot_path: str | None
    image_skipped: bool


@dataclass(slots=True, frozen=True)
class FetchPipelineLimits:
    api_semaphore: Any | None = None
    image_semaphore: Any | None = None


@asynccontextmanager
async def _maybe_limit(semaphore: Any | None) -> Any:
    if semaphore is None:
        yield
        return
    async with semaphore:
        yield


def _geo_summary(geo: NormalizedGeoModel | None) -> str:
    if geo is None:
        return "none"
    parts: list[str] = [geo.geo_source, geo.geo_confidence]
    if geo.center is not None:
        parts.append(f"center={geo.center['lat']:.6f},{geo.center['lon']:.6f}")
    return " / ".join(parts)


def _sanitize_error(stage: FetchStage, exc: Exception) -> str:
    message = str(exc).strip().replace("\n", " ")
    if not message:
        message = "unexpected error"
    return f"{stage}: {message}"


def _is_terminal_asset_status(status: str) -> bool:
    return status in {
        AssetClassification.METADATA_ONLY.value,
        AssetClassification.UNSUPPORTED_ASSET_TYPE.value,
        AssetClassification.INACCESSIBLE.value,
        AssetClassification.WMS.value,
        AssetClassification.NO_ORIGINAL_ASSET.value,
    }


def _is_valid_image(image: DownloadedImageAsset | None) -> bool:
    return (
        image is not None
        and image.path.exists()
        and image.path.suffix != ".part"
        and image.path.stat().st_size == image.bytes_written
    )


def _load_existing_image(settings: Any, listing_id: str) -> DownloadedImageAsset | None:
    try:
        image = inspect_downloaded_image(settings.data_dir, listing_id)
    except Exception:
        return None
    return image if _is_valid_image(image) else None


def _load_existing_snapshot(settings: Any, listing_id: str) -> dict[str, Any] | None:
    try:
        return load_raw_snapshot(settings.data_dir, listing_id)
    except Exception:
        return None


def _row_path(row: dict[str, Any] | None, key: str) -> Path | None:
    value = None if row is None else row.get(key)
    return None if value is None else Path(value)


def _row_geo_summary(row: dict[str, Any] | None) -> str:
    if row is None:
        return "none"
    parts: list[str] = []
    geo_source = row.get("geo_source")
    geo_confidence = row.get("geo_confidence")
    if geo_source:
        parts.append(str(geo_source))
    if geo_confidence:
        parts.append(str(geo_confidence))
    center = row.get("center")
    if isinstance(center, dict):
        try:
            parts.append(
                f"center={center['lat']:.6f},{center['lon']:.6f}"
            )
        except Exception:
            pass
    return " / ".join(parts) if parts else "none"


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
    limits: FetchPipelineLimits | None = None,
    progress: ProgressReporter | None = None,
) -> FetchPipelineResult:
    listing_id = normalize_listing_id(value)
    session_factory = make_session_factory(settings.database_url)
    with session_factory.begin() as session:
        existing_row = get_listing(session, listing_id)
    existing_image = _load_existing_image(settings, listing_id)
    existing_snapshot = _load_existing_snapshot(settings, listing_id)
    existing_snapshot_path = _row_path(existing_row, "raw_snapshot_path")
    if existing_snapshot is None and existing_snapshot_path is not None:
        try:
            existing_snapshot = load_raw_snapshot(settings.data_dir, listing_id)
        except Exception:
            existing_snapshot = None

    if (
        not force
        and existing_row is not None
        and existing_row.get("status") == "complete"
        and existing_snapshot is not None
        and existing_image is not None
    ):
        return FetchPipelineResult(
            listing_id=listing_id,
            title=existing_row.get("title"),
            geo_summary=_row_geo_summary(existing_row),
            image_path=str(existing_image.path),
            image_dimensions=(
                None
                if existing_image.width is None or existing_image.height is None
                else f"{existing_image.width}x{existing_image.height}"
            ),
            image_bytes=existing_image.bytes_written,
            sha256=existing_image.sha256 or None,
            persisted=True,
            download_status=existing_image.status,
            asset_status=AssetClassification.ORIGINAL_IMAGE.value,
            acquisition_path="reused",
            raw_snapshot_path=existing_row.get("raw_snapshot_path"),
            image_skipped=True,
        )

    raw_payload: dict[str, Any]
    acquisition_path = (
        "snapshot" if existing_snapshot is not None and not force else "api"
    )
    metadata_fetched_at = datetime.now(UTC)
    try:
        if existing_snapshot is not None and not force:
            raw_payload = existing_snapshot
        else:
            async with _maybe_limit(None if limits is None else limits.api_semaphore):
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
        geo = observation.geo
    except Exception as exc:
        raise FetchPipelineError("normalize", "Failed to normalize metadata.") from exc

    asset_resolution = resolve_listing_asset_source(raw_payload, listing_id)
    image: DownloadedImageAsset | None = existing_image
    asset_status = asset_resolution.status
    if asset_resolution.kind == AssetSourceKind.ORIGINAL_ASSET and (
        force or image is None
    ):
        try:
            source = asset_resolution.source
            assert source is not None
            async with _maybe_limit(None if limits is None else limits.image_semaphore):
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
                            progress=progress,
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
                            progress=progress,
                        )
        except Exception as exc:
            failure = _sanitize_error("image", exc)
            try:
                with session_factory.begin() as session:
                    upsert_listing(
                        session,
                        ListingWrite(
                            metadata=metadata,
                            geo=geo,
                            image=None,
                            raw_snapshot_path=raw_snapshot.listing_json
                            if raw_snapshot.listing_json.exists()
                            else existing_snapshot_path,
                            fetched_at=datetime.now(UTC),
                            metadata_fetched_at=metadata_fetched_at,
                            image_downloaded_at=None,
                            status="failed",
                            last_error=failure,
                        ),
                    )
            except Exception:
                pass
            raise FetchPipelineError("image", failure) from exc

    persisted = False
    if asset_resolution.kind == AssetSourceKind.ORIGINAL_ASSET:
        status = "complete"
    elif asset_status in {
        AssetClassification.METADATA_ONLY.value,
        AssetClassification.COG.value,
        AssetClassification.TILE_LAYER.value,
        AssetClassification.WMS.value,
        AssetClassification.WMTS.value,
        AssetClassification.EXTERNAL_TILE_LAYER.value,
        AssetClassification.NO_ORIGINAL_ASSET.value,
        AssetClassification.UNKNOWN.value,
    }:
        status = AssetClassification.METADATA_ONLY.value
    else:
        status = asset_status
    try:
        write = ListingWrite(
            metadata=metadata,
            geo=geo,
            image=image,
            raw_snapshot_path=raw_snapshot.listing_json
            if raw_snapshot.listing_json.exists()
            else existing_snapshot_path,
            fetched_at=datetime.now(UTC),
            metadata_fetched_at=metadata_fetched_at,
            image_downloaded_at=datetime.now(UTC) if image is not None else None,
            status=status,
            last_error=None if status == "complete" else asset_status,
        )
        with session_factory.begin() as session:
            upsert_listing(session, write)
            persisted = True
    except FetchPipelineError:
        raise
    except Exception as exc:
        failure = _sanitize_error("persistence", exc)
        try:
            with session_factory.begin() as session:
                upsert_listing(
                    session,
                    ListingWrite(
                        metadata=metadata,
                        geo=geo,
                        image=image,
                        raw_snapshot_path=raw_snapshot.listing_json
                        if raw_snapshot.listing_json.exists()
                        else existing_snapshot_path,
                        fetched_at=datetime.now(UTC),
                        metadata_fetched_at=metadata_fetched_at,
                        image_downloaded_at=datetime.now(UTC)
                        if image is not None
                        else None,
                        status=status,
                        last_error=failure,
                    ),
                )
        except Exception:
            pass
        raise FetchPipelineError("persistence", failure) from exc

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
        asset_status=asset_status,
        acquisition_path=acquisition_path,
        raw_snapshot_path=str(raw_snapshot.listing_json),
        image_skipped=image is not None and image.status != "downloaded",
    )
