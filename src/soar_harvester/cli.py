from __future__ import annotations

import asyncio
import json
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any, cast

import click
import httpx
import typer
from rich.console import Group
from rich.live import Live
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    ProgressColumn,
    SpinnerColumn,
    TaskID,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.text import Text
from sqlalchemy import BigInteger, func, select
from sqlalchemy import cast as sa_cast

from soar_harvester.db import check_database, make_session_factory
from soar_harvester.db_models import (
    DiscoveryCatalog,
    DiscoveryEnumerationCheckpoint,
    Listing,
)
from soar_harvester.discovery import (
    DiscoveryCatalogEntry,
    fetch_discovery_page,
)
from soar_harvester.fetch_pipeline import (
    FetchPipelineError,
    FetchPipelineLimits,
    run_fetch_pipeline,
)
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
from soar_harvester.inspect_redact import redact_url
from soar_harvester.logging import configure_logging, get_logger
from soar_harvester.persistence import (
    DiscoveryCatalogWrite,
    DiscoveryEnumerationCheckpointWrite,
    ListingWrite,
    get_listing,
    upsert_discovery_catalog,
    upsert_discovery_enumeration_checkpoint,
    upsert_listing,
)
from soar_harvester.progress import (
    CatalogProgressState,
    ImageDownloadProgressState,
    ProgressReporter,
)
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


@dataclass(slots=True)
class _CliContext:
    verbose: bool
    no_progress: bool


@app.callback()
def main(
    ctx: typer.Context,
    verbose: bool = typer.Option(False, "--verbose"),
    no_progress: bool = typer.Option(False, "--no-progress"),
) -> None:
    settings = get_settings()
    configure_logging("debug" if verbose else settings.log_level)
    ctx.obj = _CliContext(verbose=verbose, no_progress=no_progress)


def _format_seconds(value: float | None) -> str:
    if value is None or value < 0:
        return "n/a"
    minutes, seconds = divmod(int(value + 0.5), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:d}:{seconds:02d}"


class _RateColumn(ProgressColumn):
    def render(self, task: Any) -> Text:
        rate = task.speed or 0.0
        return Text(f"{rate:.1f}/s" if rate else "0.0/s")


class _EtaColumn(ProgressColumn):
    def render(self, task: Any) -> Text:
        remaining = task.time_remaining
        if remaining is None:
            return Text("n/a")
        return Text(_format_seconds(float(remaining)))


