from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from soar_harvester.cli import app
from soar_harvester.inspect_parse import parse_listing_payload
from soar_harvester.raw_snapshot import load_raw_snapshot, save_raw_snapshot


def test_snapshot_write_read_round_trip(tmp_path: Path) -> None:
    payload = {
        "id": "142107",
        "uploader": "example-user",
        "image_url": "https://cdn.example/listing-original/142107?token=secret",
    }

    save_raw_snapshot(
        data_dir=tmp_path,
        listing_id="142107",
        payload=payload,
        source_url="https://api.example/v1/listings/142107?token=secret&signature=abc",
        acquisition_path="api",
        fetched_at="2026-08-09T00:00:00Z",
    )

    assert load_raw_snapshot(tmp_path, "142107") == {
        "id": "142107",
        "uploader": "example-user",
        "image_url": "https://cdn.example/listing-original/142107?token=%3Credacted%3E",
    }


def test_snapshot_json_output_is_deterministic(tmp_path: Path) -> None:
    payload = {"b": 2, "a": {"d": 4, "c": 3}}

    paths = save_raw_snapshot(
        data_dir=tmp_path,
        listing_id="142107",
        payload=payload,
        source_url="https://api.example/v1/listings/142107?token=secret&sig=abc",
        acquisition_path="api",
        fetched_at="2026-08-09T00:00:00Z",
    )

    assert paths.listing_json.read_text(encoding="utf-8") == (
        '{\n'
        '  "a": {\n'
        '    "c": 3,\n'
        '    "d": 4\n'
        '  },\n'
        '  "b": 2\n'
        '}\n'
    )
    assert paths.crawl_json.read_text(encoding="utf-8") == (
        '{\n'
        '  "acquisition_path": "api",\n'
        '  "fetched_at": "2026-08-09T00:00:00Z",\n'
        '  "listing_id": "142107",\n'
        '  "snapshot_schema_version": 1,\n'
        '  "source_url": "https://api.example/v1/listings/142107?token=%3Credacted%3E&sig=%3Credacted%3E"\n'
        '}\n'
    )


def test_snapshot_atomic_replacement_overwrites_existing_file(tmp_path: Path) -> None:
    listing_path = tmp_path / "raw" / "142107" / "listing.json"
    listing_path.parent.mkdir(parents=True)
    listing_path.write_text("old", encoding="utf-8")

    save_raw_snapshot(
        data_dir=tmp_path,
        listing_id="142107",
        payload={"fresh": True},
        source_url="https://api.example/v1/listings/142107",
        acquisition_path="api",
        fetched_at="2026-08-09T00:00:00Z",
    )

    assert json.loads(listing_path.read_text(encoding="utf-8")) == {"fresh": True}


def test_snapshot_respects_configurable_data_directory(tmp_path: Path) -> None:
    data_dir = tmp_path / "custom-data"
    paths = save_raw_snapshot(
        data_dir=data_dir,
        listing_id="142107",
        payload={"id": "142107"},
        source_url="https://api.example/v1/listings/142107",
        acquisition_path="api",
        fetched_at="2026-08-09T00:00:00Z",
    )

    assert paths.listing_json == data_dir / "raw" / "142107" / "listing.json"
    assert paths.crawl_json == data_dir / "raw" / "142107" / "crawl.json"


def test_snapshot_redacts_secrets_and_signed_params(tmp_path: Path) -> None:
    paths = save_raw_snapshot(
        data_dir=tmp_path,
        listing_id="142107",
        payload={
            "url": "https://cdn.example/listing-original/142107?token=secret&signature=abc&foo=bar"
        },
        source_url="https://api.example/v1/listings/142107?token=secret&signature=abc&foo=bar",
        acquisition_path="api",
        fetched_at="2026-08-09T00:00:00Z",
    )

    crawl = json.loads(paths.crawl_json.read_text(encoding="utf-8"))
    assert crawl["source_url"] == (
        "https://api.example/v1/listings/142107?token=%3Credacted%3E&signature=%3Credacted%3E&foo=bar"
    )
    listing_text = paths.listing_json.read_text(encoding="utf-8")
    assert "secret" not in listing_text
    assert "abc" not in listing_text
    assert "token=%3Credacted%3E" in listing_text
    assert "signature=%3Credacted%3E" in listing_text
    assert "secret" not in paths.crawl_json.read_text(encoding="utf-8")
    assert "abc" not in paths.crawl_json.read_text(encoding="utf-8")


def test_inspect_raw_uses_saved_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_raw_snapshot(
        data_dir=tmp_path,
        listing_id="142107",
        payload={
            "uploader": "saved-user",
            "tags": ["forest"],
            "image_url": "https://cdn.example/listing-original/142107?token=secret",
        },
        source_url="https://api.example/v1/listings/142107",
        acquisition_path="api",
        fetched_at="2026-08-09T00:00:00Z",
    )
    monkeypatch.setenv("SOAR_DATA_DIR", str(tmp_path))

    runner = CliRunner()
    result = runner.invoke(app, ["inspect-raw", "142107", "--json"])

    assert result.exit_code == 0
    assert '"listing_id": "142107"' in result.output
    assert '"path": "raw-snapshot"' in result.output
    assert '"saved-user"' in result.output


def test_raw_snapshot_normalizes_like_api_payload(tmp_path: Path) -> None:
    payload = {
        "id": "142107",
        "uploader": "saved-user",
        "tags": ["forest", "forest"],
        "createdAt": "2024-01-01T00:00:00Z",
        "image_url": "https://cdn.example/listing-original/142107?token=secret",
    }
    save_raw_snapshot(
        data_dir=tmp_path,
        listing_id="142107",
        payload=payload,
        source_url="https://api.example/v1/listings/142107",
        acquisition_path="api",
        fetched_at="2026-08-09T00:00:00Z",
    )
    raw_payload = load_raw_snapshot(tmp_path, "142107")
    api_record = parse_listing_payload(
        listing_id="142107",
        payload=payload,
        source="api/network",
    )
    raw_record = parse_listing_payload(
        listing_id="142107",
        payload=raw_payload,
        source="api/network",
    )
    assert api_record.metadata == raw_record.metadata
    assert api_record.geo == raw_record.geo


def test_bounds_only_geo_derives_center_and_rectangle() -> None:
    record = parse_listing_payload(
        listing_id="142107",
        payload={
            "bounds": {
                "ne": {"lat": 36.0, "lon": 52.0},
                "sw": {"lat": 35.0, "lon": 51.0},
            }
        },
        source="api/network",
    )
    assert record.geo is not None
    assert record.geo.center == {"lat": 35.5, "lon": 51.5}
    assert record.geo.geo_source == "derived"
    assert record.geo.geo_confidence == "derived"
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
