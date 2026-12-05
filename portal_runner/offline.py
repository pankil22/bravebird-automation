"""Offline tools: run the resolver against saved HTML, mutate saved HTML,
corrupt saved session state."""
from __future__ import annotations

import html as htmllib
import json
import random
import re
import string
import sys
import time
from pathlib import Path

from playwright.async_api import async_playwright

from .config import Settings
from .portals import get_portal
from .resolver import ElementNotFound, Resolver


# ---------------------------------------------------------------- resolve offline
async def resolve_offline(html_path: Path, target_set: str, settings: Settings) -> int:
    """``target_set`` is ``<portal>.<set>``, e.g. ``mock.statement_form``.
    Loads the HTML with every network request blocked and resolves each target."""
    portal_name, set_name = target_set.split(".", 1)
    targets = get_portal(portal_name).target_sets()[set_name]
    html = Path(html_path).read_text(encoding="utf-8")
    resolver = Resolver(default_timeout_ms=1500)
    resolver.begin_stage(f"offline:{Path(html_path).name}")
    missing = 0
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(**{**settings.launch_kwargs(), "headless": True})
        page = await browser.new_page()
        await page.route("**/*", lambda r: r.abort() if r.request.url.startswith("http") else r.continue_())
        await page.set_content(html, wait_until="load")
        await page.wait_for_timeout(200)  # srcdoc iframes
        print(f"\n{html_path}  ({len(page.frames) - 1} iframe(s))")
        print(f"{'target':28} {'strategy':10} {'frame':16} detail")
        for t in targets:
            try:
                await resolver.resolve(page, t)
                w = resolver.wins[-1]
                print(f"{t.key:28} {w['strategy']:10} {w['frame'][:16]:16} {w['detail']}")
            except ElementNotFound:
                missing += 1
                print(f"{t.key:28} {'MISSING':10}")
        await browser.close()
    print(f"\n{len(targets) - missing}/{len(targets)} targets found")
    return 1 if missing else 0


# ---------------------------------------------------------------- mutate
def mutate_html(src: str, seed: int = 7, iframe: bool = True, harsh: bool = False) -> str:
    """Apply the four mutations from the brief:
    1. rename every class (and drop ids) - selectors tied to them break
    2. shuffle the order of sibling elements inside forms
    3. wrap the form in an extra <div>
    4. move the form into an iframe (srcdoc), so it lives in another frame
    harsh=True also turns every <label> into a <span> and drops aria names, so
    role+name and label strategies lose their footing and the lower strategies
    (nearby text, structure) have to carry the lookup."""
    from bs4 import BeautifulSoup
    rnd = random.Random(seed)
    soup = BeautifulSoup(src, "html.parser")

    def rand_cls():
        return "x" + "".join(rnd.choice(string.ascii_lowercase + string.digits) for _ in range(6))

    # 1. classes renamed, ids renamed (keeping <label for> links intact)
    id_map = {}
    for el in soup.find_all(True):
        if el.get("class"):
            el["class"] = [rand_cls() for _ in el["class"]]
        if el.get("id"):
            id_map[el["id"]] = "i" + rand_cls()
            el["id"] = id_map[el["id"]]
    for lab in soup.find_all("label"):
        if lab.get("for") in id_map:
            lab["for"] = id_map[lab["for"]]

    if harsh:
        for lab in soup.find_all("label"):
            lab.name = "span"
            lab.attrs.pop("for", None)
        for el in soup.find_all(True):
            for a in ("aria-label", "aria-labelledby", "title"):
                el.attrs.pop(a, None)

    forms = soup.find_all("form")
    for form in forms:
        # 2. reorder siblings at every level inside the form
        for el in [form] + form.find_all(True):
            kids = [k for k in el.children if getattr(k, "name", None)]
            if len(kids) >= 2:
                for k in kids:
                    k.extract()
                rnd.shuffle(kids)
                for k in kids:
                    el.append(k)
        # 3. extra wrapper div
        wrapper = soup.new_tag("div", attrs={"class": rand_cls()})
        form.wrap(wrapper)
        # 4. into an iframe
        if iframe:
            styles = "".join(str(s) for s in soup.find_all("style"))
            inner = f"<!doctype html><html><head><meta charset=utf-8>{styles}</head><body>{wrapper}</body></html>"
            frame = soup.new_tag("iframe", attrs={"title": "embedded form", "style": "width:100%;height:500px",
                                                  "srcdoc": inner})
            wrapper.replace_with(frame)
    # iframes that already carry a srcdoc get the same treatment inside
    for fr in soup.find_all("iframe"):
        doc = fr.get("srcdoc")
        if doc and "<form" in doc and fr.get("title") != "embedded form":
            fr["srcdoc"] = mutate_html(doc, seed + 1, iframe=True, harsh=harsh)
    return str(soup)


# ---------------------------------------------------------------- corrupt state
def corrupt_state(path: Path, mode: str = "cookies") -> str:
    """cookies: keep valid JSON, scramble every cookie value (server no longer knows the session)
    truncate: cut the file in half (unparseable)
    expire:   mark every cookie as expired"""
    if not path.exists():
        raise SystemExit(f"no saved state at {path}")
    if mode == "truncate":
        data = path.read_bytes()
        path.write_bytes(data[: len(data) // 2])
        return "truncated"
    state = json.loads(path.read_text(encoding="utf-8"))
    for c in state.get("cookies", []):
        if mode == "expire":
            c["expires"] = time.time() - 3600
        else:
            c["value"] = "".join(random.choice(string.ascii_letters + string.digits) for _ in range(len(c["value"]) or 8))
    path.write_text(json.dumps(state), encoding="utf-8")
    return f"{mode}: {len(state.get('cookies', []))} cookies"
