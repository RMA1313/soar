from __future__ import annotations

from soar_harvester.inspect_redact import redact_url


def test_redact_url_keeps_safe_params() -> None:
    value = "https://example.com/file.png?foo=bar&token=secret&size=large"
    assert redact_url(value) == "https://example.com/file.png?foo=bar&token=%3Credacted%3E&size=large"

