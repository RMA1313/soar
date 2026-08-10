from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from soar_harvester.fetch_pipeline import FetchPipelineError, run_fetch_pipeline
from soar_harvester.image_downloader import DownloadedImageAsset
from soar_harvester.inspect_models import (
    NormalizedGeoModel,
    NormalizedListingMetadata,
    SoarListingRecord,
)
from soar_harvester.raw_snapshot import RawSnapshotPaths
from soar_harvester.soar_client import SoarListingResponseError


@dataclass
class _Result:
    observation: SoarListingRecord
    raw_payload: dict[str, Any]
    source: str = "api"


class _Session:
    def __init__(self, store: dict[str, Any]) -> None:
        self.store = store

    def __enter__(self) -> _Session:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class _SessionFactory:
    def __init__(self, store: dict[str, Any]) -> None:
        self.store = store

    def begin(self) -> _Session:
        return _Session(self.store)


class _FakeResponse:
    def __init__(self, url: str, body: dict[str, Any]) -> None:
        self.url = url
        self.request = type("R", (), {"resource_type": "xhr"})()
        self._body = body

    async def json(self) -> dict[str, Any]:
        return self._body


class _FakePage:
    def __init__(self) -> None:
        self.handlers: list[Any] = []
        self.goto_calls: list[tuple[str, str]] = []
        self.waited = False
        self._response = _FakeResponse(
            "https://beta.soar.earth/v1/listings/142107",
            {"uploader": "browser-user"},
        )

    def on(self, event: str, handler: Any) -> None:
        assert event == "response"
        self.handlers.append(handler)

    async def goto(self, url: str, wait_until: str) -> None:
        self.goto_calls.append((url, wait_until))
        self.waited = True

    async def wait_for_event(
        self, event: str, predicate: Any, timeout: int
    ) -> _FakeResponse:
        assert event == "response"
        assert timeout == 30000
        self.waited = True
        assert predicate(self._response)
        return self._response

    async def content(self) -> str:
        return "<html></html>"

    async def evaluate(self, script: str) -> dict[str, Any]:
        return {"canonical_url": None, "title": None, "description": None}


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self.page = page

    async def __aenter__(self) -> _FakePage:
        return self.page

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


def _record() -> SoarListingRecord:
    metadata = NormalizedListingMetadata.model_validate(
        {
            "listing_id": "142107",
            "title": "Golden Gate",
            "canonical_url": "https://soar.earth/maps/142107",
        }
    )
    geo = NormalizedGeoModel.model_validate(
        {
            "center": {"lat": 37.0, "lon": -122.0},
            "geo_source": "api",
            "geo_confidence": "exact",
        }
    )
    return SoarListingRecord(
        metadata=metadata,
        geo=geo,
        raw_payload={"image_url": "https://cdn.example/original.gif"},
        source="api/network",
    )


def _image(tmp_path: Path, status: str = "downloaded") -> DownloadedImageAsset:
    path = tmp_path / "images" / "142107" / "original.gif"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GIF89a")
    return DownloadedImageAsset(
        listing_id="142107",
        path=path,
        mime_type="image/gif",
        bytes_written=6,
        sha256="abc123",
        width=1,
        height=1,
        status=status,
    )


