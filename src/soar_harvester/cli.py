from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import typer

from soar_harvester.db import check_database, make_session_factory
from soar_harvester.fetch_pipeline import FetchPipelineError, run_fetch_pipeline
from soar_harvester.image_downloader import (
    AssetSource,
    ImageDownloadAuthError,
    ImageDownloadError,
    download_original_image,
    inspect_downloaded_image,
    resolve_original_asset_source,
)
from soar_harvester.inspect_browser import capture_response, with_persistent_context
from soar_harvester.inspect_models import NormalizedGeoModel, NormalizedListingMetadata
from soar_harvester.inspect_normalize import normalize_listing_id
from soar_harvester.inspect_parse import (
    observation_to_json,
    parse_listing_observation,
    parse_listing_payload,
)
from soar_harvester.logging import configure_logging, get_logger
from soar_harvester.persistence import ListingWrite, get_listing, upsert_listing
from soar_harvester.raw_snapshot import (
    listing_snapshot_paths,
    load_raw_snapshot,
    save_raw_snapshot,
)
from soar_harvester.settings import get_settings
from soar_harvester.soar_client import (
    SoarClient,
    SoarClientError,
    SoarListingAuthError,
    SoarListingNotFoundError,
    SoarListingResponseError,
    SoarListingTimeoutError,
)

app = typer.Typer(help="Soar Atlas harvester utilities.")


@app.callback()
def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)


@app.command("db-check")
def db_check() -> None:
    settings = get_settings()
    logger = get_logger(command="db-check")
    ok, details = check_database(settings.database_url)
    if ok:
        logger.info("database_check_ok", details=details)
        typer.echo("database ok")
        return
    raise typer.Exit(code=1)


@app.command("login")
def login() -> None:
    settings = get_settings()
    logger = get_logger(command="login")

    async def _login() -> None:
        async def _handler(page: Any) -> None:
            await page.goto(settings.soar_base_url, wait_until="networkidle")
            profile_dir = Path(settings.playwright_profile_dir).resolve()
            typer.echo(f"Browser session ready in {profile_dir}")
            typer.echo(
                "Complete login in the browser, then press Enter here to finish."
            )
            input()

        await with_persistent_context(settings, _handler)

    logger.info("starting_login_flow")
    asyncio.run(_login())


def _inspect_listing(
    *,
    settings: Any,
    listing_id: str,
    save_raw: bool,
) -> dict[str, Any]:
    async def _inspect() -> dict[str, Any]:
        async def _inspect_with_browser() -> dict[str, Any]:
            responses: list[dict[str, Any]] = []

            async def _handler(page: Any) -> dict[str, object]:
                async def _on_response(response: Any) -> None:
                    captured = await capture_response(response)
                    responses.append(
                        {
                            "url": captured.url,
                            "status": captured.status,
                            "headers": captured.headers,
                            "json": captured.json,
                            "content_type": captured.content_type,
                        }
                    )

                page.on("response", _on_response)
                target_url = f"{settings.soar_base_url.rstrip('/')}/maps/{listing_id}"
                await page.goto(target_url, wait_until="domcontentloaded")
                await page.wait_for_event(
                    "response",
                    predicate=lambda response: (
                        f"/v1/listings/{listing_id}" in response.url
                        and response.request.resource_type in {"fetch", "xhr"}
                    ),
                    timeout=30000,
                )
                observation = parse_listing_observation(
                    listing_id=listing_id,
                    responses=responses,
                    dom_html=await page.content(),
                    runtime=await page.evaluate(
                        """() => ({
                            canonical_url:
                                document.querySelector('link[rel="canonical"]')?.href
                                ?? null,
                            title: document.title || null,
                            description:
                                document.querySelector('meta[name="description"]')?.content
                                ?? null,
                            leaflet:
                                window.__LEAFLET_STATE__ ??
                                window.__leaflet_state__ ??
                                null,
                        })"""
                    ),
                )
                output = observation_to_json(observation)
                output["path"] = "browser"
                return output

            return await with_persistent_context(settings, _handler)

        try:
            async with SoarClient(settings.soar_base_url) as client:
                result = await client.fetch_listing(listing_id)
        except SoarListingNotFoundError:
            raise
        except (
            SoarListingAuthError,
            SoarListingTimeoutError,
            SoarListingResponseError,
            SoarClientError,
            httpx.HTTPError,
        ):
            return await _inspect_with_browser()

        if save_raw:
            save_raw_snapshot(
                data_dir=settings.data_dir,
                listing_id=listing_id,
                payload=result.raw_payload,
                source_url=f"{settings.soar_base_url.rstrip('/')}/v1/listings/{listing_id}",
                acquisition_path="api",
            )

        output = observation_to_json(result.observation)
        output["path"] = result.source
        return output

    return asyncio.run(_inspect())


