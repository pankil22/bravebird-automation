"""Helpers shared by adapters: dependent selects, navigation clicks."""
from __future__ import annotations

import asyncio
import re
import time

from playwright.async_api import Locator, Page

from ..retry import FinalError, RetryableError
from .base import _raise_for_status


async def select_when_ready(select: Locator, wanted: str, timeout_ms: int = 10000) -> dict:
    """Pick ``wanted`` (matched against option value or visible text, case-insensitive)
    in a <select> whose options are filled in later by script (a dependent field).
    Waits until the select is enabled and the option exists. An option that never
    appears is a *final* error: the input asks for something the portal doesn't offer."""
    deadline = time.monotonic() + timeout_ms / 1000
    want = wanted.strip().lower()
    opts: list[dict] = []
    while time.monotonic() < deadline:
        info = await select.evaluate(
            "s => ({disabled: s.disabled, opts: [...s.options].map(o => ({value: o.value, text: o.text.trim()}))})")
        opts = [o for o in info["opts"] if o["value"]]
        if not info["disabled"]:
            for o in opts:
                if o["value"].lower() == want or o["text"].lower() == want:
                    await select.select_option(value=o["value"])
                    return {"selected": o, "options_available": len(opts)}
            if opts:  # loaded, but our value isn't there
                break
        await asyncio.sleep(0.2)
    if not opts:
        raise RetryableError(f"dependent options did not load in {timeout_ms} ms")
    raise FinalError(f"option '{wanted}' not offered; available: {[o['text'] for o in opts][:15]}")


async def click_and_wait(page: Page, locator: Locator, url_pattern: str | None = None, timeout_ms: int = 20000):
    """Click something that navigates; surface 5xx as retryable and 404 as final."""
    async with page.expect_navigation(timeout=timeout_ms, wait_until="domcontentloaded") as nav:
        await locator.click()
    resp = await nav.value
    _raise_for_status(resp, page.url)
    if url_pattern and not re.search(url_pattern, page.url):
        raise RetryableError(f"expected url matching {url_pattern}, got {page.url}")
    return resp
