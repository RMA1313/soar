from __future__ import annotations

import os
from collections.abc import Generator

import pytest


@pytest.fixture(autouse=True)
def clear_settings_cache() -> Generator[None, None, None]:
    from soar_harvester.settings import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def database_url(monkeypatch: pytest.MonkeyPatch) -> str:
    url = os.environ.get("SOAR_TEST_DATABASE_URL")
    if url:
        monkeypatch.setenv("SOAR_DATABASE_URL", url)
        return url
    return os.environ.get("SOAR_DATABASE_URL", "postgresql+psycopg://soar:soar@localhost:5432/soar")