@app.command("inspect")
def inspect(
    value: str,
    json_output: bool = typer.Option(False, "--json"),
    save_raw: bool = typer.Option(False, "--save-raw"),
) -> None:
    settings = get_settings()
    logger = get_logger(command="inspect")
    listing_id = normalize_listing_id(value)
    logger.info("starting_inspect", listing_id=listing_id)
    observation = _inspect_listing(
        settings=settings,
        listing_id=listing_id,
        save_raw=save_raw,
    )
    if json_output:
        typer.echo(
            json.dumps(observation, ensure_ascii=False, indent=2, sort_keys=True)
        )
        return
        typer.echo(f"path: {observation.get('path')}")
    metadata = observation["metadata"]
    typer.echo(f"listing id: {metadata['listing_id']}")
    for key in (
        "canonical_url",
        "title",
        "description",
        "uploader_name",
        "uploader_id",
        "tags",
        "imagery_date",
        "published_at",
        "uploaded_at",
    ):
        typer.echo(f"{key}: {metadata.get(key)}")
    geo = observation.get("geo")
    if geo is None:
        typer.echo("geo: None")
        return
    typer.echo(f"geo_source: {geo.get('geo_source')}")
    typer.echo(f"geo_confidence: {geo.get('geo_confidence')}")
    typer.echo(f"geo_center: {geo.get('center')}")
    typer.echo(f"geo_bounds: {geo.get('bounds')}")
    typer.echo(f"geo_footprint: {geo.get('footprint')}")


@app.command("inspect-raw")
def inspect_raw(value: str, json_output: bool = typer.Option(False, "--json")) -> None:
    settings = get_settings()
    logger = get_logger(command="inspect-raw")
    listing_id = normalize_listing_id(value)
    logger.info("starting_inspect_raw", listing_id=listing_id)
    payload = load_raw_snapshot(settings.data_dir, listing_id)
    observation = parse_listing_payload(
        listing_id=listing_id,
        payload=payload,
        source="api/network",
    )
    output = observation_to_json(observation)
    output["path"] = "raw-snapshot"
    if json_output:
        typer.echo(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))
        return
    typer.echo(f"path: {output.get('path')}")
    metadata = output["metadata"]
    typer.echo(f"listing id: {metadata['listing_id']}")


@app.command("persist")
def persist(value: str, json_output: bool = typer.Option(False, "--json")) -> None:
    settings = get_settings()
    listing_id = normalize_listing_id(value)
    observation = _inspect_listing(
        settings=settings,
        listing_id=listing_id,
        save_raw=True,
    )
    snapshot = listing_snapshot_paths(settings.data_dir, listing_id).listing_json
    write = ListingWrite(
        metadata=NormalizedListingMetadata.model_validate(observation["metadata"]),
        geo=(
            None
            if observation.get("geo") is None
            else NormalizedGeoModel.model_validate(observation["geo"])
        ),
        image=inspect_downloaded_image(settings.data_dir, listing_id),
        raw_snapshot_path=snapshot if snapshot.exists() else None,
        fetched_at=datetime.now(UTC),
    )
    session_factory = make_session_factory(settings.database_url)
    with session_factory.begin() as session:
        listing = upsert_listing(session, write)
        result = {
            "source": listing.source,
            "source_id": listing.source_id,
            "status": listing.status,
        }
    if json_output:
        typer.echo(json.dumps(result, sort_keys=True))
        return
    typer.echo(f"persisted: {result['source']}/{result['source_id']}")
    typer.echo(f"status: {result['status']}")


