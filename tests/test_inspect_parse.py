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
    assert observation.listing_id == "142107"
    assert observation.title is not None and observation.title.value == "DOM title"
    assert observation.uploader is not None and observation.uploader.value == "jane"
    assert observation.original_image_url is not None
    assert observation.original_image_url.value == "https://cdn.example/image.png?token=%3Credacted%3E"
    assert observation.geographic_data is not None