class _CatalogProgressReporter(ProgressReporter):
    def __init__(self, *, total: int, live: bool) -> None:
        self._total = total
        self._live = live
        self._lock = Lock()
        self._started = time.monotonic()
        self._processed = 0
        self._completed = 0
        self._metadata_only = 0
        self._failed = 0
        self._skipped = 0
        self._active = 0
        self._catalog_progress = Progress(
            SpinnerColumn(),
            TextColumn("[bold]catalog[/bold]"),
            BarColumn(),
            TaskProgressColumn(),
            TextColumn("{task.fields[summary]}"),
            TimeElapsedColumn(),
            _RateColumn(),
            _EtaColumn(),
            expand=True,
            transient=True,
        )
        self._image_progress = Progress(
            SpinnerColumn(),
            TextColumn("{task.fields[label]}"),
            BarColumn(),
            DownloadColumn(),
            TaskProgressColumn(),
            TextColumn("{task.fields[speed]}"),
            TextColumn("{task.fields[elapsed]}"),
            TextColumn("{task.fields[eta]}"),
            expand=True,
            transient=True,
        )
        self._catalog_task: TaskID = self._catalog_progress.add_task(
            "catalog",
            total=total,
            completed=0,
            summary=self._summary_text(),
        )
        self._image_tasks: dict[str, TaskID] = {}
        self._image_started_at: dict[str, float] = {}
        self._live = live
        self._live_ctx = Live(self._render(), refresh_per_second=12) if live else None

    def __enter__(self) -> _CatalogProgressReporter:
        if self._live_ctx is not None:
            self._live_ctx.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._live_ctx is not None:
            self._live_ctx.__exit__(exc_type, exc, tb)

    def _summary_text(self) -> str:
        elapsed = time.monotonic() - self._started
        rate = self._processed / elapsed if elapsed > 0 else 0.0
        eta = None
        remaining = max(self._total - self._processed, 0)
        if rate > 0 and remaining > 0:
            eta = remaining / rate
        eta_text = _format_seconds(eta)
        return (
            f"{self._processed}/{self._total} "
            f"completed={self._completed} "
            f"metadata-only={self._metadata_only} "
            f"failed={self._failed} "
            f"skipped={self._skipped} "
            f"active={self._active} "
            f"elapsed={elapsed:.1f}s "
            f"rate={rate:.1f}/s "
            f"eta={eta_text}"
        )

    def _render(self) -> Group:
        return Group(
            Panel(self._catalog_progress, title="Catalog", border_style="cyan"),
            Panel(self._image_progress, title="Active Downloads", border_style="green"),
        )

    def _refresh(self) -> None:
        if self._live_ctx is not None:
            self._live_ctx.update(self._render(), refresh=True)

    def catalog_started(self, total: int) -> None:
        return None

    def catalog_updated(self, state: CatalogProgressState) -> None:
        with self._lock:
            self._processed = state.processed
            self._completed = state.completed
            self._metadata_only = state.metadata_only
            self._failed = state.failed
            self._skipped = state.skipped
            self._active = state.active
            self._catalog_progress.update(
                self._catalog_task,
                completed=state.processed,
                summary=self._summary_text(),
            )
            self._refresh()

    def catalog_finished(self, state: CatalogProgressState) -> None:
        self.catalog_updated(state)

    def image_started(self, state: ImageDownloadProgressState) -> None:
        with self._lock:
            task_id = self._image_progress.add_task(
                state.listing_id,
                total=state.total_bytes,
                label=f"{state.listing_id} {state.filename}",
                speed="0.0/s",
                elapsed="0.0s",
                eta="n/a",
            )
            self._image_tasks[state.listing_id] = task_id
            self._image_started_at[state.listing_id] = time.monotonic()
            self._refresh()

    def image_updated(self, state: ImageDownloadProgressState) -> None:
        with self._lock:
            task_id = self._image_tasks.get(state.listing_id)
            if task_id is None:
                return
            elapsed = self._elapsed_seconds(state.listing_id)
            self._image_progress.update(
                task_id,
                completed=state.downloaded_bytes,
                label=f"{state.listing_id} {state.filename}",
                speed=self._speed_text(state, elapsed),
                elapsed=_format_seconds(elapsed),
                eta=self._eta_text(state),
            )
            self._refresh()

    def image_finished(self, state: ImageDownloadProgressState) -> None:
        with self._lock:
            task_id = self._image_tasks.pop(state.listing_id, None)
            if task_id is None:
                return
            elapsed = self._elapsed_seconds(state.listing_id)
            self._image_progress.update(
                task_id,
                completed=state.downloaded_bytes,
                label=f"{state.listing_id} {state.filename} done",
                speed=self._speed_text(state, elapsed),
                elapsed=_format_seconds(elapsed),
                eta=_format_seconds(0.0),
            )
            self._image_progress.remove_task(task_id)
            self._image_started_at.pop(state.listing_id, None)
            self._refresh()

    def image_failed(self, state: ImageDownloadProgressState, message: str) -> None:
        with self._lock:
            task_id = self._image_tasks.pop(state.listing_id, None)
            if task_id is not None:
                self._image_progress.remove_task(task_id)
            self._image_started_at.pop(state.listing_id, None)
            self._refresh()

    def image_skipped(self, state: ImageDownloadProgressState) -> None:
        return None

    def _elapsed_seconds(self, listing_id: str) -> float:
        started_at = self._image_started_at.get(listing_id, self._started)
        return max(time.monotonic() - started_at, 0.001)

    def _speed_text(self, state: ImageDownloadProgressState, elapsed: float) -> str:
        speed = state.downloaded_bytes / elapsed
        return f"{speed:.1f} B/s"

    def _eta_text(self, state: ImageDownloadProgressState) -> str:
        if state.total_bytes is None or state.downloaded_bytes <= 0:
            return "n/a"
        elapsed = self._elapsed_seconds(state.listing_id)
        rate = state.downloaded_bytes / elapsed
        if rate <= 0:
            return "n/a"
        remaining = max((state.total_bytes - state.downloaded_bytes) / rate, 0)
        return _format_seconds(remaining)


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


