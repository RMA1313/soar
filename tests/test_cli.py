from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any

import pytest
from typer.testing import CliRunner

from soar_harvester.cli import _catalog_listing_ids, app
from soar_harvester.discovery import DiscoveryPage


@dataclass
class _FakeSettings:
    soar_base_url: str = "https://beta.soar.earth"
    database_url: str = "postgresql+psycopg://example"
    log_level: str = "INFO"


@dataclass
class _FakeCheckpoint:
    source: str
    current_offset: int
    page_size: int
    started_at: Any
    last_progress_at: Any
    completion_state: str


class _FakeResult:
    def __init__(self, value: Any = None) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value

    def scalar_one(self) -> Any:
        return self._value

    def first(self) -> tuple[int] | None:
        return self._value


class _FakeSession:
    def __init__(self, checkpoint: _FakeCheckpoint | None = None) -> None:
        self.checkpoint = checkpoint
        self.catalog_source_ids: list[str] = []

    def execute(self, statement: Any) -> _FakeResult:
        text = str(statement)
        if "discovery_enumeration_checkpoint" in text and "count" not in text:
            return _FakeResult(self.checkpoint)
        if "count" in text and "discovery_catalog" in text:
            return _FakeResult(len(self.catalog_source_ids))
        if "discovery_catalog" in text:
            return _FakeResult((1,) if self.catalog_source_ids else None)
        return _FakeResult(None)


class _CatalogSession:
    def __init__(self, rows: list[tuple[str, str | None]]) -> None:
        self.rows = rows

    def execute(self, statement: Any) -> Any:
        class _Result:
            def __init__(self, rows: list[tuple[str, str | None]]) -> None:
                self._rows = rows

            def all(self) -> list[tuple[str, str | None]]:
                return self._rows

        return _Result(self.rows)


class _FakeSessionFactory:
    def __init__(self, checkpoint: _FakeCheckpoint | None = None) -> None:
        self.session = _FakeSession(checkpoint)

    def __call__(self) -> Any:
        return nullcontext(self.session)

    def begin(self) -> Any:
        return nullcontext(self.session)


class _FakeAsyncClient:
    def __init__(self, pages: dict[str, DiscoveryPage]) -> None:
        self.pages = pages
        self.requested: list[str] = []

    async def __aenter__(self) -> _FakeAsyncClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


@dataclass
class _BatchResult:
    listing_id: str
    title: str | None = None
    geo_summary: str = "none"
    image_path: str | None = None
    image_dimensions: str | None = None
    image_bytes: int | None = None
    sha256: str | None = None
    persisted: bool = True
    download_status: str = "downloaded"
    asset_status: str = "downloadable"
    acquisition_path: str = "api"
    raw_snapshot_path: str | None = None
    image_skipped: bool = False


def _page(endpoint: str, ids: list[int], next_cursor: int | None) -> DiscoveryPage:
    from soar_harvester.discovery import DiscoveryListingSummary

    listings = [
        DiscoveryListingSummary(id=item_id, title=f"Item {item_id}")
        for item_id in ids
    ]
    return DiscoveryPage(
        endpoint=endpoint,
        method="GET",
        listings=listings,
        next_cursor=next_cursor,
        location_hints=[],
        raw_payload={
            "listings": [
                {"id": item_id, "title": f"Item {item_id}"} for item_id in ids
            ],
            "nextCursor": next_cursor,
        },
    )


@pytest.fixture()
def fake_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("soar_harvester.cli.get_settings", lambda: _FakeSettings())


