"""Portal adapter interface and the per-run context adapters work with."""
from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable

from playwright.async_api import BrowserContext, Download, Page

from ..otp import CodeProvider
from ..resolver import Resolver, Target
from ..retry import FinalError
from ..session import SessionCheck

if TYPE_CHECKING:
    from ..config import Settings

log = logging.getLogger("portal")


@dataclass
class Stage:
    key: str
    fn: Callable[["RunContext"], Awaitable[None]]
    attempts: int = 3


@dataclass
class RunContext:
    settings: "Settings"
    inputs: dict
    run_dir: Path
    resolver: Resolver
    context: BrowserContext | None = None
    page: Page | None = None
    stage: str = ""
    console: list[str] = field(default_factory=list)
    pages_visited: list[dict] = field(default_factory=list)
    captured: list[dict] = field(default_factory=list)
    notes: dict = field(default_factory=dict)
    t0: float = field(default_factory=time.perf_counter)
    shared: dict = field(default_factory=dict)   # adapter scratch space between stages

    # ---------------------------------------------------------- tracking
    def attach(self, context: BrowserContext) -> None:
        self.context = context
        context.on("page", self._attach_page)
        for p in context.pages:
            self._attach_page(p)

    def _attach_page(self, page: Page) -> None:
        def on_nav(frame):
            kind = "page" if frame == page.main_frame else "iframe"
            url = frame.url
            if not url or url == "about:blank" or url.startswith("about:srcdoc"):
                return
            last = self.pages_visited[-1] if self.pages_visited else None
            if last and last["url"] == url and last["kind"] == kind:
                return
            self.pages_visited.append({"stage": self.stage, "kind": kind, "url": url,
                                       "t_ms": round((time.perf_counter() - self.t0) * 1000)})
        page.on("framenavigated", on_nav)
        page.on("console", lambda m: self.console.append(f"[{m.type}] {m.text}"))
        page.on("pageerror", lambda e: self.console.append(f"[pageerror] {e}"))

    def open_pages(self) -> list[Page]:
        return list(self.context.pages) if self.context else []

    # ---------------------------------------------------------- helpers
    async def resolve(self, target: Target, page: Page | None = None, timeout_ms: int | None = None):
        return await self.resolver.resolve(page or self.page, target, timeout_ms)

    async def goto(self, url: str, page: Page | None = None):
        p = page or self.page
        resp = await p.goto(url, wait_until="domcontentloaded", timeout=self.settings.nav_timeout_ms)
        _raise_for_status(resp, url)
        return resp

    def _files_dir(self) -> Path:
        d = self.run_dir / "files"
        d.mkdir(parents=True, exist_ok=True)
        return d

    async def save_download(self, download: Download, method: str, source_url: str | None) -> Path:
        failure = await download.failure()
        if failure:
            raise FinalError(f"download failed: {failure}")
        name = _safe_name(download.suggested_filename or "download.bin")
        path = self._files_dir() / name
        await download.save_as(str(path))
        self._record_file(path, method, source_url or download.url)
        return path

    async def print_pdf(self, page: Page, name: str) -> Path:
        path = self._files_dir() / _safe_name(name)
        await page.emulate_media(media="print")
        await page.pdf(path=str(path), format="A4", print_background=True)
        self._record_file(path, "print_to_pdf", page.url)
        return path

    def save_bytes(self, data: bytes, name: str, method: str, source_url: str) -> Path:
        path = self._files_dir() / _safe_name(name)
        path.write_bytes(data)
        self._record_file(path, method, source_url)
        return path

    def _record_file(self, path: Path, method: str, source_url: str) -> None:
        data = path.read_bytes()
        self.captured.append({
            "path": str(path.relative_to(self.run_dir)), "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), "method": method, "source_url": source_url,
            "stage": self.stage})
        log.info("captured %s (%d bytes) via %s", path.name, len(data), method)


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9 ._()-]", "_", name).strip() or "file"


def _raise_for_status(resp, url: str) -> None:
    from ..retry import RetryableError
    if resp is None:
        return
    if resp.status >= 500 or resp.status == 429:
        raise RetryableError(f"HTTP {resp.status} for {url}")
    if resp.status in (404, 410):
        raise FinalError(f"HTTP {resp.status} for {url} (does the input point at something that exists?)")


class Portal:
    """Subclass per portal. Keep navigation knowledge here; keep the runner generic."""
    name = "base"
    mask_selectors: list[str] = []

    def __init__(self, inputs: dict, env: dict):
        self.inputs = inputs
        self.env = env

    @property
    def state_key(self) -> str:
        return self.name

    def secrets(self) -> list[tuple[str, str]]:
        """(value, label) pairs to register with the redactor before anything runs."""
        return []

    def code_provider(self) -> CodeProvider:
        raise NotImplementedError

    async def check_session(self, ctx: RunContext) -> SessionCheck:
        raise NotImplementedError

    async def login(self, ctx: RunContext, provider: CodeProvider) -> None:
        raise NotImplementedError

    def stages(self) -> list[Stage]:
        raise NotImplementedError

    @classmethod
    def target_sets(cls) -> dict[str, list[Target]]:
        """Named groups of targets, used by the offline resolver check."""
        return {}


def require(env: dict, key: str) -> str:
    v = env.get(key)
    if not v:
        raise FinalError(f"missing environment variable {key} (see .env.example)")
    return v
