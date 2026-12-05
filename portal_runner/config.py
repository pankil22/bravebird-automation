"""Settings from environment variables (and an optional .env file)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Minimal .env loader (KEY=VALUE lines); real env vars win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip().strip('"').strip("'")
        os.environ.setdefault(k.strip(), v)


def _bool(v: str | None, default: bool) -> bool:
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    headless: bool = True
    browser_executable: str | None = None
    browser_channel: str | None = None
    proxy: str | None = None
    state_dir: Path = ROOT / "state"
    runs_dir: Path = ROOT / "runs"
    nav_timeout_ms: int = 20000
    resolve_timeout_ms: int = 8000
    slow_mo: int = 0
    save_html: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        e = os.environ
        return cls(
            headless=_bool(e.get("HEADLESS"), True),
            browser_executable=e.get("BROWSER_EXECUTABLE") or None,
            browser_channel=e.get("BROWSER_CHANNEL") or None,
            proxy=e.get("PROXY_SERVER") or None,
            state_dir=Path(e.get("STATE_DIR", ROOT / "state")),
            runs_dir=Path(e.get("RUNS_DIR", ROOT / "runs")),
            nav_timeout_ms=int(e.get("NAV_TIMEOUT_MS", 20000)),
            resolve_timeout_ms=int(e.get("RESOLVE_TIMEOUT_MS", 8000)),
            slow_mo=int(e.get("SLOW_MO_MS", 0)),
            save_html=_bool(e.get("SAVE_HTML"), False),
        )

    def launch_kwargs(self) -> dict:
        kw: dict = {"headless": self.headless, "slow_mo": self.slow_mo}
        if self.browser_executable:
            kw["executable_path"] = self.browser_executable
        elif self.browser_channel:
            kw["channel"] = self.browser_channel
        if self.proxy:
            kw["proxy"] = {"server": self.proxy}
        return kw
