# portal_runner: Playwright portal automation with a second factor

A single-process Python CLI that logs into a real portal through a second
factor, reuses the session on later runs, walks four pages deep to a form with
a dependent field, captures a document and writes a JSON manifest.

| Portal | What it is | Second factor | Document |
|---|---|---|---|
| `github` (the real portal) | github.com with 2FA enabled | TOTP from your setup key (IMAP optional for device-verification mails) | release asset via native download, print-to-PDF fallback |
| `mock` (bundled) | "Northwind Bank", a local server in `mock_portal/` | TOTP, with replayed codes rejected | statement PDF via a new tab + native download |

The mock exists so that every check in the evaluation table can be reproduced
offline, deterministically, including faults that are hard to trigger on a
real site (5xx responses, a missing button, a soft "session expired" page).
Both portals go through the same runner, resolver, session store, retry and
evidence code. Nothing in `portal_runner/` outside `portals/` knows which
portal it is driving.

## Setup (one command)

```bash
python bootstrap.py          # .venv + deps + Playwright Chromium + .env from .env.example
source .venv/bin/activate    # Windows: .venv\Scripts\activate
```

Requires Python 3.10+. `make setup` does the same.

## Run

**Mock portal** (no account needed):

```bash
python -m portal_runner mock-server                 # terminal 1
python -m portal_runner run -i inputs/mock.json     # terminal 2
```

**GitHub**:

1. Enable 2FA with an authenticator app. On the QR-code screen click "setup key" and copy the base32 text.
2. Put `GITHUB_USERNAME`, `GITHUB_PASSWORD` and `GITHUB_TOTP_SECRET` in `.env`.
3. Use a repo of yours with at least one published release. Set `repo` and `release.tag` in `inputs/github.json`.
4. Run it:

```bash
python -m portal_runner run -i inputs/github.json
```

Every run writes `runs/<run-id>/` containing `manifest.json`, `run.log`,
`files/` (captured documents) and, on failure, `evidence/<stage>/`. Add
`--headed` to watch the browser and `--save-html` to snapshot every stage's
HTML (that is how fixtures for the offline resolver are captured).

Several inputs run in parallel, one browser each:
`run -i inputs/mock.json -i inputs/github.json`.

### Environment variables

| Variable | Needed for | Meaning |
|---|---|---|
| `GITHUB_USERNAME`, `GITHUB_PASSWORD` | github | account login |
| `GITHUB_TOTP_SECRET` | github | base32 TOTP setup key |
| `GITHUB_EMAIL` | optional | registered only so it gets redacted |
| `IMAP_HOST`, `IMAP_USER`, `IMAP_PASSWORD`, `GITHUB_IMAP_SENDER` | optional | IMAP code provider (GitHub device verification, or instead of TOTP) |
| `HEADLESS` | optional | `1` (default) or `0` |
| `BROWSER_EXECUTABLE` / `BROWSER_CHANNEL` | optional | use a system Chrome instead of Playwright's Chromium |
| `PROXY_SERVER` | optional | route the browser through a proxy |
| `NAV_TIMEOUT_MS`, `RESOLVE_TIMEOUT_MS`, `SLOW_MO_MS` | optional | timing knobs |
| `STATE_DIR`, `RUNS_DIR` | optional | where saved sessions and run folders go |
| `MOCK_USERNAME`, `MOCK_PASSWORD`, `MOCK_TOTP_SECRET` | optional | mock credentials (defaults built in) |

### Inputs

Inputs are JSON. A different account, period, release, tag or date needs no
code change. `{date}`, `{datetime}` and `{stamp}` expand at run time in the
GitHub draft fields.

```jsonc
// inputs/mock.json
{"portal": "mock", "account": "Everyday Checking",
 "statement": {"type": "Monthly", "period": "2026-10", "format": "PDF", "include_transactions": true},
 "capture": {"method": "download"}}          // or "print_pdf"

// inputs/github.json
{"portal": "github", "repo": "you/your-repo",
 "release": {"tag": "v1.0.0", "asset": "Source code (zip)"},
 "draft": {"tag": "auto-{stamp}", "target": "main", "title": "Automation check {date}", "prerelease": true, "submit": false},
 "capture": {"method": "download", "fallback": "print_pdf"}}
```

The GitHub form is filled but **not submitted** unless `draft.submit` is
`true`, so a run does not change your repository.

## Reproducing the evaluation table

| Check | Command | What you see |
|---|---|---|
| No saved state | `run -i inputs/mock.json` | `auth.login` stage, PDF in `files/`, manifest `session.reused=false` |
| Run again | same command | no `/login` in `pages_visited`, same `sha256`, lower `total_ms` |
| Corrupt state | `corrupt-state --portal mock` then run | `session.check="dead"` with the failing signals listed, full login, success. Also `--mode truncate` and `--mode expire` |
| Change input | `run -i inputs/mock_alt.json` | different account, type and period, different file and hash |
| Mutated HTML | `mutate-html --html fixtures/mock_statements_page.html --out m.html` then `resolve-offline --targets mock.statement_form --html m.html` | 5/5 found, winning strategy printed per field |
| Break a step | `curl localhost:8765/__fault?set=broken-form` then run | `evidence/capture.document/` bundle, exit code 1 |

