from __future__ import annotations

import hashlib
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from soar_harvester.progress import ImageDownloadProgressState, ProgressReporter
from soar_harvester.settings import Settings

_CHUNK_SIZE = 1024 * 1024


class ImageDownloadError(RuntimeError):
    pass


class ImageDownloadNotFoundError(ImageDownloadError):
    pass


class ImageDownloadAuthError(ImageDownloadError):
    pass


class ImageDownloadResponseError(ImageDownloadError):
    pass


class ImageDownloadTimeoutError(ImageDownloadError):
    pass


@dataclass(slots=True, frozen=True)
class AssetSource:
    url: str
    requires_auth: bool = False


class AssetSourceKind(StrEnum):
    ORIGINAL_ASSET = "original_asset"
    LEGEND = "legend"
    PREVIEW = "preview"
    WMS_SERVICE = "wms_service"
    UNKNOWN = "unknown"


@dataclass(slots=True, frozen=True)
class ResolvedAssetSource:
    source: AssetSource | None
    status: str
    kind: AssetSourceKind = AssetSourceKind.UNKNOWN
    reason: str | None = None


class AssetClassification(StrEnum):
    ORIGINAL_IMAGE = "original_image"
    COG = "cog"
    TILE_LAYER = "tile_layer"
    WMS = "wms"
    WMTS = "wmts"
    EXTERNAL_TILE_LAYER = "external_tile_layer"
    METADATA_ONLY = "metadata_only"
    INACCESSIBLE = "inaccessible"
    NO_ORIGINAL_ASSET = "no_original_asset"
    UNKNOWN = "unknown"
    UNSUPPORTED_ASSET_TYPE = "unsupported_asset_type"


@dataclass(slots=True, frozen=True)
class DownloadedImageAsset:
    listing_id: str
    path: Path
    mime_type: str | None
    bytes_written: int
    sha256: str
    width: int | None
    height: int | None
    status: str


def inspect_downloaded_image(
    data_dir: str | Path, listing_id: str
) -> DownloadedImageAsset | None:
    image_dir = Path(data_dir) / "images" / listing_id
    matches = sorted(image_dir.glob("original.*"))
    if not matches:
        return None
    path = matches[0]
    mime_type = {
        ".gif": "image/gif",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".avif": "image/avif",
    }.get(path.suffix.lower())
    hasher = hashlib.sha256()
    prefix = bytearray()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_SIZE):
            hasher.update(chunk)
            if len(prefix) < 65536:
                prefix.extend(chunk[: 65536 - len(prefix)])
    dimensions = (
        None if mime_type is None else _parse_dimensions(mime_type, bytes(prefix))
    )
    return DownloadedImageAsset(
        listing_id=listing_id,
        path=path,
        mime_type=mime_type,
        bytes_written=path.stat().st_size,
        sha256=hasher.hexdigest(),
        width=None if dimensions is None else dimensions[0],
        height=None if dimensions is None else dimensions[1],
        status="existing",
    )


AuthCookieProvider = Callable[[], Awaitable[dict[str, str]]]
def resolve_original_asset_source(
    payload: dict[str, Any], listing_id: str
) -> AssetSource:
    for key in ("image_url", "original_image_url", "original_url"):
        value = payload.get(key)
        if isinstance(value, str) and value.startswith("http"):
            return AssetSource(
                url=value,
                requires_auth=any(token in value for token in ("token=", "signature=")),
            )
    return AssetSource(
        url=f"https://sp.soar.earth/listing-original/{listing_id}?subdomain=soar.earth",
        requires_auth=False,
    )


_ORIGINAL_DOWNLOADABLE_LISTING_TYPES = {"GIF", "IMAGE", "LO_FI"}
_SERVICE_BACKED_LISTING_TYPES = {
    "COG": AssetClassification.COG,
    "TILE_LAYER": AssetClassification.TILE_LAYER,
    "WMS": AssetClassification.WMS,
    "WMTS": AssetClassification.WMTS,
    "EXTERNAL_TILE_LAYER": AssetClassification.EXTERNAL_TILE_LAYER,
}
_TERMINAL_LISTING_TYPES = {
    "COLLECTION",
    "AUDIO",
    "VIDEO",
}


def _is_http_url(value: Any) -> bool:
    if not isinstance(value, str) or not value.startswith("http"):
        return False
    parsed = urlsplit(value)
    return bool(parsed.scheme and parsed.netloc)


