from __future__ import annotations

from urllib.parse import parse_qs, urlparse


def normalize_listing_id(value: str) -> str:
    text = value.strip()
    if text.isdigit():
        return text

    parsed = urlparse(text)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError("Expected a numeric listing id or Soar map URL.")

    query = parse_qs(parsed.query)
    for key in ("id", "listing_id", "listingId"):
        if key in query and query[key]:
            candidate = query[key][0].strip()
            if candidate.isdigit():
                return candidate

    segments = [segment for segment in parsed.path.split("/") if segment]
    for segment in reversed(segments):
        if segment.isdigit():
            return segment

    raise ValueError("Could not normalize listing id from URL.")