`pytest` runs all of the above automatically (`tests/test_e2e_mock.py`) plus
unit tests (RFC 6238 vectors, redaction, retry classification, damaged state).
Sample outputs from these runs are in `examples/`.

## Design answers

### How the code arrives, and what happens when it is wrong

The login code depends on one interface, `async def get_code(challenge) -> str`
(`portal_runner/otp.py`). `Challenge` carries the portal, the kind
(`totp`/`email`), the attempt number and when the challenge was issued.

- **`TotpProvider`** (the one used): RFC 6238 from the base32 secret,
  implemented with `hmac` and verified against the RFC test vectors. If fewer
  than 3 s remain in the current 30 s window, it waits for the next one so the
  code doesn't expire in flight.
- **`ImapProvider`**: polls the inbox for an unseen message newer than the
  challenge from a given sender, extracts the code with a regex and marks the
  message read. Blocking IMAP runs in a worker thread. On GitHub it handles the
  "verify your device" email step.

**Wrong code:** the adapter detects it (still on the 2FA page, or the portal's
error flash) and asks again with `attempt=2`. The TOTP provider then waits for
the *next* time window, because portals reject a code that was already used
and resubmitting the same window's code would fail again. A second rejection
raises `AuthError`, a final error that is never retried. This path really
happens on the mock, which rejects replays. Run twice within 30 s and you
will see `second factor rejected (attempt 1) - retrying once with a fresh
code` in the log.

**Never logged:** every code is registered with the redactor the moment it is
produced. All log output, manifests and evidence pass through the redactor,
and the TOTP secret, password and username are registered before the browser
starts. A regex also catches anything that looks like `code=123456`.

### How a dead session is detected

After login, `context.storage_state()` is saved to `state/<portal>.json`
(written atomically, mode 600). On the next run the file is loaded and
**checked before use**. A redirect to the login page is only one of three
signals, and all three must pass:

1. **URL**: the probe page was not redirected to a login or session URL.
2. **Identity marker**: the page names *our* user (GitHub: `<meta
   name="user-login">`; mock: `<meta name="account-user">`). Logged-out
   github.com shows the marketing homepage with HTTP 200 and no redirect, and
   the mock dashboard does the same with a "session expired" banner. A
   redirect-only check would call both of those alive.
3. **Authenticated request** through the same cookie jar: GitHub
   `/settings/profile` with redirects disabled must answer 200; mock `/api/me`
   must answer 200 with our username.

A file that is missing, unparseable, has no cookie list or whose cookies have
all expired counts as dead without a probe. Dead state is moved aside to
`*.stale.json`, a fresh browser context is created and the full login runs. The
manifest records which signals failed.

### Locator strategy order, and why

`portal_runner/resolver.py`. Each element is a `Target` describing it several
ways. Strategies run in this order, across **every frame** (so a field that
moves into an iframe is still found):

1. **Role + accessible name.** Closest to the meaning of the control, and
   unaffected by class, id, wrapper or order changes. Front-end teams also
   keep accessibility working.
2. **Label.** The visible label is part of the user-facing contract.
3. **Nearby text.** Finds the nearest ancestor of the visible text that holds
   exactly one control of the right kind, so it doesn't depend on sibling
   order. Falls back to the next control after the text. This covers forms
   whose labels aren't wired up.
4. **Structure.** Tag and attribute shape: `input[type=password]`,
   `autocomplete=one-time-code`, `select[name=period]`, `form button`.
5. **id / class.** Tried last because these are the most likely to be
   renamed by a build.

A strategy wins only with **exactly one** match (or exactly one visible one).
Ambiguous matches are rejected and the next strategy is tried, so a vague
name can't silently pick the wrong element. Each attempt (strategy, detail,
frame, match count, outcome) is recorded. The winner is logged and saved to
`manifest.resolver_wins`, and the attempts go into the evidence bundle on
failure.

**Offline:** `resolve-offline` loads saved HTML with `page.set_content`,
blocks every network request and resolves the targets. `mutate-html` applies
the brief's mutations: renamed classes (and ids), shuffled siblings, an added
wrapper div and the form moved into an iframe. `--harsh` also turns labels
into spans and strips aria names, which forces the lower strategies to do the
work. Results on the bundled fixtures:

```
fixtures/mock_statements_page.harsh.html  (2 iframe(s))
form.statement_type          near_text  about:srcdoc     near_text='Statement type' (container)
form.period                  near_text  about:srcdoc     near_text='Period' (container)
form.include_transactions    near_text  about:srcdoc     near_text='Include transactions' (container)
form.format[PDF]             near_text  about:srcdoc     near_text='PDF' (container)
form.generate                role       about:srcdoc     role=button name='Generate statement'
5/5 targets found
```

