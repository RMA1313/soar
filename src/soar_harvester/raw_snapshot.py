from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from soar_harvester.inspect_redact import redact_url

SNAPSHOT_SCHEMA_VERSION = 1


@dataclass(slots=True)
class RawSnapshotPaths:
    listing_dir: Path
    listing_json: Path
    crawl_json: Path


def listing_snapshot_paths(data_dir: str | Path, listing_id: str) -> RawSnapshotPaths:
    listing_dir = Path(data_dir) / "raw" / listing_id
    return RawSnapshotPaths(
        listing_dir=listing_dir,
        listing_json=listing_dir / "listing.json",
        crawl_json=listing_dir / "crawl.json",
    )


def _json_text(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    ) + "\n"


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as handle:
        temp_path = Path(handle.name)
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp_path, path)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _sanitize_payload(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _sanitize_payload(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize_payload(item) for item in value]
    if isinstance(value, str):
        return redact_url(value)
    return value


def build_crawl_snapshot(
    *,
    listing_id: str,
    source_url: str,
    acquisition_path: str,
    fetched_at: str | None = None,
) -> dict[str, Any]:
    return {
        "acquisition_path": acquisition_path,
        "fetched_at": fetched_at or _utc_now(),
        "listing_id": listing_id,
        "snapshot_schema_version": SNAPSHOT_SCHEMA_VERSION,
        "source_url": redact_url(source_url),
    }


def save_raw_snapshot(
    *,
    data_dir: str | Path,
    listing_id: str,
    payload: dict[str, Any],
    source_url: str,
    acquisition_path: str,
    fetched_at: str | None = None,
) -> RawSnapshotPaths:
    paths = listing_snapshot_paths(data_dir, listing_id)
    _atomic_write_text(paths.listing_json, _json_text(_sanitize_payload(payload)))
    crawl = build_crawl_snapshot(
        listing_id=listing_id,
        source_url=source_url,
        acquisition_path=acquisition_path,
        fetched_at=fetched_at,
    )
    _atomic_write_text(paths.crawl_json, _json_text(crawl))
    return paths


def load_raw_snapshot(data_dir: str | Path, listing_id: str) -> dict[str, Any]:
    paths = listing_snapshot_paths(data_dir, listing_id)
    return json.loads(paths.listing_json.read_text(encoding="utf-8"))
