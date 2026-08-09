from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from soar_harvester.db import check_database, make_engine


@pytest.mark.skipif(
    "SOAR_TEST_DATABASE_URL" not in os.environ,
    reason="SOAR_TEST_DATABASE_URL not configured",
)
def test_database_check_and_postgis(database_url: str) -> None:
    ok, details = check_database(database_url)
    assert ok
    assert "PostGIS" in details or "postgis" in details.lower()

    engine = make_engine(database_url)
    try:
        with engine.connect() as connection:
            assert connection.execute(
                text("SELECT postgis_full_version()")
            ).scalar_one()
    finally:
        engine.dispose()