def _patch_discover(
    monkeypatch: pytest.MonkeyPatch,
    *,
    checkpoint: _FakeCheckpoint | None,
    pages: list[DiscoveryPage],
) -> tuple[_FakeSessionFactory, list[str]]:
    factory = _FakeSessionFactory(checkpoint)
    requests: list[str] = []

    async def _fetch(_client: Any, *, endpoint: str) -> DiscoveryPage:
        requests.append(endpoint)
        return pages[len(requests) - 1]

    async_client = _FakeAsyncClient({})
    monkeypatch.setattr("soar_harvester.cli.make_session_factory", lambda _: factory)
    monkeypatch.setattr("soar_harvester.cli.fetch_discovery_page", _fetch)
    monkeypatch.setattr(
        "soar_harvester.cli.httpx.AsyncClient",
        lambda **_: async_client,
    )
    monkeypatch.setattr(
        "soar_harvester.cli.upsert_discovery_catalog",
        lambda session, item: session.catalog_source_ids.append(item.source_id),
    )
    monkeypatch.setattr(
        "soar_harvester.cli.upsert_discovery_enumeration_checkpoint",
        lambda session, item: setattr(
            factory.session,
            "checkpoint",
            _FakeCheckpoint(
                source=item.source,
                current_offset=item.current_offset,
                page_size=item.page_size,
                started_at=item.started_at,
                last_progress_at=item.last_progress_at,
                completion_state=item.completion_state,
            ),
        ),
    )
    return factory, requests


def test_help_shows_db_check() -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "db-check" in result.output
    assert "login" in result.output
    assert "inspect" in result.output
    assert "inspect-raw" in result.output
    assert "fetch" in result.output
    assert "retry" in result.output
    assert "persist" in result.output
    assert "show" in result.output
    assert "discovery-probe" in result.output
    assert "discover" in result.output


def test_catalog_listing_ids_skips_terminal_rows_by_default() -> None:
    class Factory:
        def __call__(self) -> Any:
            return nullcontext(
                _CatalogSession(
                    [
                        ("1", "complete"),
                        ("2", "metadata_only"),
                        ("3", "failed"),
                        ("4", "pending"),
                    ]
                )
            )

    result = _catalog_listing_ids(Factory(), failed_only=False, recheck_terminal=False)
    assert result == ["3", "4"]


def test_catalog_listing_ids_rechecks_terminal_rows_when_requested() -> None:
    class Factory:
        def __call__(self) -> Any:
            return nullcontext(
                _CatalogSession(
                    [
                        ("1", "metadata_only"),
                        ("2", "unsupported_asset_type"),
                        ("3", "inaccessible"),
                    ]
                )
            )

    result = _catalog_listing_ids(Factory(), failed_only=False, recheck_terminal=True)
    assert result == ["1", "2", "3"]


def test_discover_resumes_from_checkpoint_offset(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None
) -> None:
    factory, requests = _patch_discover(
        monkeypatch,
        checkpoint=_FakeCheckpoint(
            source="soar-discovery-enumeration",
            current_offset=2,
            page_size=2,
            started_at=None,
            last_progress_at=None,
            completion_state="interrupted",
        ),
        pages=[
            _page("/v1/listings?limit=2&offset=2", [3, 4], 4),
            _page("/v1/listings?limit=2&offset=4", [5], None),
        ],
    )

    result = CliRunner().invoke(app, ["discover", "--page-size", "2"])

    assert result.exit_code == 0
    assert requests[0].endswith("offset=2")
    assert factory.session.checkpoint is not None
    assert factory.session.checkpoint.completion_state == "completed"


def test_discover_restart_starts_from_zero(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None
) -> None:
    _, requests = _patch_discover(
        monkeypatch,
        checkpoint=_FakeCheckpoint(
            source="soar-discovery-enumeration",
            current_offset=8,
            page_size=2,
            started_at=None,
            last_progress_at=None,
            completion_state="interrupted",
        ),
        pages=[
            _page("/v1/listings?limit=2&offset=0", [1, 2], 2),
            _page("/v1/listings?limit=2&offset=2", [], None),
        ],
    )

    result = CliRunner().invoke(app, ["discover", "--page-size", "2", "--restart"])

    assert result.exit_code == 0
    assert requests[0].endswith("offset=0")


def test_discover_rejects_incompatible_resume_settings(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None
) -> None:
    _patch_discover(
        monkeypatch,
        checkpoint=_FakeCheckpoint(
            source="soar-discovery-enumeration",
            current_offset=2,
            page_size=2,
            started_at=None,
            last_progress_at=None,
            completion_state="interrupted",
        ),
        pages=[],
    )

    result = CliRunner().invoke(app, ["discover", "--page-size", "5"])

    assert result.exit_code == 1
    assert "rerun with --restart" in result.output


