from __future__ import annotations

import pytest

from soar_harvester.inspect_normalize import normalize_listing_id


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("142107", "142107"),
        ("https://soar.example/maps/142107", "142107"),
        ("https://soar.example/map/listings/142107", "142107"),
        ("https://soar.example/map?listing_id=142107", "142107"),
        ("https://soar.example/map?id=142107", "142107"),
    ],
)
def test_normalize_listing_id(value: str, expected: str) -> None:
    assert normalize_listing_id(value) == expected


def test_normalize_listing_id_rejects_unknown_url() -> None:
    with pytest.raises(ValueError):
        normalize_listing_id("https://soar.example/map/no-id-here")
