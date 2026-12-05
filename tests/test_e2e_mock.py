"""End-to-end against the bundled mock portal: the evaluation table from the brief.

Runs a real browser. Uses a temporary state/runs directory and its own mock
server on a free port.
"""
import asyncio
import json
import socket
import threading
from pathlib import Path
from urllib.request import urlopen

import pytest

from mock_portal import server as mock
from portal_runner.config import Settings
from portal_runner.offline import corrupt_state, mutate_html, resolve_offline
from portal_runner.runner import run_one

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def portal():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    httpd = mock.serve(port)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{port}"
    httpd.shutdown()


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    d = tmp_path_factory.mktemp("run")
    s = Settings.from_env()
    s.state_dir, s.runs_dir = d / "state", d / "runs"
    return s, d


def _input(tmp: Path, base: str, name: str, **stmt) -> Path:
    data = {"portal": "mock", "base_url": base, "account": stmt.pop("account", "Everyday Checking"),
            "statement": {"type": "Monthly", "period": "2026-10", "format": "PDF", **stmt}}
    p = tmp / f"{name}.json"
    p.write_text(json.dumps(data))
    return p


def _last_manifest(runs: Path) -> dict:
    latest = sorted(runs.iterdir())[-1]
    return json.loads((latest / "manifest.json").read_text())


def test_evaluation_table(portal, env):
    settings, tmp = env
    inp = _input(tmp, portal, "base")

    # 1. no saved state -> full login, document, manifest
    assert asyncio.run(run_one(inp, settings)) == 0
    m1 = _last_manifest(settings.runs_dir)
    assert m1["session"]["reused"] is False and m1["captured_files"]
    assert {s["key"] for s in m1["stages"]} >= {"auth.login", "form.fill", "capture.document"}

    # 2. run again -> no login page, same document, faster
    assert asyncio.run(run_one(inp, settings)) == 0
    m2 = _last_manifest(settings.runs_dir)
    assert m2["session"]["reused"] is True
    assert not any("/login" in p["url"] for p in m2["pages_visited"])
    assert m2["captured_files"][0]["sha256"] == m1["captured_files"][0]["sha256"]
    assert m2["total_ms"] < m1["total_ms"]

    # 3. corrupt saved state -> dead session detected, full login, success
    corrupt_state(settings.state_dir / "mock.json", "cookies")
    assert asyncio.run(run_one(inp, settings)) == 0
    m3 = _last_manifest(settings.runs_dir)
    assert m3["session"]["check"] == "dead" and any("auth.login" == s["key"] for s in m3["stages"])

    # 4. different input -> different document, no code change
    alt = _input(tmp, portal, "alt", account="High-Yield Savings", type="Annual summary", period="2024")
    assert asyncio.run(run_one(alt, settings)) == 0
    m4 = _last_manifest(settings.runs_dir)
    assert m4["captured_files"][0]["sha256"] != m1["captured_files"][0]["sha256"]

    # 6. break a step -> evidence bundle, nothing sensitive
    urlopen(portal + "/__fault?set=broken-form").read()
    try:
        assert asyncio.run(run_one(inp, settings)) == 1
    finally:
        urlopen(portal + "/__fault?set=").read()
    m6 = _last_manifest(settings.runs_dir)
    run_dir = sorted(settings.runs_dir.iterdir())[-1]
    bundle = run_dir / m6["evidence"]
    for f in ("screenshot.png", "page.html", "url.txt", "console.log", "failure.json"):
        assert (bundle / f).exists(), f
    failure = json.loads((bundle / "failure.json").read_text())
    assert failure["stage"] == "capture.document" and failure["resolver_attempts"]
    blob = "".join(p.read_text(errors="ignore") for p in run_dir.rglob("*") if p.is_file() and p.suffix != ".png")
    for secret in (mock.USER, mock.PASSWORD, mock.TOTP_SECRET, "a7f3c1", "4821"):
        assert secret not in blob, secret


def test_resolver_offline_after_mutation(tmp_path):
    settings = Settings.from_env()
    for fixture, targets in (("mock_statements_page.html", "mock.statement_form"), ("mock_login.html", "mock.login")):
        src = (ROOT / "fixtures" / fixture).read_text()
        for harsh in (False, True):
            out = tmp_path / f"{fixture}.{harsh}.html"
            out.write_text(mutate_html(src, seed=11, harsh=harsh))
            assert asyncio.run(resolve_offline(out, targets, settings)) == 0