def _listing_type(payload: dict[str, Any]) -> str | None:
    value = payload.get("listingType")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _likely_image_type(payload: dict[str, Any]) -> bool:
    filename = payload.get("filename")
    if not isinstance(filename, str):
        return False
    suffix = Path(filename).suffix.lower()
    return suffix in {".gif", ".png", ".jpg", ".jpeg", ".webp"}


def _classify_wms_asset(payload: dict[str, Any]) -> ResolvedAssetSource:
    for key in ("legendUrl", "legend_url", "previewUrl", "thumbnailUrl"):
        value = payload.get(key)
        if isinstance(value, str) and _is_http_url(value):
            kind = (
                AssetSourceKind.LEGEND
                if "legend" in key.lower()
                else AssetSourceKind.PREVIEW
            )
            return ResolvedAssetSource(
                source=None,
                status=AssetClassification.WMS.value,
                kind=kind,
                reason=key,
            )
    for key in ("serverUrl", "serviceUrl", "wmsUrl", "tileUrl"):
        value = payload.get(key)
        if isinstance(value, str) and _is_http_url(value):
            return ResolvedAssetSource(
                source=None,
                status=AssetClassification.WMS.value,
                kind=AssetSourceKind.WMS_SERVICE,
                reason=key,
            )
    for key in ("image_url", "original_image_url", "original_url"):
        value = payload.get(key)
        if isinstance(value, str) and _is_http_url(value):
            return ResolvedAssetSource(
                source=AssetSource(
                    url=value,
                    requires_auth=any(
                        token in value for token in ("token=", "signature=")
                    ),
                ),
                status=AssetClassification.ORIGINAL_IMAGE.value,
                kind=AssetSourceKind.ORIGINAL_ASSET,
                reason=key,
            )
    return ResolvedAssetSource(
        source=None,
        status=AssetClassification.NO_ORIGINAL_ASSET.value,
        kind=AssetSourceKind.UNKNOWN,
        reason="WMS",
    )


def resolve_listing_asset_source(
    payload: dict[str, Any], listing_id: str
) -> ResolvedAssetSource:
    for key in ("image_url", "original_image_url", "original_url"):
        value = payload.get(key)
        if isinstance(value, str) and _is_http_url(value):
            return ResolvedAssetSource(
                source=AssetSource(
                    url=value,
                    requires_auth=any(
                        token in value for token in ("token=", "signature=")
                    ),
                ),
                status=AssetClassification.ORIGINAL_IMAGE.value,
                kind=AssetSourceKind.ORIGINAL_ASSET,
            )

    listing_type = _listing_type(payload)
    accessible = bool(payload.get("isAccessibleToCurrentUser", True))
    premium_gated = bool(payload.get("isPremiumGated", False))
    if not accessible or premium_gated:
        return ResolvedAssetSource(
            source=None,
            status=AssetClassification.INACCESSIBLE.value,
            reason=listing_type,
        )
    if listing_type == "WMS":
        return _classify_wms_asset(payload)
    if listing_type in _ORIGINAL_DOWNLOADABLE_LISTING_TYPES:
        if not _likely_image_type(payload) and listing_type != "GIF":
            return ResolvedAssetSource(
                source=None,
                status=AssetClassification.UNKNOWN.value,
                reason=listing_type,
            )
        return ResolvedAssetSource(
            source=AssetSource(
                url=f"https://sp.soar.earth/listing-original/{listing_id}?subdomain=soar.earth",
                requires_auth=False,
            ),
            status=AssetClassification.ORIGINAL_IMAGE.value,
        )
    if listing_type in _SERVICE_BACKED_LISTING_TYPES:
        return ResolvedAssetSource(
            source=None,
            status=_SERVICE_BACKED_LISTING_TYPES[listing_type].value,
            reason=listing_type,
        )
    if listing_type in _TERMINAL_LISTING_TYPES:
        return ResolvedAssetSource(
            source=None,
            status=AssetClassification.METADATA_ONLY.value,
            reason=listing_type,
        )
    return ResolvedAssetSource(
        source=None,
        status=AssetClassification.UNKNOWN.value,
        reason=listing_type,
    )


def _guess_extension(mime_type: str) -> str | None:
    mapping = {
        "image/gif": "gif",
        "image/png": "png",
        "image/jpeg": "jpg",
        "image/jpg": "jpg",
        "image/webp": "webp",
        "image/avif": "avif",
    }
    return mapping.get(mime_type.lower())


