from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from soar_harvester.inspect_redact import redact_url
from soar_harvester.settings import Settings


@dataclass(slots=True)
class CapturedResponse:
    url: str
    status: int
    headers: dict[str, str]
    json: dict[str, Any] | None
    content_type: str | None


CaptureHandler = Callable[[Any], Awaitable[Any]]


def session_dir(settings: Settings) -> Path:
    return Path(settings.playwright_profile_dir)


async def with_persistent_context(settings: Settings, handler: CaptureHandler) -> Any:
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=str(session_dir(settings)),
            headless=settings.headless,
        )
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            return await handler(page)
        finally:
            await context.close()


async def capture_response(response: Any) -> CapturedResponse:
    headers = {key.lower(): value for key, value in response.headers.items()}
    content_type = headers.get("content-type")
    payload: dict[str, Any] | None = None
    if content_type and "json" in content_type:
        try:
            payload = await response.json()
        except Exception:
            payload = None
    return CapturedResponse(
        url=redact_url(response.url),
        status=response.status,
        headers=headers,
        json=payload,
        content_type=content_type,
    )
