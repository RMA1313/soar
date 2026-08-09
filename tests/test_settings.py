from __future__ import annotations

from pytest import MonkeyPatch

from soar_harvester.settings import Settings


def test_settings_defaults() -> None:
    settings = Settings()
    assert settings.database_url.startswith("postgresql+psycopg://")
    assert settings.log_level == "INFO"


def test_settings_reads_env(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setenv("SOAR_DATABASE_URL", "postgresql+psycopg://x/y")
    monkeypatch.setenv("SOAR_LOG_LEVEL", "DEBUG")
    settings = Settings()
    assert settings.database_url == "postgresql+psycopg://x/y"
    assert settings.log_level == "DEBUG"
