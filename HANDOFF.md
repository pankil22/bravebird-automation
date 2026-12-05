# Handoff: read this first, delete it before submitting

## Status

| Part | State |
|---|---|
| Core (TOTP provider, session store and checks, resolver, retries, evidence, redaction, manifest) | Done and tested |
| Mock portal + adapter: every row of the evaluation table | Done; passes `pytest` (11 tests) |
| Offline resolver against mutated HTML | Done; mock fixtures pass, including `--harsh` |
| `examples/` (success run + failure bundle + logs of each scenario) | Generated from the **mock** portal |
| **GitHub adapter** (`portal_runner/portals/github.py`) | Written but **never run against github.com**: the build machine had no internet. Login and 2FA follow GitHub's long-standing markup. The release form (`/releases/new`) is the part most likely to need tweaks |

## What you need to do

1. Set up:
   `python bootstrap.py`, then activate `.venv`.
2. Check the mock (2 minutes):
   - `python -m portal_runner mock-server` in one terminal
   - `pytest -q` in another. All tests should pass.
3. Prepare GitHub:
   - Enable 2FA with an authenticator app. On the QR screen, click "setup key" and copy it into `GITHUB_TOTP_SECRET` in `.env`. Add your username and password.
   - Create a small repo with one published release, e.g. `v1.0.0` (needs at least one commit).
   - Put `owner/repo` and the tag in `inputs/github.json` and `inputs/github_alt.json`. The alt file needs a second existing tag.
4. Run GitHub headed the first time so you can watch it:
   `python -m portal_runner run -i inputs/github.json --headed --save-html`
   - If a stage fails, open `runs/<id>/evidence/<stage>/failure.json`. `resolver_attempts` shows exactly which descriptions found nothing.
   - Fix the matching `Target` in `github.py` by adding the label or role name you see in the browser. `runs/<id>/html/` has the HTML of every completed stage.
   - The usual suspects are `tag_picker`, `tag_filter`, `target_picker` and the "Create new tag" option, because GitHub has redesigned this form before.
5. Run the evaluation table on GitHub:
   - run again
   - `python -m portal_runner corrupt-state --portal github`, then run
   - `-i inputs/github_alt.json`
6. Capture real fixtures for the offline test. Copy `runs/<id>/html/nav.new_release.html` (and the login page) into `fixtures/`, then:
   - `python -m portal_runner mutate-html --html fixtures/<file> --out fixtures/<file>.mutated.html`
   - `python -m portal_runner resolve-offline --targets github.release_form --html fixtures/<file>.mutated.html`
   - Delete `fixtures/github_login.approx.html`; it is a hand-written stand-in.
7. Replace `examples/` with one successful GitHub run folder and one failure bundle. For the failure, set the release tag to one that doesn't exist, or set `"asset"` to a name that doesn't exist and `"fallback": "none"`. Then **open every file and check that nothing personal is left** (screenshot included).
8. Push to a new GitHub repo. `.gitignore` already keeps `.env`, `state/` and `runs/` out. Never commit `.env`.
