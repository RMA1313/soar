from __future__ import annotations

import os
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from sqlalchemy import delete, func, select
from typer.testing import CliRunner

from alembic import command
from soar_harvester.cli import app
from soar_harvester.db import make_session_factory
from soar_harvester.db_models import Listing
from soar_harvester.image_downloader import DownloadedImageAsset
from soar_harvester.inspect_models import NormalizedGeoModel, NormalizedListingMetadata
from soar_harvester.persistence import ListingWrite, listing_values, upsert_listing


def _metadata(**overrides: Any) -> NormalizedListingMetadata:
    values: dict[str, Any] = {
        "listing_id": "142107",
        "canonical_url": "https://soar.earth/maps/142107?token=secret-value",
        "title": "Example",
        "imagery_date": "2024-01-02T03:04:05Z",
    }
    values.update(overrides)
    return NormalizedListingMetadata.model_validate(values)


def _polygon_geo(kind: str = "Polygon") -> NormalizedGeoModel:
    coordinates: Any = [
        [[10.0, 20.0], [11.0, 20.0], [11.0, 21.0], [10.0, 20.0]]
    ]
    if kind == "MultiPolygon":
        coordinates = [coordinates]
    return NormalizedGeoModel.model_validate(
        {
            "center": {"lat": 20.5, "lon": 10.5},
            "bounds": {
                "ne": {"lat": 21.0, "lon": 11.0},
                "sw": {"lat": 20.0, "lon": 10.0},
            },
            "footprint": {"type": kind, "coordinates": coordinates},
            "geo_source": "api",
            "geo_confidence": "exact",
        }
    )


def test_listing_values_maps_normalized_data_and_redacts_secrets() -> None:
    checked_at = datetime(2026, 8, 9, tzinfo=UTC)
    image = DownloadedImageAsset(
        listing_id="142107",
        path=Path("data/images/142107/original.png"),
        mime_type="image/png",
        bytes_written=123,
        sha256="abc123",
        width=10,
        height=20,
        status="existing",
    )
    values = listing_values(
        ListingWrite(
            metadata=_metadata(),
            geo=_polygon_geo(),
            image=image,
            checked_at=checked_at,
        )
    )

    assert values["source"] == "soar"
    assert values["source_id"] == "142107"
    assert values["center"] == "POINT(10.5 20.5)"
    assert '"type": "Polygon"' in values["footprint"]
    assert values["north"] == 21.0
    assert values["image_sha256"] == "abc123"
    assert values["last_checked_at"] == checked_at
    assert "secret-value" not in values["canonical_url"]
    assert "token=" not in values["canonical_url"]


def test_listing_values_keeps_missing_optional_fields_null() -> None:
    values = listing_values(ListingWrite(metadata=_metadata(canonical_url=None)))
    assert values["canonical_url"] is None
    assert values["center"] is None
    assert values["footprint"] is None
    assert values["image_path"] is None


def test_listing_values_rejects_part_paths() -> None:
    image = DownloadedImageAsset(
        listing_id="142107",
        path=Path("data/images/142107/original.part"),
        mime_type="image/png",
        bytes_written=123,
        sha256="abc123",
        width=10,
        height=20,
        status="downloaded",
    )
    with pytest.raises(ValueError):
        listing_values(ListingWrite(metadata=_metadata(), image=image))


def test_show_is_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    class Factory:
        def __call__(self) -> Any:
            return nullcontext(object())

    monkeypatch.setattr("soar_harvester.cli.make_session_factory", lambda _: Factory())
    monkeypatch.setattr(
        "soar_harvester.cli.get_listing",
        lambda _session, source_id: {
            "source_id": source_id,
            "title": "Stored",
            "status": "active",
            "image_path": None,
        },
    )
    monkeypatch.setattr(
        "soar_harvester.cli._inspect_listing",
        lambda **_: pytest.fail("show attempted network acquisition"),
    )

    result = CliRunner().invoke(app, ["show", "142107", "--json"])
    assert result.exit_code == 0
    assert '"title": "Stored"' in result.output


@pytest.mark.skipif(
    "SOAR_TEST_DATABASE_URL" not in os.environ,
    reason="SOAR_TEST_DATABASE_URL not configured",
)
def test_postgis_insert_and_upsert(database_url: str) -> None:
    config = Config("alembic.ini")
    command.upgrade(config, "head")
    session_factory = make_session_factory(database_url)
    asset = DownloadedImageAsset(
        listing_id="phase7-test",
        path=Path("image.png"),
        mime_type="image/png",
        bytes_written=123,
        sha256="goodhash",
        width=10,
        height=20,
        status="downloaded",
    )
    metadata = _metadata(listing_id="phase7-test", canonical_url=None)
    with session_factory.begin() as session:
        session.query(Listing).filter(Listing.source_id == "phase7-test").delete()
        upsert_listing(
            session,
            ListingWrite(metadata=metadata, geo=_polygon_geo(), image=asset),
        )
        first_geometry_types = session.execute(
            select(
                func.GeometryType(Listing.center),
                func.GeometryType(Listing.footprint),
            ).where(Listing.source_id == "phase7-test")
        ).one()
        first_listing = session.scalar(
            select(Listing).where(Listing.source_id == "phase7-test")
        )
        upsert_listing(
            session,
            ListingWrite(metadata=metadata, geo=_polygon_geo("MultiPolygon")),
        )
        count = session.scalar(
            select(func.count()).select_from(Listing).where(
                Listing.source == "soar", Listing.source_id == "phase7-test"
            )
        )
        listing = session.scalar(
            select(Listing).where(Listing.source_id == "phase7-test")
        )
        geometry_type = session.scalar(
            select(func.GeometryType(Listing.footprint)).where(
                Listing.source_id == "phase7-test"
            )
        )

    assert count == 1
    assert first_geometry_types == ("POINT", "POLYGON")
    assert first_listing is not None
    assert first_listing.uploader_name is None
    assert listing is not None
    assert listing.image_sha256 == "goodhash"
    assert geometry_type == "MULTIPOLYGON"
    with session_factory.begin() as session:
        session.execute(delete(Listing).where(Listing.source_id == "phase7-test"))
    assert session_factory.kw["bind"] is not None
    session_factory.kw["bind"].dispose()
