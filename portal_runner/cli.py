"""Command line.

  python -m portal_runner run -i inputs/mock.json [-i inputs/github.json] [--headed] [--save-html]
  python -m portal_runner resolve-offline --html fixtures/mock_statement_form.html --targets mock.statement_form
  python -m portal_runner mutate-html --html IN --out OUT [--seed 7]
  python -m portal_runner corrupt-state --portal mock [--mode cookies|truncate|expire]
  python -m portal_runner mock-server [--port 8765] [--fault flaky|broken-form]
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from .config import Settings


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="portal_runner")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run one or more input files (several run in parallel)")
    r.add_argument("-i", "--input", action="append", required=True)
    r.add_argument("--headed", action="store_true")
    r.add_argument("--save-html", action="store_true", help="snapshot each stage's HTML into the run folder")

    o = sub.add_parser("resolve-offline", help="run the resolver against saved HTML, no network")
    o.add_argument("--html", required=True, nargs="+")
    o.add_argument("--targets", required=True, help="<portal>.<set>, e.g. mock.statement_form")

    m = sub.add_parser("mutate-html", help="rename classes, reorder siblings, add wrapper div + iframe")
    m.add_argument("--html", required=True)
    m.add_argument("--out", required=True)
    m.add_argument("--seed", type=int, default=7)
    m.add_argument("--harsh", action="store_true", help="also strip <label> elements and aria names")

    c = sub.add_parser("corrupt-state", help="damage the saved session to test dead-session handling")
    c.add_argument("--portal", required=True)
    c.add_argument("--mode", default="cookies", choices=["cookies", "truncate", "expire"])

    s = sub.add_parser("mock-server", help="start the bundled mock portal")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--fault", default="", choices=["", "flaky", "broken-form"])

    a = ap.parse_args(argv)
    settings = Settings.from_env()

    if a.cmd == "run":
        from .redact import setup_logging
        from .runner import run_many
        setup_logging()
        if a.headed:
            settings.headless = False
        if a.save_html:
            settings.save_html = True
        return asyncio.run(run_many(a.input, settings))
    if a.cmd == "resolve-offline":
        from .offline import resolve_offline
        rc = 0
        for h in a.html:
            rc |= asyncio.run(resolve_offline(Path(h), a.targets, settings))
        return rc
    if a.cmd == "mutate-html":
        from .offline import mutate_html
        Path(a.out).write_text(mutate_html(Path(a.html).read_text(encoding="utf-8"), a.seed, harsh=a.harsh), encoding="utf-8")
        print(f"wrote {a.out}")
        return 0
    if a.cmd == "corrupt-state":
        from .offline import corrupt_state
        print(corrupt_state(settings.state_dir / f"{a.portal}.json", a.mode))
        return 0
    if a.cmd == "mock-server":
        from mock_portal.server import main as mock_main
        mock_main(["--port", str(a.port)] + (["--fault", a.fault] if a.fault else []))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
