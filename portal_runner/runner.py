"""Generic runner: session restore -> (login) -> portal stages -> manifest."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path

from playwright.async_api import async_playwright

from .config import Settings
from .evidence import snapshot_html, write_bundle
from .portals import get_portal
from .portals.base import RunContext
from .redact import REDACTOR, setup_logging
from .resolver import ElementNotFound, Resolver
from .retry import RetryOutcome, RetryPolicy, with_retry
from .session import SessionStore

log = logging.getLogger("runner")


class StageFailed(Exception):
    def __init__(self, key: str, exc: BaseException, bundle: Path):
        super().__init__(f"stage {key} failed: {exc}")
        self.key, self.exc, self.bundle = key, exc, bundle


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


async def run_one(input_path: str | Path, settings: Settings) -> int:
    input_path = Path(input_path)
    inputs = json.loads(input_path.read_text(encoding="utf-8"))
    portal = get_portal(inputs["portal"])(inputs, dict(os.environ))
    for value, label in portal.secrets():
        REDACTOR.register(value, label)

    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + f"-{portal.name}-{secrets.token_hex(2)}"
    run_dir = settings.runs_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    handler = setup_logging(run_dir / "run.log")
    log.info("run %s: portal=%s input=%s", run_id, portal.name, input_path.name)

    resolver = Resolver(settings.resolve_timeout_ms)
    ctx = RunContext(settings=settings, inputs=inputs, run_dir=run_dir, resolver=resolver)
    store = SessionStore(settings.state_dir, portal.state_key)
    manifest: dict = {
        "run_id": run_id, "portal": portal.name, "input_file": str(input_path),
        "inputs": inputs, "started_at": _iso(), "status": "running",
        "session": {}, "stages": [], "pages_visited": [], "captured_files": [],
        "resolver_wins": [], "notes": {}, "evidence": None,
    }

    async def stage(key: str, fn, attempts: int = 3):
        resolver.begin_stage(key)
        ctx.stage = key
        outcome = RetryOutcome()
        started, t0 = _iso(), time.perf_counter()
        try:
            result = await with_retry(lambda _a: fn(ctx), RetryPolicy(attempts=attempts), outcome, key)
        except Exception as exc:  # noqa: BLE001
            ms = round((time.perf_counter() - t0) * 1000)
            ra = resolver.attempts_as_dicts()
            if isinstance(exc, ElementNotFound):
                ra = ra or [a.__dict__ for a in exc.attempts]
            bundle = await write_bundle(run_dir, key, ctx.page, exc, outcome.history, ra,
                                        ctx.console, ctx.open_pages(), portal.mask_selectors)
            manifest["stages"].append({"key": key, "status": "failed", "started_at": started, "duration_ms": ms,
                                       "attempts": len(outcome.history), "history": [h.__dict__ for h in outcome.history]})
            raise StageFailed(key, exc, bundle) from exc
        ms = round((time.perf_counter() - t0) * 1000)
        manifest["stages"].append({"key": key, "status": "ok", "started_at": started, "duration_ms": ms,
                                   "attempts": len(outcome.history) + 1,
                                   "history": [h.__dict__ for h in outcome.history]})
        log.info("stage %-24s ok in %6d ms", key, ms)
        if settings.save_html and ctx.page and not ctx.page.is_closed():
            try:
                (run_dir / "html").mkdir(exist_ok=True)
                html = REDACTOR.scrub_html(await snapshot_html(ctx.page))
                (run_dir / "html" / f"{key}.html").write_text(html, encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
        return result

    status, code = "failed", 1
    t_run = time.perf_counter()
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(**settings.launch_kwargs())

        async def new_context(state=None):
            c = await browser.new_context(storage_state=state, accept_downloads=True,
                                          viewport={"width": 1280, "height": 900}, locale="en-US")
            c.set_default_timeout(settings.nav_timeout_ms)
            ctx.attach(c)
            ctx.page = await c.new_page()
            return c

        async def restore(_ctx):
            state, reason = store.load()
            manifest["session"] = {"saved_state": state is not None, "load": reason}
            if ctx.context:
                await ctx.context.close()
            await new_context(state)
            if state is None:
                manifest["session"].update(reused=False, check="skipped")
                log.info("session: %s -> full login", reason)
                return
            check = await portal.check_session(ctx)
            manifest["session"].update(reused=check.valid, check="valid" if check.valid else "dead",
                                       signals=check.reasons)
            if check.valid:
                log.info("session: reused saved state (%s)", "; ".join(check.reasons))
                return
            log.warning("session: saved state is dead (%s) -> full login", "; ".join(check.reasons))
            store.discard()
            await ctx.context.close()
            await new_context(None)

        async def login(_ctx):
            await portal.login(ctx, portal.code_provider())

        async def save(_ctx):
            await store.save(ctx.context)

        try:
            await stage("session.restore", restore, attempts=2)
            if not manifest["session"].get("reused"):
                await stage("auth.login", login, attempts=2)
                await stage("session.save", save, attempts=1)
            for st in portal.stages():
                await stage(st.key, st.fn, st.attempts)
            status, code = "success", 0
        except StageFailed as sf:
            manifest["failed_stage"] = sf.key
            manifest["error"] = f"{type(sf.exc).__name__}: {sf.exc}"
            manifest["evidence"] = str(sf.bundle.relative_to(run_dir))
            log.error("run failed at %s: %s", sf.key, sf.exc)
        finally:
            manifest.update(status=status, finished_at=_iso(),
                            total_ms=round((time.perf_counter() - t_run) * 1000),
                            pages_visited=ctx.pages_visited, captured_files=ctx.captured,
                            resolver_wins=resolver.wins, notes=ctx.notes)
            (run_dir / "manifest.json").write_text(json.dumps(REDACTOR.scrub_obj(manifest), indent=2), encoding="utf-8")
            if ctx.context:
                await ctx.context.close()
            await browser.close()
    log.info("run %s: %s in %d ms -> %s", run_id, status.upper(), manifest["total_ms"], run_dir / "manifest.json")
    if handler:
        logging.getLogger().removeHandler(handler)
        handler.close()
    return code


async def run_many(paths: list[str], settings: Settings) -> int:
    """Extra credit: several portals/inputs at once, one browser each."""
    codes = await asyncio.gather(*(run_one(p, settings) for p in paths))
    return max(codes)
