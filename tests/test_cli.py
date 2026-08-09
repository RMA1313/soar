from __future__ import annotations

from typer.testing import CliRunner

from soar_harvester.cli import app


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
