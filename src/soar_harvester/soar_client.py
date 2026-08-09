from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

from soar_harvester.inspect_models import SoarListingResult
from soar_harvester.inspect_parse import parse_listing_payload


class SoarClientError(RuntimeError):
    pass


class SoarListingNotFoundError(SoarClientError):
    pass


class SoarListingAuthError(SoarClientError):
    pass


class SoarListingResponseError(SoarClientError):
    pass


class SoarListingTimeoutError(SoarClientError):
    pass


def _response_preview(response: httpx.Response, *, limit: int = 240) -> str:
    try:
        text = response.text
    except Exception:
        return "<unreadable>"
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return f"{compact[:limit]}..."


def _is_auth_like_html(response: httpx.Response) -> bool:
    content_type = response.headers.get("content-type", "").lower()
    if "text/html" not in content_type:
        return False
    preview = _response_preview(response, limit=800).lower()
    return any(
        token in preview
        for token in (
            "sign in",
            "signin",
            "log in",
            "login",
            "session expired",
            "unauthorized",
            "forbidden",
            "cloudflare",
            "access denied",
        )
    )


@dataclass(slots=True)
class SoarClient:
    base_url: str
    timeout: float = 15.0
    transport: httpx.AsyncBaseTransport | None = None
    _client: httpx.AsyncClient = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._client = httpx.AsyncClient(
            base_url=self.base_url.rstrip("/"),
            timeout=httpx.Timeout(self.timeout),
            follow_redirects=True,
            transport=self.transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def fetch_listing(self, listing_id: str) -> SoarListingResult:
        try:
            response = await self._client.get(f"/v1/listings/{listing_id}")
        except httpx.TimeoutException as exc:
            raise SoarListingTimeoutError("Soar listing request timed out.") from exc
        except httpx.HTTPError as exc:
            raise SoarClientError("Soar listing request failed.") from exc

        if response.status_code == 404:
            raise SoarListingNotFoundError(f"Listing {listing_id} was not found.")
        if response.status_code in {401, 403}:
            raise SoarListingAuthError("Soar listing request was unauthorized.")
        if response.is_error:
            raise SoarListingResponseError(
                f"Soar listing request failed with HTTP {response.status_code}."
            )

        try:
            payload = response.json()
        except ValueError as exc:
            content_type = response.headers.get("content-type")
            preview = _response_preview(response)
            if _is_auth_like_html(response):
                raise SoarListingAuthError(
                    "Soar listing response looked like an auth/session page "
                    f"(status={response.status_code}, content_type={content_type!r})."
                ) from exc
            raise SoarListingResponseError(
                "Soar listing response was not valid JSON "
                f"(status={response.status_code}, content_type={content_type!r}, "
                f"body_preview={preview!r})."
            ) from exc

        if not isinstance(payload, dict):
            raise SoarListingResponseError(
                "Soar listing response must be a JSON object."
            )

        observation = parse_listing_payload(
            listing_id=listing_id, payload=payload, source="api/network"
        )
        return SoarListingResult(
            observation=observation,
            raw_payload=payload,
            source="api",
        )

    async def __aenter__(self) -> SoarClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()