@pytest.mark.asyncio
async def test_fetch_pipeline_happy_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store: dict[str, Any] = {}

    async def fetch_listing(self: Any, listing_id: str) -> _Result:
        return _Result(observation=_record(), raw_payload=_record().raw_payload)

    def save_raw_snapshot(**kwargs: Any) -> RawSnapshotPaths:
        listing_dir = tmp_path / "raw" / "142107"
        listing_dir.mkdir(parents=True, exist_ok=True)
        listing_json = listing_dir / "listing.json"
        listing_json.write_text("{}", encoding="utf-8")
        return RawSnapshotPaths(
            listing_dir=listing_dir,
            listing_json=listing_json,
            crawl_json=listing_dir / "crawl.json",
        )

    async def download_original_image(**kwargs: Any) -> DownloadedImageAsset:
        return _image(tmp_path)

    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.SoarClient.fetch_listing", fetch_listing
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.save_raw_snapshot", save_raw_snapshot
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.download_original_image", download_original_image
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.make_session_factory",
        lambda _: _SessionFactory(store),
    )
    monkeypatch.setattr("soar_harvester.fetch_pipeline.get_listing", lambda *_: None)
    monkeypatch.setattr("soar_harvester.fetch_pipeline.upsert_listing", lambda *_: None)

    def parse_listing_payload(
        *, listing_id: str, payload: dict[str, Any], source: str
    ) -> SoarListingRecord:
        return _record()

    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.parse_listing_payload", parse_listing_payload
    )

    settings = type(
        "S",
        (),
        {
            "soar_base_url": "https://beta.soar.earth",
            "data_dir": str(tmp_path),
            "database_url": "postgresql://example",
        },
    )()
    result = await run_fetch_pipeline(settings=settings, value="142107")

    assert result.persisted
    assert result.download_status == "downloaded"
    assert result.asset_status == "original_image"
    assert result.image_path is not None
    assert result.image_path.endswith("original.gif")
    assert result.acquisition_path == "api"


@pytest.mark.asyncio
async def test_fetch_pipeline_reuses_existing_image(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store: dict[str, Any] = {}
    existing = _image(tmp_path, status="existing")

    async def fetch_listing(self: Any, listing_id: str) -> _Result:
        return _Result(observation=_record(), raw_payload=_record().raw_payload)

    def save_raw_snapshot(**kwargs: Any) -> RawSnapshotPaths:
        listing_dir = tmp_path / "raw" / "142107"
        listing_dir.mkdir(parents=True, exist_ok=True)
        listing_json = listing_dir / "listing.json"
        listing_json.write_text("{}", encoding="utf-8")
        return RawSnapshotPaths(
            listing_dir=listing_dir,
            listing_json=listing_json,
            crawl_json=listing_dir / "crawl.json",
        )

    async def download_original_image(**kwargs: Any) -> DownloadedImageAsset:
        return existing

    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.SoarClient.fetch_listing", fetch_listing
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.save_raw_snapshot", save_raw_snapshot
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.download_original_image", download_original_image
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.make_session_factory",
        lambda _: _SessionFactory(store),
    )
    monkeypatch.setattr("soar_harvester.fetch_pipeline.get_listing", lambda *_: None)
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.parse_listing_payload", lambda **_: _record()
    )
    monkeypatch.setattr("soar_harvester.fetch_pipeline.upsert_listing", lambda *_: None)

    settings = type(
        "S",
        (),
        {
            "soar_base_url": "https://beta.soar.earth",
            "data_dir": str(tmp_path),
            "database_url": "postgresql://example",
        },
    )()
    result = await run_fetch_pipeline(settings=settings, value="142107")

    assert result.download_status == "existing"
    assert result.asset_status == "original_image"
    assert result.image_skipped


@pytest.mark.asyncio
async def test_fetch_pipeline_reports_stage_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = type(
        "S",
        (),
        {
            "soar_base_url": "https://beta.soar.earth",
            "data_dir": str(tmp_path),
            "database_url": "postgresql://example",
        },
    )()

    async def fetch_listing(self: Any, listing_id: str) -> _Result:
        raise RuntimeError("boom")

    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.SoarClient.fetch_listing", fetch_listing
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.save_raw_snapshot",
        lambda **_: pytest.fail("snapshot should not run"),
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.make_session_factory",
        lambda _: _SessionFactory({}),
    )
    monkeypatch.setattr("soar_harvester.fetch_pipeline.get_listing", lambda *_: None)
    monkeypatch.setattr("soar_harvester.fetch_pipeline.upsert_listing", lambda *_: None)
    with pytest.raises(FetchPipelineError) as excinfo:
        await run_fetch_pipeline(settings=settings, value="142107")
    assert excinfo.value.stage == "fetch"