def _parse_dimensions(mime_type: str, prefix: bytes) -> tuple[int, int] | None:
    if (
        mime_type == "image/gif"
        and len(prefix) >= 10
        and prefix.startswith((b"GIF87a", b"GIF89a"))
    ):
        return (
            int.from_bytes(prefix[6:8], "little"),
            int.from_bytes(prefix[8:10], "little"),
        )
    if (
        mime_type == "image/png"
        and len(prefix) >= 24
        and prefix.startswith(b"\x89PNG\r\n\x1a\n")
    ):
        return (
            int.from_bytes(prefix[16:20], "big"),
            int.from_bytes(prefix[20:24], "big"),
        )
    if mime_type in {"image/jpeg", "image/jpg"} and prefix.startswith(b"\xff\xd8"):
        return _jpeg_dimensions(prefix)
    if mime_type == "image/webp" and len(prefix) >= 30 and prefix.startswith(b"RIFF"):
        return _webp_dimensions(prefix)
    return None


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    i = 2
    size = len(data)
    while i + 9 < size:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB}:
            height = int.from_bytes(data[i + 5 : i + 7], "big")
            width = int.from_bytes(data[i + 7 : i + 9], "big")
            return width, height
        if marker == 0xD9:
            break
        if i + 4 > size:
            break
        segment_length = int.from_bytes(data[i + 2 : i + 4], "big")
        if segment_length < 2:
            break
        i += 2 + segment_length
    return None


def _webp_dimensions(data: bytes) -> tuple[int, int] | None:
    if data[8:12] != b"WEBP":
        return None
    chunk = data[12:16]
    if chunk == b"VP8 " and len(data) >= 30:
        width = int.from_bytes(data[26:28], "little") & 0x3FFF
        height = int.from_bytes(data[24:26], "little") & 0x3FFF
        return width, height
    if chunk == b"VP8L" and len(data) >= 25:
        b0, b1, b2, b3 = data[21:25]
        width = 1 + (((b1 & 0x3F) << 8) | b0)
        height = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
        return width, height
    if chunk == b"VP8X" and len(data) >= 30:
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return width, height
    return None


def _temp_path(final_path: Path) -> Path:
    return final_path.with_name(final_path.name + ".part")


async def _auth_headers_from_cookies(
    cookie_provider: AuthCookieProvider | None,
) -> dict[str, str]:
    if cookie_provider is None:
        return {}
    cookies = await cookie_provider()
    if not cookies:
        return {}
    header = "; ".join(f"{name}={value}" for name, value in cookies.items())
    return {"cookie": header}


async def _download_to_tempfile(
    *,
    client: httpx.AsyncClient,
    url: str,
    final_path: Path,
    headers: dict[str, str] | None = None,
    progress: ProgressReporter | None = None,
    listing_id: str,
    filename: str,
) -> tuple[Path, str, int, str, tuple[int, int] | None]:
    part_path = _temp_path(final_path)
    part_path.parent.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256()
    total = 0
    prefix = bytearray()
    mime_type: str | None = None
    success = False
    try:
        async with client.stream("GET", url, headers=headers) as response:
            if response.status_code == 404:
                raise ImageDownloadNotFoundError("Original image was not found.")
            if response.status_code in {401, 403}:
                raise ImageDownloadAuthError("Original image request was unauthorized.")
            if response.is_error:
                raise ImageDownloadResponseError(
                    f"Original image request failed with HTTP {response.status_code}."
                )
            mime_type = (response.headers.get("content-type") or "").split(";", 1)[0]
            mime_type = mime_type.strip().lower() or None
            if mime_type is None or not mime_type.startswith("image/"):
                raise ImageDownloadResponseError(
                    "Original asset response was not an image."
                )
            total_bytes: int | None = None
            content_length = response.headers.get("content-length")
            if content_length and content_length.isdigit():
                total_bytes = int(content_length)
            if progress is not None:
                progress.image_started(
                    ImageDownloadProgressState(
                        listing_id=listing_id,
                        filename=filename,
                        content_type=mime_type,
                        downloaded_bytes=0,
                        total_bytes=total_bytes,
                    )
                )
            with part_path.open("wb") as handle:
                async for chunk in response.aiter_bytes(_CHUNK_SIZE):
                    if not chunk:
                        continue
                    total += len(chunk)
                    hasher.update(chunk)
                    if len(prefix) < 65536:
                        prefix.extend(chunk[: 65536 - len(prefix)])
                    handle.write(chunk)
                    if progress is not None:
                        progress.image_updated(
                            ImageDownloadProgressState(
                                listing_id=listing_id,
                                filename=filename,
                                content_type=mime_type,
                                downloaded_bytes=total,
                                total_bytes=total_bytes,
                            )
                        )
        if total <= 0:
            raise ImageDownloadResponseError("Original image response was empty.")
        dimensions = _parse_dimensions(mime_type, bytes(prefix))
        extension = _guess_extension(mime_type)
        if extension is None:
            raise ImageDownloadResponseError(
                "Original image used an unsupported MIME type."
            )
        success = True
        return part_path, extension, total, hasher.hexdigest(), dimensions
    except httpx.TimeoutException as exc:
        raise ImageDownloadTimeoutError("Original image request timed out.") from exc
    except httpx.HTTPError as exc:
        raise ImageDownloadError("Original image request failed.") from exc
    finally:
        if not success and part_path.exists():
            part_path.unlink(missing_ok=True)