`--save-html` snapshots inline each iframe's current DOM as `srcdoc`, so a
saved page with frames replays offline.

### Quirks handled

| Quirk | Where |
|---|---|
| **iframe**: the mock statement form lives in a child frame; the resolver searches all frames | mock `form.fill` |
| **Dependent field**: mock "Period" options load by XHR after "Statement type" changes, and the select stays disabled until then. GitHub's "Target" branch applies only when the tag is new. `select_when_ready` waits for the option, and an option that never appears is a final input error listing what *is* offered | mock + github `form.fill` |
| **New tab**: mock "Generate statement" opens the statement in a new tab (`context.expect_page`) | mock `capture.document` |
| **Download event**: native download via `page.expect_download`, saved under its suggested name with its sha256 recorded | both |
| **Print to PDF**: `capture.method="print_pdf"`, and GitHub's fallback when the asset is missing | both |
| Auto-submitting OTP field, 2FA method chooser (passkey/mobile), lazy-loaded release asset list | github login / capture |

### Which failures retry

Every stage runs inside `with_retry`: bounded attempts (1 to 4 depending on
the stage) with exponential backoff and jitter (1 s, 2 s, 4 s, capped at 8 s).
Errors are classified in `retry.py`:

- **Retryable:** Playwright timeouts, `net::ERR_*` and closed-target errors,
  HTTP 5xx and 429, an element not found yet (`ElementNotFound`), dependent
  options that did not load.
- **Final, never retried:** wrong password, second factor rejected twice,
  missing configuration, HTTP 404/410, and input that doesn't exist on the
  portal (unknown account, period, branch or release). Retrying these only
  wastes time and can lock an account.

Stages are written to be re-entrant: each starts from a known URL, so a retry
doesn't depend on where the last attempt stopped. When a stage fails finally,
or uses up its retries, the runner writes `evidence/<stage>/`:

- `screenshot.png`, taken after masking input values, every registered secret
  in visible text and the portal's sensitive elements (avatar, user menu)
- `page.html` with frames inlined, plus `frame-N.html`
- `url.txt` for every open tab, with query parameters like `token`/`code` removed
- `console.log`
- `failure.json` with the stage key, error, per-attempt history (retryable or
  not, wait time) and all of the resolver's attempts

All of it is redacted: passwords, codes, the TOTP secret, username, email,
account ids and numbers, CSRF tokens, and hidden/password input values. The
e2e test greps the whole run folder for each secret.

### What I would change first for a hundred portals

1. **Portal adapters as data, not code.** Most of an adapter is a list of
   `Target`s and a few navigation steps. Move them into versioned YAML/JSON
   per portal, with a small library of steps (`click`, `select_dependent`,
   `expect_download`...), so adding a portal is configuration plus fixtures.
2. **Fixture capture and resolver CI per portal.** Run `--save-html` on a
   schedule and run `resolve-offline` on the fresh capture in CI. When a winning
   strategy moves down the list (role to css), flag it before it breaks.
3. **A shared code service.** One inbox/SMS router keyed by portal and
   account, and TOTP secrets in a vault instead of `.env`. Add a per-account
   lock so two runs never consume the same code window.
4. **A job queue and per-portal concurrency limits** (one session per
   account, rate limits, proxy pool), a central session store with TTLs, and
   failure buckets by stage and error type across portals.

## Layout

```
portal_runner/
  cli.py          commands: run, resolve-offline, mutate-html, corrupt-state, mock-server
  runner.py       stage orchestration, timing, manifest, evidence on failure
  otp.py          get_code(challenge): TotpProvider, ImapProvider
  session.py      saved state load/save/discard
  resolver.py     multi-strategy element resolver
  retry.py        retryable vs final, backoff
  evidence.py     failure bundle, HTML snapshots with inlined iframes
  redact.py       redaction of logs, HTML, URLs, manifests
  offline.py      offline resolver, HTML mutator, state corruptor
  portals/        github.py, mock.py, shared helpers
mock_portal/      stdlib HTTP server + tiny PDF writer
inputs/           JSON inputs
fixtures/         saved HTML (+ mutated variants) for the offline resolver
examples/         one successful run and one failure bundle, with logs of every scenario
tests/            unit + end-to-end tests
```


## Commands -->

```
setup:
	python3 bootstrap.py
mock:
	.venv/bin/python -m portal_runner mock-server
run-mock:
	.venv/bin/python -m portal_runner run -i inputs/mock.json
run-github:
	.venv/bin/python -m portal_runner run -i inputs/github.json
corrupt-github:
	.venv/bin/python -m portal_runner corrupt-state --portal github
test:
	.venv/bin/python -m pytest -q
offline:
	.venv/bin/python -m portal_runner resolve-offline --targets mock.statement_form --html fixtures/mock_statements_page.html fixtures/mock_statements_page.mutated.html fixtures/mock_statements_page.harsh.html
.PHONY: setup mock run-mock run-github corrupt-github test offline
```