@pytest.mark.asyncio
async def test_fetch_pipeline_persists_failed_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, Any] = {}

    async def fetch_listing(self: Any, listing_id: str) -> _Result:
        return _Result(
            observation=_record(),
            raw_payload={
                "listingType": "GIF",
                "original_image_url": "https://cdn.example/original.gif",
            },
        )

    def save_raw_snapshot(**kwargs: Any) -> RawSnapshotPaths:
        listing_dir = tmp_path / "raw" / "142107"
        listing_dir.mkdir(parents=True, exist_ok=True)
        listing_json = listing_dir / "listing.json"
        listing_json.write_text("{}", encoding="utf-8")
        return RawSnapshotPaths(
            listing_dir=listing_dir,
            listing_json=listing_json,
            crawl_json=listing_dir / "crawl.json",
        )

    async def download_original_image(**kwargs: Any) -> DownloadedImageAsset:
        raise RuntimeError("download boom")

    def upsert_listing(_session: Any, item: Any) -> Any:
        captured["status"] = item.status
        captured["last_error"] = item.last_error
        return None

    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.SoarClient.fetch_listing", fetch_listing
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.save_raw_snapshot", save_raw_snapshot
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.download_original_image", download_original_image
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.make_session_factory",
        lambda _: _SessionFactory({}),
    )
    monkeypatch.setattr("soar_harvester.fetch_pipeline.get_listing", lambda *_: None)
    monkeypatch.setattr("soar_harvester.fetch_pipeline.upsert_listing", upsert_listing)

    settings = type(
        "S",
        (),
        {
            "soar_base_url": "https://beta.soar.earth",
            "data_dir": str(tmp_path),
            "database_url": "postgresql://example",
        },
    )()
    with pytest.raises(FetchPipelineError) as excinfo:
        await run_fetch_pipeline(settings=settings, value="142107")

    assert excinfo.value.stage == "image"
    assert captured["status"] == "failed"
    assert captured["last_error"].startswith("image:")


@pytest.mark.asyncio
async def test_fetch_pipeline_browser_waits_for_listing_response(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store: dict[str, Any] = {}
    page = _FakePage()

    async def fetch_listing(self: Any, listing_id: str) -> _Result:
        raise SoarListingResponseError("non-json")

    def save_raw_snapshot(**kwargs: Any) -> RawSnapshotPaths:
        listing_dir = tmp_path / "raw" / "142107"
        listing_dir.mkdir(parents=True, exist_ok=True)
        listing_json = listing_dir / "listing.json"
        listing_json.write_text("{}", encoding="utf-8")
        return RawSnapshotPaths(
            listing_dir=listing_dir,
            listing_json=listing_json,
            crawl_json=listing_dir / "crawl.json",
        )

    async def download_original_image(**kwargs: Any) -> DownloadedImageAsset:
        return _image(tmp_path)

    async def fake_context(settings: Any, handler: Any) -> Any:
        return await handler(page)

    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.SoarClient.fetch_listing", fetch_listing
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.save_raw_snapshot", save_raw_snapshot
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.download_original_image", download_original_image
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.make_session_factory",
        lambda _: _SessionFactory(store),
    )
    monkeypatch.setattr("soar_harvester.fetch_pipeline.get_listing", lambda *_: None)
    monkeypatch.setattr("soar_harvester.fetch_pipeline.upsert_listing", lambda *_: None)
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.with_persistent_context", fake_context
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.parse_listing_payload", lambda **_: _record()
    )

    settings = type(
        "S",
        (),
        {
            "soar_base_url": "https://beta.soar.earth",
            "data_dir": str(tmp_path),
            "database_url": "postgresql://example",
        },
    )()
    result = await run_fetch_pipeline(settings=settings, value="142107")

    assert result.acquisition_path == "browser"
    assert page.waited