async def _finalize_download(
    *,
    part_path: Path,
    final_path: Path,
    extension: str,
) -> Path:
    target = final_path.with_suffix(f".{extension}")
    os.replace(part_path, target)
    return target


async def download_original_image(
    *,
    settings: Settings,
    listing_id: str,
    asset_source: AssetSource,
    client: httpx.AsyncClient,
    force: bool = False,
    cookie_provider: AuthCookieProvider | None = None,
    progress: ProgressReporter | None = None,
) -> DownloadedImageAsset:
    target_dir = Path(settings.data_dir) / "images" / listing_id
    target_dir.mkdir(parents=True, exist_ok=True)
    existing = sorted(target_dir.glob("original.*"))
    if existing and not force:
        asset = inspect_downloaded_image(settings.data_dir, listing_id)
        if asset is None:
            raise ImageDownloadError("Existing image file could not be inspected.")
        if progress is not None:
            progress.image_skipped(
                ImageDownloadProgressState(
                    listing_id=listing_id,
                    filename=asset.path.name,
                    content_type=asset.mime_type,
                    downloaded_bytes=asset.bytes_written,
                    total_bytes=asset.bytes_written,
                    status="skipped",
                )
            )
        return DownloadedImageAsset(
            listing_id=asset.listing_id,
            path=asset.path,
            mime_type=asset.mime_type,
            bytes_written=asset.bytes_written,
            sha256=asset.sha256,
            width=asset.width,
            height=asset.height,
            status="skipped",
        )

    base_path = target_dir / "original"
    filename = base_path.name
    part_path: Path | None = None
    try:
        headers = await _auth_headers_from_cookies(cookie_provider)
        part_path, extension, total, digest, dimensions = await _download_to_tempfile(
            client=client,
            url=asset_source.url,
            final_path=base_path,
            headers=headers or None,
            progress=progress,
            listing_id=listing_id,
            filename=filename,
        )
        final_path = await _finalize_download(
            part_path=part_path,
            final_path=base_path,
            extension=extension,
        )
        mime_type = {
            "gif": "image/gif",
            "png": "image/png",
            "jpg": "image/jpeg",
            "webp": "image/webp",
            "avif": "image/avif",
        }.get(extension)
        asset = DownloadedImageAsset(
            listing_id=listing_id,
            path=final_path,
            mime_type=mime_type,
            bytes_written=total,
            sha256=digest,
            width=None if dimensions is None else dimensions[0],
            height=None if dimensions is None else dimensions[1],
            status="downloaded",
        )
        if progress is not None:
            progress.image_finished(
                ImageDownloadProgressState(
                    listing_id=listing_id,
                    filename=asset.path.name,
                    content_type=asset.mime_type,
                    downloaded_bytes=asset.bytes_written,
                    total_bytes=asset.bytes_written,
                    status="downloaded",
                )
            )
        return asset
    except Exception as exc:
        if progress is not None:
            progress.image_failed(
                ImageDownloadProgressState(
                    listing_id=listing_id,
                    filename=base_path.name,
                    content_type=None,
                    downloaded_bytes=0,
                    total_bytes=None,
                    status="failed",
                ),
                str(exc),
            )
        raise
    finally:
        if part_path is not None and part_path.exists():
            part_path.unlink(missing_ok=True)