def _is_listing_endpoint(url: str) -> bool:
    return "/v1/listings" in url or "/v1/platform/autocomplete" in url


def _api_base_url(base_url: str) -> str:
    return base_url.rstrip("/").replace("beta.soar.earth", "api-beta.soar.earth")


def _discovery_summary_from_raw(
    raw_item: dict[str, Any], next_cursor: str | int | None
) -> dict[str, Any] | None:
    summary: dict[str, Any] = {
        key: value
        for key, value in raw_item.items()
        if key in {"title", "label", "userName", "listingType", "seoTitle"}
        and isinstance(value, str)
    }
    if next_cursor is not None:
        summary["nextCursor"] = next_cursor
    return summary or None


def _next_offset(
    page_offset: int, page_size: int, next_cursor: str | int | None
) -> int:
    if isinstance(next_cursor, int):
        return next_cursor
    if isinstance(next_cursor, str) and next_cursor.isdigit():
        return int(next_cursor)
    return page_offset + page_size


@app.command("discovery-probe")
def discovery_probe() -> None:
    settings = get_settings()

    async def _probe() -> None:
        seen: dict[tuple[str, str], dict[str, Any]] = {}

        async def _handler(page: Any) -> dict[str, object]:
            async def _on_response(response: Any) -> None:
                request = response.request
                if request.resource_type not in {"fetch", "xhr"}:
                    return
                url = redact_url(response.url)
                if not _is_listing_endpoint(url):
                    return
                body: dict[str, Any] | None = None
                try:
                    body = await response.json()
                except Exception:
                    body = None
                if isinstance(body, dict):
                    seen[(request.method, url)] = {
                        "method": request.method,
                        "url": url,
                        "status": response.status,
                        "body": body,
                    }

            page.on("response", _on_response)
            await page.goto(
                f"{settings.soar_base_url.rstrip('/')}/discover",
                wait_until="domcontentloaded",
            )
            await page.wait_for_timeout(4000)
            try:
                await page.locator(
                    'input[placeholder="Search for Maps!"]'
                ).fill("wildfire")
                await page.wait_for_timeout(1500)
            except Exception:
                pass
            return {"seen": len(seen)}

        await with_persistent_context(settings, _handler)

        async with httpx.AsyncClient(
            base_url=_api_base_url(settings.soar_base_url),
            timeout=httpx.Timeout(20.0),
            follow_redirects=True,
        ) as client:
            catalog = await fetch_discovery_page(
                client,
                endpoint="/v1/listings?limit=5&offset=0&orderBy=CREATED&onlyMaps=false&minimized=true",
            )
            search = await fetch_discovery_page(
                client,
                endpoint="/v1/platform/autocomplete?text=wildfire&types=SEARCH&limit=10",
            )
            map_feed = await fetch_discovery_page(
                client,
                endpoint="/v1/listings?aoi=POLYGON+((180+90,+-180+90,+-180+-90,+180+-90,+180+90))&limit=25&offset=0",
            )

        typer.echo("frontend-used endpoints:")
        for method, url, body in sorted(
            (
                item["method"],
                item["url"],
                item["body"],
            )
            for item in seen.values()
        ):
                typer.echo(f"- {method} {url}")
                if "/v1/listings?" in url:
                    typer.echo("  pagination: offset-based")
                    typer.echo(f"  next_cursor: {body.get('nextCursor')!r}")
                    sample_ids = [
                        item.get("id")
                        for item in body.get("listings", [])
                        if isinstance(item, dict) and item.get("id") is not None
                    ][:5]
                    typer.echo(
                        "  sample_ids: "
                        f"{sample_ids}"
                    )
                elif "/v1/platform/autocomplete" in url:
                    typer.echo("  pagination: limit-only")
                    sample_ids = [
                        item.get("id")
                        for item in body.get("list", [])
                        if isinstance(item, dict) and item.get("id") is not None
                    ][:5]
                    typer.echo("  sample_ids: " f"{sample_ids}")

        typer.echo("direct-httpx probe:")
        for page in (catalog, search, map_feed):
            typer.echo(f"- {page.method} {page.endpoint}")
            typer.echo(
                "  sample_ids: "
                f"{[item.id for item in page.listings[:5] if item.id is not None]}"
            )
            typer.echo(f"  next_cursor: {page.next_cursor!r}")
            typer.echo(f"  count: {len(page.listings)}")

        if catalog.listings:
            typer.echo(
                "catalog sample ids: "
                + ", ".join(str(item.id) for item in catalog.listings[:5])
            )

    asyncio.run(_probe())