def test_fetch_many_dedupes_and_honors_limit(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None, tmp_path: Any
) -> None:
    values_file = tmp_path / "ids.txt"
    values_file.write_text(
        "\n".join(
            [
                "142107",
                "https://beta.soar.earth/maps/142107",
                "",
                " 142108 ",
                "142109",
            ]
        ),
        encoding="utf-8",
    )
    calls: list[str] = []

    async def _run_fetch_pipeline(**kwargs: Any) -> Any:
        calls.append(kwargs["value"])
        return _BatchResult(listing_id=kwargs["value"])

    monkeypatch.setattr("soar_harvester.cli.run_fetch_pipeline", _run_fetch_pipeline)

    result = CliRunner().invoke(
        app,
        ["fetch-many", str(values_file), "--limit", "2", "--concurrency", "2"],
    )

    assert result.exit_code == 0
    assert calls == ["142107", "142108"]
    assert "total selected: 2" in result.output


def test_fetch_many_mixed_failure_keeps_running(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None, tmp_path: Any
) -> None:
    values_file = tmp_path / "ids.txt"
    values_file.write_text("142107\n142108\n", encoding="utf-8")
    calls: list[str] = []

    async def _run_fetch_pipeline(**kwargs: Any) -> Any:
        listing_id = kwargs["value"]
        calls.append(listing_id)
        if listing_id == "142108":
            from soar_harvester.fetch_pipeline import FetchPipelineError

            raise FetchPipelineError("normalize", "bad data")
        return _BatchResult(listing_id=listing_id)

    monkeypatch.setattr("soar_harvester.cli.run_fetch_pipeline", _run_fetch_pipeline)

    result = CliRunner().invoke(
        app, ["fetch-many", str(values_file), "--concurrency", "2"]
    )

    assert result.exit_code == 0
    assert calls == ["142107", "142108"]
    assert "failed: 1" in result.output
    assert "142108: normalize: bad data" in result.output


def test_fetch_catalog_failed_only_selection(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None
) -> None:
    class _Session:
        def __init__(self) -> None:
            self.rows = [("1", "complete"), ("2", "failed"), ("3", None)]

        def execute(self, statement: Any) -> Any:
            class _Result:
                def __init__(self, rows: list[tuple[str, Any]]) -> None:
                    self._rows = rows

                def all(self) -> list[tuple[str, Any]]:
                    return self._rows

            return _Result(self.rows)

    class _Factory:
        def __call__(self) -> Any:
            return nullcontext(_Session())

    factory = _Factory()
    monkeypatch.setattr("soar_harvester.cli.make_session_factory", lambda _: factory)

    from soar_harvester.cli import _catalog_listing_ids

    assert _catalog_listing_ids(
        factory, failed_only=True, recheck_terminal=False
    ) == ["2"]


def test_fetch_catalog_skips_wms_terminal_rows(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None
) -> None:
    class _Session:
        def __init__(self) -> None:
            self.rows = [("1", "wms"), ("2", "metadata_only"), ("3", "failed")]

        def execute(self, statement: Any) -> Any:
            class _Result:
                def __init__(self, rows: list[tuple[str, Any]]) -> None:
                    self._rows = rows

                def all(self) -> list[tuple[str, Any]]:
                    return self._rows

            return _Result(self.rows)

    class _Factory:
        def __call__(self) -> Any:
            return nullcontext(_Session())

    factory = _Factory()
    monkeypatch.setattr("soar_harvester.cli.make_session_factory", lambda _: factory)

    from soar_harvester.cli import _catalog_listing_ids

    assert _catalog_listing_ids(
        factory, failed_only=False, recheck_terminal=False
    ) == ["3"]


def test_fetch_batch_concurrency_is_bounded(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None, tmp_path: Any
) -> None:
    values_file = tmp_path / "ids.txt"
    values_file.write_text("1\n2\n3\n4\n", encoding="utf-8")
    active = 0
    peak = 0

    async def _run_fetch_pipeline(**kwargs: Any) -> Any:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return _BatchResult(listing_id=kwargs["value"])

    monkeypatch.setattr("soar_harvester.cli.run_fetch_pipeline", _run_fetch_pipeline)
    result = CliRunner().invoke(
        app,
        [
            "fetch-many",
            str(values_file),
            "--concurrency",
            "2",
            "--image-concurrency",
            "1",
        ],
    )

    assert result.exit_code == 0
    assert peak <= 2
