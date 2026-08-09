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
            raise SoarListingResponseError(
                "Soar listing response was not valid JSON."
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