@app.command("discover")
def discover(
    limit: int | None = typer.Option(None, "--limit"),
    page_size: int = typer.Option(50, "--page-size"),
    resume: bool = typer.Option(False, "--resume"),
    restart: bool = typer.Option(False, "--restart"),
) -> None:
    settings = get_settings()
    session_factory = make_session_factory(settings.database_url)
    logger = get_logger(command="discover")

    async def _discover() -> dict[str, Any]:
        endpoint = "/v1/listings?orderBy=CREATED&onlyMaps=false&minimized=true"
        now = datetime.now(UTC)
        started_at = now
        last_progress_at = now
        pages_fetched = 0
        total_rows = 0
        new_count = 0
        existing_count = 0
        first_sampled_ids: list[str] = []
        last_sampled_ids: list[str] = []
        seen_ids: set[str] = set()
        seen_page_signatures: set[tuple[str, ...]] = set()
        stop_reason = "exhausted"
        offset = 0
        checkpoint_source = "soar-discovery-enumeration"

        started_monotonic = time.monotonic()

        def _elapsed() -> float:
            return time.monotonic() - started_monotonic

        with session_factory() as session:
            existing_checkpoint = session.execute(
                select(DiscoveryEnumerationCheckpoint).where(
                    DiscoveryEnumerationCheckpoint.source == checkpoint_source
                )
            ).scalar_one_or_none()
            if restart:
                if resume:
                    raise typer.BadParameter(
                        "--resume and --restart cannot be used together."
                    )
                offset = 0
                started_at = now
            elif existing_checkpoint is not None:
                if existing_checkpoint.page_size != page_size:
                    raise typer.BadParameter(
                        "Cannot resume discovery with a different page size; "
                        "rerun with --restart."
                    )
                if existing_checkpoint.completion_state == "completed":
                    catalog_total = session.execute(
                        select(func.count()).select_from(DiscoveryCatalog).where(
                            DiscoveryCatalog.source == "soar"
                        )
                    ).scalar_one()
                    return {
                        "pages_fetched": 0,
                        "total_rows": 0,
                        "catalog_total": catalog_total,
                        "new_ids": 0,
                        "existing_ids": 0,
                        "first_sampled_ids": [],
                        "last_sampled_ids": [],
                        "stop_reason": "already-completed",
                        "current_offset": existing_checkpoint.current_offset,
                        "elapsed_seconds": 0.0,
                    }
                offset = existing_checkpoint.current_offset
                started_at = existing_checkpoint.started_at
                last_progress_at = existing_checkpoint.last_progress_at
            elif resume:
                raise typer.BadParameter(
                    "No discovery checkpoint exists to resume from."
                )

        try:
            async with httpx.AsyncClient(
                base_url=_api_base_url(settings.soar_base_url),
                timeout=httpx.Timeout(20.0),
                follow_redirects=True,
            ) as client:
                while True:
                    if limit is not None and len(seen_ids) >= limit:
                        stop_reason = "limit-reached"
                        break

                    effective_limit = page_size
                    if limit is not None:
                        effective_limit = min(
                            effective_limit, limit - len(seen_ids)
                        )
                        if effective_limit < 1:
                            stop_reason = "limit-reached"
                            break

                    page_endpoint = (
                        f"{endpoint}&limit={effective_limit}&offset={offset}"
                        if "?" in endpoint
                        else f"{endpoint}?limit={effective_limit}&offset={offset}"
                    )
                    page = await fetch_discovery_page(
                        client, endpoint=page_endpoint
                    )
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

                    page_entries: list[DiscoveryCatalogEntry] = []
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
                        raw_item = next(
                            raw
                            for raw in page.raw_payload.get("listings", [])
                            if isinstance(raw, dict)
                            and str(raw.get("id")) == source_id
                        )
                        page_entries.append(
                            DiscoveryCatalogEntry(
                                source_id=source_id,
                                discovered_at=now,
                                last_seen_at=now,
                                discovery_source="frontend-feed",
                                summary=_discovery_summary_from_raw(
                                    raw_item, page.next_cursor
                                ),
                            )
                        )
                        if limit is not None and len(seen_ids) >= limit:
                            stop_reason = "limit-reached"
                            break

                    if page_new_ids == 0:
                        stop_reason = "no-new-ids"
                        break

                    with session_factory.begin() as session:
                        for entry in page_entries:
                            existing = (
                                session.execute(
                                    select(DiscoveryCatalog.id).where(
                                        DiscoveryCatalog.source == "soar",
                                        DiscoveryCatalog.source_id
                                        == entry.source_id,
                                    )
                                ).first()
                                is not None
                            )
                            if existing:
                                existing_count += 1
                            else:
                                new_count += 1
                            upsert_discovery_catalog(
                                session,
                                DiscoveryCatalogWrite(
                                    source_id=entry.source_id,
                                    discovered_at=entry.discovered_at,
                                    last_seen_at=entry.last_seen_at,
                                    discovery_source=entry.discovery_source,
                                    summary=entry.summary,
                                ),
                            )
                        offset = _next_offset(offset, page_size, page.next_cursor)
                        last_progress_at = datetime.now(UTC)
                        upsert_discovery_enumeration_checkpoint(
                            session,
                            DiscoveryEnumerationCheckpointWrite(
                                source=checkpoint_source,
                                current_offset=offset,
                                page_size=page_size,
                                started_at=started_at,
                                last_progress_at=last_progress_at,
                                completion_state="running",
                            ),
                        )
                    total_rows += len(page_entries)

                    if page.next_cursor is None or len(page.listings) < effective_limit:
                        stop_reason = "pagination-exhausted"
                        break
        except KeyboardInterrupt:
            with session_factory.begin() as session:
                upsert_discovery_enumeration_checkpoint(
                    session,
                    DiscoveryEnumerationCheckpointWrite(
                        source=checkpoint_source,
                        current_offset=offset,
                        page_size=page_size,
                        started_at=started_at,
                        last_progress_at=last_progress_at,
                        completion_state="interrupted",
                    ),
                )
            raise

        if stop_reason == "pagination-exhausted":
            with session_factory.begin() as session:
                upsert_discovery_enumeration_checkpoint(
                    session,
                    DiscoveryEnumerationCheckpointWrite(
                        source=checkpoint_source,
                        current_offset=offset,
                        page_size=page_size,
                        started_at=started_at,
                        last_progress_at=datetime.now(UTC),
                        completion_state="completed",
                    ),
                )

        catalog_total = 0
        with session_factory() as session:
            catalog_total = session.execute(
                select(func.count()).select_from(DiscoveryCatalog).where(
                    DiscoveryCatalog.source == "soar"
                )
            ).scalar_one()

        return {
            "pages_fetched": pages_fetched,
            "total_rows": total_rows,
            "catalog_total": catalog_total,
            "new_ids": new_count,
            "existing_ids": existing_count,
            "first_sampled_ids": first_sampled_ids,
            "last_sampled_ids": last_sampled_ids,
            "stop_reason": stop_reason,
            "current_offset": offset,
            "elapsed_seconds": _elapsed(),
        }

    logger.info("starting_discover", resume=resume, restart=restart)
    try:
        output = asyncio.run(_discover())
    except typer.BadParameter as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from None
    except KeyboardInterrupt:
        typer.echo("discovery interrupted; checkpoint preserved", err=True)
        raise typer.Exit(code=130) from None
        typer.echo(f"offset: {output['current_offset']}")
        typer.echo(f"pages fetched this run: {output['pages_fetched']}")
        typer.echo(f"total catalog rows: {output['catalog_total']}")
        typer.echo(f"new IDs: {output['new_ids']}")
        typer.echo(f"existing IDs: {output['existing_ids']}")
        typer.echo(f"elapsed: {output['elapsed_seconds']:.1f}s")
        typer.echo(f"stop reason: {output['stop_reason']}")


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


