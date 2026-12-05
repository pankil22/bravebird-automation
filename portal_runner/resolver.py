"""Resilient element resolver.

No step depends on one selector. Each ``Target`` describes an element several
ways; the resolver tries them in a fixed order across *every frame* on the
page and returns the first strategy that yields exactly one (visible) match:

    1. role + accessible name   (what a screen reader sees; survives markup churn)
    2. label                    (form contract with the user; survives layout churn)
    3. nearby text              (visible text next to the control, in the same container)
    4. structure                (tag/attribute shape: input[type=password], autocomplete, name=)
    5. id / class               (last: most likely to be renamed by a front-end build)

Ambiguous matches (count > 1 with more than one visible) are rejected and the
next strategy is tried, so a vague name never silently picks the wrong field.
Every attempt is recorded; the winner is logged. Works on a live page and on
saved HTML loaded with ``page.set_content`` (see ``offline.py``).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Pattern, Union

from playwright.async_api import Frame, Locator, Page

from .retry import RetryableError

log = logging.getLogger("resolver")

Text = Union[str, Pattern[str], None]
STRATEGIES = ("role", "label", "near_text", "structure", "css")

# control kinds for the near-text strategy
_KINDS = {
    "input": "input[not(@type='hidden') and not(@type='submit') and not(@type='button')]",
    "textbox": "*[self::input[not(@type) or @type='text' or @type='email' or @type='search' or @type='tel' or @type='number'] or self::textarea]",
    "password": "input[@type='password']",
    "select": "select",
    "textarea": "textarea",
    "button": "*[self::button or self::input[@type='submit' or @type='button'] or self::a[@role='button']]",
    "link": "a",
    "checkbox": "input[@type='checkbox']",
    "radio": "input[@type='radio']",
    "any": "*[self::input[not(@type='hidden')] or self::select or self::textarea or self::button]",
}


@dataclass
class Target:
    key: str
    role: str | None = None
    name: Text = None
    label: Text = None
    near_text: Text = None
    near_kind: str = "input"
    structure: list[str] = field(default_factory=list)
    css: list[str] = field(default_factory=list)
    require_visible: bool = True

    def with_name(self, name: Text, key_suffix: str = "") -> "Target":
        """Copy with a run-time accessible name (e.g. the account chosen in the input JSON)."""
        d = dict(self.__dict__)
        d["name"] = name
        d["key"] = self.key + (f"[{key_suffix}]" if key_suffix else "")
        return Target(**d)


@dataclass
class Attempt:
    target: str
    strategy: str
    detail: str
    frame: str
    count: int
    outcome: str  # won | none | ambiguous | error | skipped


class ElementNotFound(RetryableError):
    def __init__(self, target: str, attempts: list[Attempt]):
        super().__init__(f"element '{target}' not found by any strategy ({len(attempts)} attempts)")
        self.target = target
        self.attempts = attempts


def _desc(t: Text) -> str:
    if not hasattr(t, "pattern"):
        return repr(t)
    p = t.pattern
    m = re.fullmatch(r"\^\\s\*(.*)\\s\*\$", p)
    return repr(re.sub(r"\\(.)", r"\1", m.group(1))) if m else f"/{p}/i"


def _xpath_literal(s: str) -> str:
    if "'" not in s:
        return f"'{s}'"
    if '"' not in s:
        return f'"{s}"'
    return "concat(" + ", \"'\", ".join(f"'{p}'" for p in s.split("'")) + ")"


class Resolver:
    def __init__(self, default_timeout_ms: int = 8000):
        self.default_timeout_ms = default_timeout_ms
        self.attempts: list[Attempt] = []      # attempts of the current stage (for evidence)
        self.wins: list[dict] = []             # every winning strategy (for the manifest)
        self.stage: str = ""

    def begin_stage(self, key: str) -> None:
        self.stage = key
        self.attempts = []

    # ------------------------------------------------------------ builders
    def _candidates(self, scope: Frame, t: Target, strategy: str) -> list[tuple[str, Locator]]:
        out: list[tuple[str, Locator]] = []
        if strategy == "role" and t.role:
            kw = {}
            if t.name is not None:
                kw["name"] = t.name
            out.append((f"role={t.role} name={_desc(t.name)}", scope.get_by_role(t.role, **kw)))
        elif strategy == "label" and t.label is not None:
            out.append((f"label={_desc(t.label)}", scope.get_by_label(t.label)))
        elif strategy == "near_text" and t.near_text is not None:
            kind = _KINDS.get(t.near_kind, t.near_kind)
            anchor = scope.get_by_text(t.near_text)
            # nearest ancestor that contains such a control - if it contains exactly one, that's ours.
            # Order-independent, so it survives reordered siblings and added wrappers.
            out.append((f"near_text={_desc(t.near_text)} (container)",
                        anchor.locator(f"xpath=ancestor-or-self::*[.//{kind}][1][count(.//{kind})=1]//{kind}")))
            out.append((f"near_text={_desc(t.near_text)} (following)",
                        anchor.locator(f"xpath=following::{kind}[1]")))
        elif strategy == "structure":
            for sel in t.structure:
                out.append((f"structure={sel}", scope.locator(sel)))
        elif strategy == "css":
            for sel in t.css:
                out.append((f"css={sel}", scope.locator(sel)))
        return out

    async def _pick(self, loc: Locator, require_visible: bool) -> tuple[int, Locator | None, str]:
        n = await loc.count()
        if n == 0:
            return 0, None, "none"
        if n == 1:
            if require_visible and not await loc.first.is_visible():
                # hidden native inputs behind custom widgets (radio, file) are still usable
                tag = await loc.first.evaluate("e => (e.tagName + ':' + (e.type||'')).toLowerCase()")
                if not tag.startswith(("input:radio", "input:checkbox", "input:file", "select")):
                    return 1, None, "hidden"
            return 1, loc.first, "won"
        visible = [i for i in range(min(n, 20)) if await loc.nth(i).is_visible()]
        if len(visible) == 1:
            return n, loc.nth(visible[0]), "won"
        # several identical-looking matches: when they are the *same* element reached twice, fine
        return n, None, "ambiguous"

    # ------------------------------------------------------------ resolve
    async def resolve(self, page: Page, t: Target, timeout_ms: int | None = None) -> Locator:
        deadline = time.monotonic() + (timeout_ms or self.default_timeout_ms) / 1000
        round_no = 0
        while True:
            round_no += 1
            round_attempts: list[Attempt] = []
            for strategy in STRATEGIES:
                for frame in page.frames:
                    fname = "main" if frame == page.main_frame else (frame.name or frame.url[:80] or "iframe")
                    for detail, loc in self._candidates(frame, t, strategy):
                        try:
                            n, chosen, outcome = await self._pick(loc, t.require_visible)
                        except Exception as exc:  # detached frame, bad selector...
                            round_attempts.append(Attempt(t.key, strategy, detail, fname, 0, f"error:{type(exc).__name__}"))
                            continue
                        round_attempts.append(Attempt(t.key, strategy, detail, fname, n, outcome))
                        if chosen is not None:
                            self.attempts.extend(round_attempts)
                            self.wins.append({"stage": self.stage, "target": t.key, "strategy": strategy,
                                              "detail": detail, "frame": fname, "round": round_no})
                            log.info("resolver: %-22s -> %-9s %s [frame=%s]", t.key, strategy, detail, fname)
                            return chosen
            if time.monotonic() >= deadline:
                self.attempts.extend(round_attempts)
                log.warning("resolver: %s not found after %d rounds", t.key, round_no)
                raise ElementNotFound(t.key, round_attempts)
            await asyncio.sleep(0.25)

    def attempts_as_dicts(self) -> list[dict]:
        return [asdict(a) for a in self.attempts]


def rx(text: str) -> Pattern[str]:
    """Case-insensitive whole-string match, tolerant of surrounding whitespace."""
    return re.compile(rf"^\s*{re.escape(text)}\s*$", re.I)