@pytest.mark.asyncio
async def test_fetch_pipeline_marks_unsupported_listing_without_downloading(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store: dict[str, Any] = {}

    async def fetch_listing(self: Any, listing_id: str) -> _Result:
        return _Result(
            observation=_record(),
            raw_payload={"listingType": "COLLECTION", "title": "Set"},
        )

    def save_raw_snapshot(**kwargs: Any) -> RawSnapshotPaths:
        listing_dir = tmp_path / "raw" / "142107"
        listing_dir.mkdir(parents=True, exist_ok=True)
        listing_json = listing_dir / "listing.json"
        listing_json.write_text("{}", encoding="utf-8")
        return RawSnapshotPaths(
            listing_dir=listing_dir,
            listing_json=listing_json,
            crawl_json=listing_dir / "crawl.json",
        )

    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.SoarClient.fetch_listing", fetch_listing
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.save_raw_snapshot", save_raw_snapshot
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.make_session_factory",
        lambda _: _SessionFactory(store),
    )
    monkeypatch.setattr("soar_harvester.fetch_pipeline.get_listing", lambda *_: None)
    monkeypatch.setattr("soar_harvester.fetch_pipeline.upsert_listing", lambda *_: None)
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.download_original_image",
        lambda **_: pytest.fail("download should not run"),
    )

    settings = type(
        "S",
        (object,),
        {
            "soar_base_url": "https://beta.soar.earth",
            "data_dir": str(tmp_path),
            "database_url": "postgresql://example",
        },
    )()
    result = await run_fetch_pipeline(settings=settings, value="142107")

    assert result.asset_status == "metadata_only"
    assert result.download_status is None


@pytest.mark.asyncio
async def test_fetch_pipeline_marks_wms_service_only_without_downloading(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store: dict[str, Any] = {}

    async def fetch_listing(self: Any, listing_id: str) -> _Result:
        return _Result(
            observation=_record(),
            raw_payload={
                "listingType": "WMS",
                "serverUrl": "https://example.test/wms",
                "title": "Service-only",
            },
        )

    def save_raw_snapshot(**kwargs: Any) -> RawSnapshotPaths:
        listing_dir = tmp_path / "raw" / "142107"
        listing_dir.mkdir(parents=True, exist_ok=True)
        listing_json = listing_dir / "listing.json"
        listing_json.write_text("{}", encoding="utf-8")
        return RawSnapshotPaths(
            listing_dir=listing_dir,
            listing_json=listing_json,
            crawl_json=listing_dir / "crawl.json",
        )

    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.SoarClient.fetch_listing", fetch_listing
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.save_raw_snapshot", save_raw_snapshot
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.make_session_factory",
        lambda _: _SessionFactory(store),
    )
    monkeypatch.setattr("soar_harvester.fetch_pipeline.get_listing", lambda *_: None)
    monkeypatch.setattr("soar_harvester.fetch_pipeline.upsert_listing", lambda *_: None)
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.download_original_image",
        lambda **_: pytest.fail("download should not run"),
    )

    settings = type(
        "S",
        (object,),
        {
            "soar_base_url": "https://beta.soar.earth",
            "data_dir": str(tmp_path),
            "database_url": "postgresql://example",
        },
    )()
    result = await run_fetch_pipeline(settings=settings, value="142107")

    assert result.asset_status == "wms"
    assert result.download_status is None


@pytest.mark.asyncio
async def test_fetch_pipeline_does_not_download_wms_legend_or_preview(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store: dict[str, Any] = {}

    async def fetch_listing(self: Any, listing_id: str) -> _Result:
        return _Result(
            observation=_record(),
            raw_payload={
                "listingType": "WMS",
                "serverUrl": "https://example.test/wms",
                "legendUrl": "https://example.test/legend.png",
                "previewUrl": "https://example.test/preview.png",
            },
        )

    def save_raw_snapshot(**kwargs: Any) -> RawSnapshotPaths:
        listing_dir = tmp_path / "raw" / "142107"
        listing_dir.mkdir(parents=True, exist_ok=True)
        listing_json = listing_dir / "listing.json"
        listing_json.write_text("{}", encoding="utf-8")
        return RawSnapshotPaths(
            listing_dir=listing_dir,
            listing_json=listing_json,
            crawl_json=listing_dir / "crawl.json",
        )

    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.SoarClient.fetch_listing", fetch_listing
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.save_raw_snapshot", save_raw_snapshot
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.make_session_factory",
        lambda _: _SessionFactory(store),
    )
    monkeypatch.setattr("soar_harvester.fetch_pipeline.get_listing", lambda *_: None)
    monkeypatch.setattr("soar_harvester.fetch_pipeline.upsert_listing", lambda *_: None)
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.download_original_image",
        lambda **_: pytest.fail("download should not run"),
    )

    settings = type(
        "S",
        (object,),
        {
            "soar_base_url": "https://beta.soar.earth",
            "data_dir": str(tmp_path),
            "database_url": "postgresql://example",
        },
    )()
    result = await run_fetch_pipeline(settings=settings, value="142107")

    assert result.asset_status == "wms"
    assert result.download_status is None


