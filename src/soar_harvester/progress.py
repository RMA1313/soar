from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(slots=True, frozen=True)
class ImageDownloadProgressState:
    listing_id: str
    filename: str
    content_type: str | None
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    status: str = "active"


@dataclass(slots=True, frozen=True)
class CatalogProgressState:
    total: int
    processed: int
    completed: int
    metadata_only: int
    failed: int
    skipped: int
    active: int
    elapsed_seconds: float
    rate_per_second: float
    eta_seconds: float | None


class ProgressReporter(Protocol):
    def catalog_started(self, total: int) -> None: ...

    def catalog_updated(self, state: CatalogProgressState) -> None: ...

    def catalog_finished(self, state: CatalogProgressState) -> None: ...

    def image_started(self, state: ImageDownloadProgressState) -> None: ...

    def image_updated(self, state: ImageDownloadProgressState) -> None: ...

    def image_finished(self, state: ImageDownloadProgressState) -> None: ...

    def image_failed(self, state: ImageDownloadProgressState, message: str) -> None: ...

    def image_skipped(self, state: ImageDownloadProgressState) -> None: ...

