"""Saved browser state (cookies + localStorage) per portal."""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("session")


@dataclass
class SessionCheck:
    valid: bool
    reasons: list[str] = field(default_factory=list)   # every signal that was checked, pass or fail


class SessionStore:
    def __init__(self, state_dir: Path, key: str):
        self.path = Path(state_dir) / f"{key}.json"

    def load(self) -> tuple[dict | None, str]:
        """Returns (storage_state, reason). A file that exists but cannot be
        used is treated exactly like a dead session."""
        if not self.path.exists():
            return None, "no saved state"
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return None, f"saved state unreadable ({type(exc).__name__})"
        if not isinstance(state, dict) or not isinstance(state.get("cookies"), list):
            return None, "saved state has no cookie list"
        now = time.time()
        live = [c for c in state["cookies"] if c.get("expires", -1) in (-1, None) or c["expires"] > now]
        if not live:
            return None, "all saved cookies expired"
        state["cookies"] = live
        return state, f"loaded {len(live)} cookies, saved {int(now - self.path.stat().st_mtime)}s ago"

    async def save(self, context) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        await context.storage_state(path=str(tmp))
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        log.info("session: state saved")

    def discard(self) -> None:
        if self.path.exists():
            self.path.replace(self.path.with_suffix(".stale.json"))