@pytest.mark.asyncio
async def test_fetch_pipeline_marks_wms_inaccessible_without_downloading(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store: dict[str, Any] = {}

    async def fetch_listing(self: Any, listing_id: str) -> _Result:
        return _Result(
            observation=_record(),
            raw_payload={
                "listingType": "WMS",
                "serverUrl": "https://example.test/wms",
                "isAccessibleToCurrentUser": False,
            },
        )

    def save_raw_snapshot(**kwargs: Any) -> RawSnapshotPaths:
        listing_dir = tmp_path / "raw" / "142107"
        listing_dir.mkdir(parents=True, exist_ok=True)
        listing_json = listing_dir / "listing.json"
        listing_json.write_text("{}", encoding="utf-8")
        return RawSnapshotPaths(
            listing_dir=listing_dir,
            listing_json=listing_json,
            crawl_json=listing_dir / "crawl.json",
        )

    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.SoarClient.fetch_listing", fetch_listing
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.save_raw_snapshot", save_raw_snapshot
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.make_session_factory",
        lambda _: _SessionFactory(store),
    )
    monkeypatch.setattr("soar_harvester.fetch_pipeline.get_listing", lambda *_: None)
    monkeypatch.setattr("soar_harvester.fetch_pipeline.upsert_listing", lambda *_: None)
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.download_original_image",
        lambda **_: pytest.fail("download should not run"),
    )

    settings = type(
        "S",
        (object,),
        {
            "soar_base_url": "https://beta.soar.earth",
            "data_dir": str(tmp_path),
            "database_url": "postgresql://example",
        },
    )()
    result = await run_fetch_pipeline(settings=settings, value="142107")

    assert result.asset_status == "inaccessible"
    assert result.download_status is None


@pytest.mark.asyncio
async def test_fetch_pipeline_force_redownloads_image(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store: dict[str, Any] = {}
    existing = _image(tmp_path, status="existing")
    called: dict[str, Any] = {"force": None}

    async def fetch_listing(self: Any, listing_id: str) -> _Result:
        return _Result(observation=_record(), raw_payload=_record().raw_payload)

    def save_raw_snapshot(**kwargs: Any) -> RawSnapshotPaths:
        listing_dir = tmp_path / "raw" / "142107"
        listing_dir.mkdir(parents=True, exist_ok=True)
        listing_json = listing_dir / "listing.json"
        listing_json.write_text("{}", encoding="utf-8")
        return RawSnapshotPaths(
            listing_dir=listing_dir,
            listing_json=listing_json,
            crawl_json=listing_dir / "crawl.json",
        )

    async def download_original_image(**kwargs: Any) -> DownloadedImageAsset:
        called["force"] = kwargs["force"]
        return existing

    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.SoarClient.fetch_listing", fetch_listing
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.save_raw_snapshot", save_raw_snapshot
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.download_original_image", download_original_image
    )
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.make_session_factory",
        lambda _: _SessionFactory(store),
    )
    monkeypatch.setattr("soar_harvester.fetch_pipeline.get_listing", lambda *_: None)
    monkeypatch.setattr(
        "soar_harvester.fetch_pipeline.parse_listing_payload", lambda **_: _record()
    )
    monkeypatch.setattr("soar_harvester.fetch_pipeline.upsert_listing", lambda *_: None)

    settings = type(
        "S",
        (),
        {
            "soar_base_url": "https://beta.soar.earth",
            "data_dir": str(tmp_path),
            "database_url": "postgresql://example",
        },
    )()
    await run_fetch_pipeline(settings=settings, value="142107", force=True)

    assert called["force"] is True