@app.command("show")
def show(value: str, json_output: bool = typer.Option(False, "--json")) -> None:
    settings = get_settings()
    listing_id = normalize_listing_id(value)
    session_factory = make_session_factory(settings.database_url)
    with session_factory() as session:
        result = get_listing(session, listing_id)
    if result is None:
        typer.echo(f"Listing {listing_id} is not persisted.", err=True)
        raise typer.Exit(code=1)
    if json_output:
        typer.echo(
            json.dumps(
                result,
                default=str,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        )
        return
    typer.echo(f"listing id: {result['source_id']}")
    typer.echo(f"title: {result['title']}")
    typer.echo(f"status: {result['status']}")
    typer.echo(f"image_path: {result['image_path']}")


async def _browser_cookie_provider(settings: Any) -> dict[str, str]:
    async def _handler(page: Any) -> dict[str, str]:
        await page.goto(settings.soar_base_url, wait_until="networkidle")
        cookies = await page.context.cookies()
        return {cookie["name"]: cookie["value"] for cookie in cookies}

    return await with_persistent_context(settings, _handler)


@app.command("download")
def download(value: str, force: bool = typer.Option(False, "--force")) -> None:
    settings = get_settings()
    logger = get_logger(command="download")
    listing_id = normalize_listing_id(value)
    logger.info("starting_download", listing_id=listing_id)

    async def _download() -> dict[str, Any]:
        source: AssetSource
        try:
            async with SoarClient(settings.soar_base_url) as client:
                listing = await client.fetch_listing(listing_id)
            source = resolve_original_asset_source(listing.raw_payload, listing_id)
        except (
            SoarListingNotFoundError,
            SoarListingTimeoutError,
            SoarListingResponseError,
            SoarClientError,
            httpx.HTTPError,
        ):
            source = resolve_original_asset_source({}, listing_id)

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
        ) as http_client:
            try:
                asset = await download_original_image(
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

                asset = await download_original_image(
                    settings=settings,
                    listing_id=listing_id,
                    asset_source=source,
                    client=http_client,
                    force=force,
                    cookie_provider=_cookies,
                )
            except ImageDownloadError:
                raise
        return {
            "listing_id": asset.listing_id,
            "path": str(asset.path),
            "mime": asset.mime_type,
            "width": asset.width,
            "height": asset.height,
            "bytes": asset.bytes_written,
            "sha256": asset.sha256,
            "status": asset.status,
        }

    result = asyncio.run(_download())
    typer.echo(f"listing id: {result['listing_id']}")
    typer.echo(f"status: {result['status']}")
    typer.echo(f"path: {result['path']}")
    typer.echo(f"mime: {result['mime']}")
    if result["width"] is not None and result["height"] is not None:
        typer.echo(f"dimensions: {result['width']}x{result['height']}")
    typer.echo(f"bytes: {result['bytes']}")
    typer.echo(f"sha256: {result['sha256']}")


@app.command("fetch")
def fetch(
    value: str,
    force: bool = typer.Option(False, "--force"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    settings = get_settings()
    logger = get_logger(command="fetch")
    listing_id = normalize_listing_id(value)
    logger.info("starting_fetch", listing_id=listing_id, force=force)

    try:
        result = asyncio.run(
            run_fetch_pipeline(settings=settings, value=listing_id, force=force)
        )
    except FetchPipelineError as exc:
        logger.error("fetch_failed", listing_id=listing_id, stage=exc.stage)
        typer.echo(f"{exc.stage}: {exc}", err=True)
        raise typer.Exit(code=1) from None

    output: dict[str, str | int | None] = {
        "listing_id": result.listing_id,
        "title": result.title,
        "geo_summary": result.geo_summary,
        "image_path": result.image_path,
        "image_dimensions": result.image_dimensions,
        "image_bytes": result.image_bytes,
        "sha256": result.sha256,
        "persisted_status": "persisted" if result.persisted else "not-persisted",
        "download_status": result.download_status,
        "acquisition_path": result.acquisition_path,
    }
    if json_output:
        typer.echo(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))
        return
    for key, item in output.items():
        typer.echo(f"{key}: {item}")


@app.command("retry")
def retry(
    value: str,
    force: bool = typer.Option(False, "--force"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    settings = get_settings()
    logger = get_logger(command="retry")
    listing_id = normalize_listing_id(value)
    logger.info("starting_retry", listing_id=listing_id, force=force)

    try:
        result = asyncio.run(
            run_fetch_pipeline(settings=settings, value=listing_id, force=force)
        )
    except FetchPipelineError as exc:
        logger.error("retry_failed", listing_id=listing_id, stage=exc.stage)
        typer.echo(f"{exc.stage}: {exc}", err=True)
        raise typer.Exit(code=1) from None

    output: dict[str, str | int | None] = {
        "listing_id": result.listing_id,
        "title": result.title,
        "geo_summary": result.geo_summary,
        "image_path": result.image_path,
        "image_dimensions": result.image_dimensions,
        "image_bytes": result.image_bytes,
        "sha256": result.sha256,
        "persisted_status": "persisted" if result.persisted else "not-persisted",
        "download_status": result.download_status,
        "acquisition_path": result.acquisition_path,
    }
    if json_output:
        typer.echo(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))
        return
    for key, item in output.items():
        typer.echo(f"{key}: {item}")