def _dedupe_batch_inputs(values: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        candidate = value.strip()
        if not candidate:
            continue
        listing_id = normalize_listing_id(candidate)
        if listing_id in seen:
            continue
        seen.add(listing_id)
        ordered.append(listing_id)
    return ordered


def _read_batch_ids(path: Path) -> list[str]:
    return _dedupe_batch_inputs(path.read_text(encoding="utf-8").splitlines())


def _catalog_listing_ids(
    session_factory: Any,
    *,
    failed_only: bool,
    recheck_terminal: bool,
) -> list[str]:
    with session_factory() as session:
        rows = session.execute(
            select(DiscoveryCatalog.source_id, Listing.status)
            .select_from(DiscoveryCatalog)
            .outerjoin(
                Listing,
                (Listing.source == "soar")
                & (Listing.source_id == DiscoveryCatalog.source_id),
            )
            .where(DiscoveryCatalog.source == "soar")
            .order_by(
            sa_cast(DiscoveryCatalog.source_id, BigInteger),
                DiscoveryCatalog.source_id,
            )
        ).all()
    selected: list[str] = []
    for source_id, status in rows:
        if failed_only:
            if status != "failed":
                continue
        elif status == "complete":
            continue
        elif not recheck_terminal and status in {
            "metadata_only",
            "unsupported_asset_type",
            "inaccessible",
            "wms",
        }:
            continue
        selected.append(str(source_id))
    return selected


def _batch_progress_line(
    *,
    total: int,
    completed: int,
    skipped: int,
    metadata_only: int,
    failed: int,
    active: int,
    started_monotonic: float,
) -> str:
    elapsed = time.monotonic() - started_monotonic
    return (
        f"total={total} completed={completed} skipped={skipped} "
        f"metadata-only={metadata_only} "
        f"failed={failed} active={active} elapsed={elapsed:.1f}s"
    )


def _make_progress_reporter(
    total: int, ctx: _CliContext | None
) -> ProgressReporter | None:
    if ctx is None or ctx.no_progress or not sys.stdout.isatty():
        return None
    return _CatalogProgressReporter(total=total, live=True)


def _run_batch_fetch(
    *,
    settings: Any,
    listing_ids: list[str],
    force: bool,
    concurrency: int,
    image_concurrency: int,
    progress: ProgressReporter | None = None,
) -> dict[str, Any]:
    started = time.monotonic()
    api_limit = asyncio.Semaphore(concurrency)
    image_limit = asyncio.Semaphore(image_concurrency)
    completed = 0
    skipped = 0
    metadata_only = 0
    failed = 0
    results: list[dict[str, Any]] = []
    failed_items: list[dict[str, str]] = []

    async def _worker(listing_id: str) -> dict[str, Any]:
        try:
            result = await run_fetch_pipeline(
                settings=settings,
                value=listing_id,
                force=force,
                limits=FetchPipelineLimits(
                    api_semaphore=api_limit,
                    image_semaphore=image_limit,
                ),
                progress=progress,
            )
            return {"listing_id": listing_id, "result": result}
        except FetchPipelineError as exc:
            return {"listing_id": listing_id, "error": f"{exc.stage}: {exc}"}
        except Exception as exc:
            return {
                "listing_id": listing_id,
                "error": f"fetch: {type(exc).__name__}",
            }

    async def _run() -> dict[str, Any]:
        nonlocal completed, skipped, metadata_only, failed
        queue = list(listing_ids)
        in_flight: set[asyncio.Task[dict[str, Any]]] = set()
        first_interrupt = False

        def _spawn() -> None:
            while queue and len(in_flight) < concurrency and not first_interrupt:
                in_flight.add(asyncio.create_task(_worker(queue.pop(0))))

        _spawn()
        try:
            while in_flight:
                done, pending = await asyncio.wait(
                    in_flight, return_when=asyncio.FIRST_COMPLETED
                )
                in_flight = set(pending)
                for task in done:
                    payload = task.result()
                    if "error" in payload:
                        failed += 1
                        failed_items.append(
                            {
                                "listing_id": payload["listing_id"],
                                "error": payload["error"],
                            }
                        )
                        continue
                    result = payload["result"]
                    if result.asset_status != "downloadable":
                        metadata_only += 1
                    elif result.download_status == "existing" and result.persisted:
                        skipped += 1
                    else:
                        completed += 1
                    if progress is not None:
                        progress.catalog_updated(
                            CatalogProgressState(
                                total=len(listing_ids),
                                processed=completed + skipped + metadata_only + failed,
                                completed=completed,
                                metadata_only=metadata_only,
                                failed=failed,
                                skipped=skipped,
                                active=len(in_flight),
                                elapsed_seconds=time.monotonic() - started,
                                rate_per_second=(
                                    (completed + skipped + metadata_only + failed)
                                    / max(time.monotonic() - started, 0.001)
                                ),
                                eta_seconds=None,
                            )
                        )
                    results.append(
                        {
                            "listing_id": result.listing_id,
                            "download_status": result.download_status,
                            "asset_status": result.asset_status,
                            "acquisition_path": result.acquisition_path,
                        }
                    )
                _spawn()
        except KeyboardInterrupt:
            first_interrupt = True
            for task in in_flight:
                task.cancel()
            raise
        return {
            "total": len(listing_ids),
            "completed": completed,
            "skipped": skipped,
            "metadata_only": metadata_only,
            "failed": failed,
            "results": results,
            "failed_items": failed_items,
            "elapsed_seconds": time.monotonic() - started,
        }

    return asyncio.run(_run())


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


@app.command("fetch-many")
def fetch_many(
    values_path: Path,
    limit: int | None = typer.Option(None, "--limit"),
    concurrency: int = typer.Option(2, "--concurrency"),
    image_concurrency: int | None = typer.Option(None, "--image-concurrency"),
    force: bool = typer.Option(False, "--force"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    settings = get_settings()
    logger = get_logger(command="fetch-many")
    listing_ids = _read_batch_ids(values_path)
    if limit is not None:
        listing_ids = listing_ids[:limit]
    if not listing_ids:
        typer.echo("No listing IDs selected.", err=True)
        raise typer.Exit(code=1)
    effective_image_concurrency = image_concurrency or max(1, min(concurrency, 2))
    logger.info(
        "starting_fetch_many",
        listing_count=len(listing_ids),
        concurrency=concurrency,
        image_concurrency=effective_image_concurrency,
        force=force,
    )
    try:
        cli_ctx = click.get_current_context().obj
        reporter = _make_progress_reporter(len(listing_ids), cli_ctx)
        if reporter is None:
            output = _run_batch_fetch(
                settings=settings,
                listing_ids=listing_ids,
                force=force,
                concurrency=concurrency,
                image_concurrency=effective_image_concurrency,
                progress=None,
            )
        else:
            with cast(Any, reporter):
                output = _run_batch_fetch(
                    settings=settings,
                    listing_ids=listing_ids,
                    force=force,
                    concurrency=concurrency,
                    image_concurrency=effective_image_concurrency,
                    progress=reporter,
                )
    except KeyboardInterrupt:
        typer.echo("batch interrupted; completed listings were preserved", err=True)
        raise typer.Exit(code=130) from None
    if json_output:
        typer.echo(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))
        return
    typer.echo(f"total selected: {output['total']}")
    typer.echo(f"completed: {output['completed']}")
    typer.echo(f"skipped: {output['skipped']}")
    typer.echo(f"metadata-only: {output['metadata_only']}")
    typer.echo(f"failed: {output['failed']}")
    typer.echo(f"elapsed: {output['elapsed_seconds']:.1f}s")
    if output["failed_items"]:
        typer.echo("failed listings:")
        for item in output["failed_items"]:
            typer.echo(f"- {item['listing_id']}: {item['error']}")


@app.command("fetch-catalog")
def fetch_catalog(
    limit: int | None = typer.Option(None, "--limit"),
    concurrency: int = typer.Option(2, "--concurrency"),
    image_concurrency: int | None = typer.Option(None, "--image-concurrency"),
    force: bool = typer.Option(False, "--force"),
    failed_only: bool = typer.Option(False, "--failed-only"),
    recheck_terminal: bool = typer.Option(False, "--recheck-terminal"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    settings = get_settings()
    logger = get_logger(command="fetch-catalog")
    session_factory = make_session_factory(settings.database_url)
    listing_ids = _catalog_listing_ids(
        session_factory,
        failed_only=failed_only,
        recheck_terminal=recheck_terminal,
    )
    if limit is not None:
        listing_ids = listing_ids[:limit]
    if not listing_ids:
        typer.echo("No catalog listings selected.", err=True)
        raise typer.Exit(code=1)
    effective_image_concurrency = image_concurrency or max(1, min(concurrency, 2))
    logger.info(
        "starting_fetch_catalog",
        listing_count=len(listing_ids),
        concurrency=concurrency,
        image_concurrency=effective_image_concurrency,
        force=force,
        failed_only=failed_only,
        recheck_terminal=recheck_terminal,
    )
    try:
        cli_ctx = click.get_current_context().obj
        reporter = _make_progress_reporter(len(listing_ids), cli_ctx)
        if reporter is None:
            output = _run_batch_fetch(
                settings=settings,
                listing_ids=listing_ids,
                force=force,
                concurrency=concurrency,
                image_concurrency=effective_image_concurrency,
                progress=None,
            )
        else:
            with cast(Any, reporter):
                output = _run_batch_fetch(
                    settings=settings,
                    listing_ids=listing_ids,
                    force=force,
                    concurrency=concurrency,
                    image_concurrency=effective_image_concurrency,
                    progress=reporter,
                )
    except KeyboardInterrupt:
        typer.echo("batch interrupted; completed listings were preserved", err=True)
        raise typer.Exit(code=130) from None
    if json_output:
        typer.echo(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))
        return
    typer.echo(f"total selected: {output['total']}")
    typer.echo(f"completed: {output['completed']}")
    typer.echo(f"skipped: {output['skipped']}")
    typer.echo(f"failed: {output['failed']}")
    typer.echo(f"elapsed: {output['elapsed_seconds']:.1f}s")
    if output["failed_items"]:
        typer.echo("failed listings:")
        for item in output["failed_items"]:
            typer.echo(f"- {item['listing_id']}: {item['error']}")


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


@app.command("repair-asset-paths")
def repair_asset_paths(
    limit: int | None = typer.Option(None, "--limit"),
) -> None:
    settings = get_settings()
    session_factory = make_session_factory(settings.database_url)
    repaired = 0
    cleared = 0
    with session_factory.begin() as session:
        rows = session.execute(
            select(Listing).where(Listing.source == "soar")
        ).scalars().all()
        for row in rows:
            if limit is not None and repaired + cleared >= limit:
                break
            image_path = row.image_path
            if not image_path or not image_path.endswith(".part"):
                continue
            listing_id = str(row.source_id)
            inspected = inspect_downloaded_image(settings.data_dir, listing_id)
            if inspected is not None and inspected.path.exists():
                row.image_path = str(inspected.path)
                row.image_mime = inspected.mime_type
                row.image_width = inspected.width
                row.image_height = inspected.height
                row.image_size_bytes = inspected.bytes_written
                row.image_sha256 = inspected.sha256
                repaired += 1
            else:
                row.image_path = None
                row.image_mime = None
                row.image_width = None
                row.image_height = None
                row.image_size_bytes = None
                row.image_sha256 = None
                cleared += 1
    typer.echo(f"repaired: {repaired}")
    typer.echo(f"cleared: {cleared}")
