"""Evidence bundle written on a final failure, plus HTML snapshots.

Bundle (runs/<run>/evidence/<stage>/):
  screenshot.png   - after masking inputs and every registered secret on screen
  page.html        - main document with iframes inlined, redacted
  frame-N.html     - each child frame, redacted
  url.txt          - redacted URL of every open page
  console.log      - redacted console + page errors
  failure.json     - stage key, error, attempt history, resolver attempts
"""
from __future__ import annotations

import html as htmllib
import json
import logging
import re
import traceback
from pathlib import Path

from playwright.async_api import Page

from .redact import REDACTOR

log = logging.getLogger("evidence")

_MASK_JS = """
(secrets) => {
  const esc = s => s.replace(/[.*+?^${}()|[\\]\\\\]/g, '\\\\$&');
  const rx = secrets.length ? new RegExp(secrets.map(esc).join('|'), 'gi') : null;
  for (const el of document.querySelectorAll('input, textarea')) {
    const t = (el.type || '').toLowerCase();
    if (t === 'hidden' || t === 'checkbox' || t === 'radio' || t === 'submit' || t === 'button') continue;
    if (el.value) el.value = '•'.repeat(Math.min(8, el.value.length));
  }
  if (!rx) return;
  const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
  let n; while ((n = walker.nextNode())) { if (rx.test(n.nodeValue)) { rx.lastIndex = 0; n.nodeValue = n.nodeValue.replace(rx, '████'); } }
  for (const el of document.querySelectorAll('[title],[aria-label],[alt]'))
    for (const a of ['title','aria-label','alt']) { const v = el.getAttribute(a); if (v && rx.test(v)) { rx.lastIndex = 0; el.setAttribute(a, v.replace(rx, '****')); } }
}
"""


async def snapshot_html(page: Page, strip_scripts: bool = True) -> str:
    """Main document with each iframe's current DOM inlined as ``srcdoc`` so the
    snapshot replays offline (used for fixtures and evidence)."""
    content = await page.content()
    for frame in page.main_frame.child_frames:
        try:
            el = await frame.frame_element()
            outer = await el.evaluate("e => e.outerHTML")
            inner = await frame.content()
            if strip_scripts:
                inner = _strip_scripts(inner)
            tag_open = outer.split(">", 1)[0]
            tag_open = re.sub(r'\ssrc="[^"]*"', "", tag_open)
            replacement = f'{tag_open} srcdoc="{htmllib.escape(inner, quote=True)}"></iframe>'
            content = content.replace(outer, replacement, 1)
        except Exception:  # noqa: BLE001 - best effort
            continue
    return _strip_scripts(content) if strip_scripts else content


def _strip_scripts(h: str) -> str:
    return re.sub(r"<script\b[^>]*>.*?</script>", "", h, flags=re.S | re.I)


async def write_bundle(run_dir: Path, stage_key: str, page: Page | None, exc: BaseException,
                       history: list, resolver_attempts: list, console: list[str], open_pages: list[Page],
                       mask_selectors: list[str] | None = None) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", stage_key)
    out = run_dir / "evidence" / safe
    out.mkdir(parents=True, exist_ok=True)
    failure = {
        "stage": stage_key,
        "error_type": type(exc).__name__,
        "error": REDACTOR.scrub(str(exc)),
        "retryable": getattr(exc, "retryable", None),
        "attempts": [REDACTOR.scrub_obj(h.__dict__ if hasattr(h, "__dict__") else h) for h in history],
        "resolver_attempts": REDACTOR.scrub_obj(resolver_attempts),
        "traceback": REDACTOR.scrub("".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-4000:]),
    }
    (out / "failure.json").write_text(json.dumps(failure, indent=2), encoding="utf-8")
    (out / "console.log").write_text("\n".join(REDACTOR.scrub(c) for c in console) + "\n", encoding="utf-8")
    urls = [REDACTOR.scrub_url(p.url) for p in open_pages if not p.is_closed()]
    (out / "url.txt").write_text("\n".join(urls) + "\n", encoding="utf-8")

    if page is not None and not page.is_closed():
        try:
            html = await snapshot_html(page, strip_scripts=False)
            (out / "page.html").write_text(REDACTOR.scrub_html(html), encoding="utf-8")
            for i, fr in enumerate(page.main_frame.child_frames):
                try:
                    (out / f"frame-{i}.html").write_text(REDACTOR.scrub_html(await fr.content()), encoding="utf-8")
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            log.warning("evidence: html capture failed: %s", e)
        try:
            secrets = REDACTOR.secrets()
            for fr in page.frames:
                try:
                    await fr.evaluate(_MASK_JS, secrets)
                except Exception:  # noqa: BLE001
                    pass
            masks = [page.locator(s) for s in (mask_selectors or [])]
            await page.screenshot(path=str(out / "screenshot.png"), full_page=True, mask=masks, mask_color="#222")
        except Exception as e:  # noqa: BLE001
            log.warning("evidence: screenshot failed: %s", e)
    log.error("evidence bundle written: %s", out)
    return out
