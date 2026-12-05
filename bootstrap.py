"""One-command setup:  python bootstrap.py

Creates .venv, installs Python deps, downloads Playwright's Chromium, and
copies .env.example to .env if you don't have one yet. Works on macOS, Linux
and Windows.
"""
import shutil
import subprocess
import sys
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
PY = VENV / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def run(*cmd):
    print("+", " ".join(map(str, cmd)), flush=True)
    subprocess.check_call(list(map(str, cmd)), cwd=ROOT)


if sys.version_info < (3, 10):
    sys.exit("Python 3.10+ is required")
if not PY.exists():
    venv.EnvBuilder(with_pip=True).create(VENV)
run(PY, "-m", "pip", "install", "-q", "--upgrade", "pip")
run(PY, "-m", "pip", "install", "-q", "-r", "requirements.txt")
run(PY, "-m", "playwright", "install", "chromium")
if not (ROOT / ".env").exists():
    shutil.copy(ROOT / ".env.example", ROOT / ".env")
    print("created .env - fill in your GitHub credentials before running the github input")
act = r".venv\Scripts\activate" if sys.platform == "win32" else "source .venv/bin/activate"
print(f"\nDone. Next:\n  {act}\n  python -m portal_runner mock-server      # terminal 1\n"
      f"  python -m portal_runner run -i inputs/mock.json   # terminal 2\n")
