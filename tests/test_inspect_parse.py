from __future__ import annotations

from soar_harvester.inspect_parse import parse_listing_observation


def test_parse_listing_observation_prefers_network_json() -> None:
    observation = parse_listing_observation(
        listing_id="142107",
        responses=[
            {
                "url": "https://api.example/listing/142107",
                "status": 200,
                "headers": {"content-type": "application/json"},
                "json": {
                    "uploader": "jane",
                    "tags": ["forest", "snow"],
                    "dates": ["2024-01-01"],
                    "image_url": "https://cdn.example/image.png?token=secret",
                    "geometry": {"type": "Point", "coordinates": [1, 2]},
                },
                "content_type": "application/json",
            }
        ],
        dom_html="""
            <html>
              <head>
                <title>DOM title</title>
                <meta property="og:url" content="https://soar.example/map/listings/142107">
                <meta property="og:title" content="DOM title">
                <meta name="description" content="DOM description">
              </head>
            </html>
        """,
        runtime={"leaflet": {"zoom": 12}},
    )
    assert observation.metadata.listing_id == "142107"
    assert observation.metadata.title == "DOM title"
    assert observation.metadata.uploader_name == "jane"
    assert observation.metadata.canonical_url == "https://soar.example/map/listings/142107"
    assert observation.metadata.tags == ["forest", "snow"]
    assert observation.geo is not None
    assert observation.geo.geo_source == "api"
    assert observation.geo.geo_confidence == "exact"


def test_parse_listing_observation_viewport_fallback() -> None:
    observation = parse_listing_observation(
        listing_id="142107",
        responses=[],
        dom_html="<html><head></head><body></body></html>",
        runtime={"viewport": {"center": {"lat": 35.7, "lon": 51.4}}},
    )
    assert observation.geo is not None
    assert observation.geo.geo_source == "viewport"
    assert observation.geo.geo_confidence == "approximate"


def test_parse_listing_observation_invalid_geo_is_missing() -> None:
    observation = parse_listing_observation(
        listing_id="142107",
        responses=[
            {
                "json": {
                    "geometry": {"type": "Point", "coordinates": [999, 2]},
                }
            }
        ],
        dom_html="<html><head></head><body></body></html>",
        runtime={},
    )
    assert observation.geo is None
