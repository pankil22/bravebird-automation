"""Mock bank portal for offline testing (stdlib only).

Reproduces the quirks the brief asks about, so every evaluation scenario can be
run without a real account:

* username + password, then a TOTP second factor (replayed codes rejected)
* a *soft* dead session: /dashboard answers 200 with an "expired" banner and no
  redirect, so a redirect check alone would think the session is alive
* nested pages: dashboard -> accounts -> account -> statements
* the statement form lives in an iframe; "Period" options load asynchronously
  and depend on "Statement type"
* "Generate statement" opens a new tab; the PDF arrives as a native download

Faults (``--fault`` or ``GET /__fault?set=NAME``):
  flaky        /accounts answers 503 twice, then recovers (tests retry/backoff)
  broken-form  the "Generate statement" button is missing (tests evidence bundle)
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import struct
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

from .pdfgen import make_pdf

USER = os.environ.get("MOCK_USERNAME", "rivera_test")
PASSWORD = os.environ.get("MOCK_PASSWORD", "correct-horse-battery")
TOTP_SECRET = os.environ.get("MOCK_TOTP_SECRET", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")

ACCOUNTS = {
    "a7f3c1": {"name": "Everyday Checking", "mask": "4821"},
    "b91e22": {"name": "High-Yield Savings", "mask": "7730"},
    "c05d9e": {"name": "Travel Rewards Card", "mask": "1188"},
}
MONTHS = ["2026-11", "2026-10", "2026-09", "2026-08", "2026-07", "2026-06",
          "2026-05", "2026-04", "2026-03", "2026-02", "2026-01", "2025-12"]
PERIODS = {"monthly": MONTHS, "annual": ["2025", "2024", "2023"], "tax": ["FY2025-26", "FY2024-25"]}


def _totp(secret: str, step: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    mac = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    o = mac[-1] & 0x0F
    return str((struct.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000).zfill(6)


class State:
    def __init__(self):
        self.sessions: dict[str, str] = {}
        self.pending: dict[str, str] = {}
        self.used_steps: set[int] = set()
        self.fault = os.environ.get("MOCK_FAULT", "")
        self.flaky_left = 2
        self.lock = threading.Lock()


S = State()

CSS = """
body{font-family:system-ui,Segoe UI,Arial;margin:0;background:#f4f6fa;color:#1b2333}
.topbar{display:flex;justify-content:space-between;align-items:center;background:#123c69;color:#fff;padding:12px 24px}
.topbar a{color:#fff;margin-right:16px;text-decoration:none}.wrap{max-width:860px;margin:24px auto;background:#fff;padding:24px;border-radius:8px;box-shadow:0 1px 4px #0002}
.banner{background:#fff3cd;border:1px solid #e0c36b;padding:12px;border-radius:6px}.err{color:#b00020;margin:8px 0}
.field{margin:14px 0}.field label{display:block;font-weight:600;margin-bottom:4px}input,select{padding:8px;min-width:260px}
.btn{background:#123c69;color:#fff;border:0;padding:10px 18px;border-radius:6px;cursor:pointer}.tabs a{margin-right:18px}
table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #ddd;padding:8px;text-align:left}
"""


def page(title: str, body: str, user: str | None = None) -> str:
    meta = f'<meta name="account-user" content="{html.escape(user)}">' if user else ""
    top = (f'<div class="topbar"><nav class="main-nav"><a href="/dashboard">Home</a><a href="/accounts">Accounts</a></nav>'
           f'<span class="user-chip" data-testid="user-menu">Signed in as {html.escape(user)}</span></div>') if user else \
          '<div class="topbar"><strong>Northwind Bank (mock)</strong></div>'
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8>{meta}<title>{html.escape(title)} - Northwind</title>"
            f"<style>{CSS}</style></head><body>{top}<main class=wrap>{body}</main></body></html>")


class Handler(BaseHTTPRequestHandler):
    server_version = "NorthwindMock/1.0"

    def log_message(self, fmt, *args):  # quiet
        if os.environ.get("MOCK_VERBOSE"):
            super().log_message(fmt, *args)

    # ------------------------------------------------------------ utils
    def _cookies(self) -> SimpleCookie:
        c = SimpleCookie()
        c.load(self.headers.get("Cookie", ""))
        return c

    def _user(self) -> str | None:
        sid = self._cookies().get("nw_sid")
        return S.sessions.get(sid.value) if sid else None

    def _send(self, status: int, body: str | bytes, ctype="text/html; charset=utf-8", headers=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, loc: str, cookies: dict | None = None):
        self.send_response(302)
        self.send_header("Location", loc)
        for k, v in (cookies or {}).items():
            self.send_header("Set-Cookie", f"{k}={v}; Path=/; HttpOnly; SameSite=Lax")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _form(self) -> dict:
        n = int(self.headers.get("Content-Length", 0) or 0)
        return {k: v[0] for k, v in parse_qs(self.rfile.read(n).decode()).items()}

    def _need_login(self) -> bool:
        if self._user():
            return False
        self._redirect("/login?" + urlencode({"next": self.path}))
        return True

    # ------------------------------------------------------------ routes
    def do_GET(self):  # noqa: C901 - a router
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path
        user = self._user()

        if p == "/__fault":
            S.fault = q.get("set", "")
            S.flaky_left = 2
            return self._send(200, json.dumps({"fault": S.fault}), "application/json")
        if p == "/__reset_sessions":
            S.sessions.clear()
            return self._send(200, "ok", "text/plain")
        if p in ("/", "/login"):
            if user:
                return self._redirect("/dashboard")
            err = '<p class="err" role="alert">Incorrect username or password.</p>' if q.get("e") else ""
            return self._send(200, page("Sign in", f"""
<h1>Sign in to Northwind</h1>{err}
<form method="post" action="/login" class="login-form">
 <input type="hidden" name="next" value="{html.escape(q.get('next', '/dashboard'))}">
 <input type="hidden" name="csrf_token" value="{secrets.token_hex(8)}">
 <div class="field"><label for="username">Username</label><input id="username" name="username" class="login-user" autocomplete="username"></div>
 <div class="field"><label for="password">Password</label><input id="password" name="password" type="password" autocomplete="current-password"></div>
 <button id="login-btn" class="btn" type="submit">Continue</button>
</form>"""))
        if p == "/login/verify":
            pid = self._cookies().get("nw_pending")
            if not pid or pid.value not in S.pending:
                return self._redirect("/login")
            err = '<p class="err" role="alert">That code didn\'t work. Try again.</p>' if q.get("e") else ""
            return self._send(200, page("Two-factor authentication", f"""
<h1>Two-factor authentication</h1><p>Open your authenticator app and enter the 6-digit code.</p>{err}
<form method="post" action="/login/verify">
 <div class="field"><label for="otp">Authentication code</label>
 <input id="otp" name="otp" inputmode="numeric" autocomplete="one-time-code" maxlength="6"></div>
 <button class="btn" type="submit">Verify</button>
</form>"""))
        if p == "/api/me":
            if not user:
                return self._send(401, json.dumps({"error": "unauthenticated"}), "application/json")
            return self._send(200, json.dumps({"username": user}), "application/json")
        if p == "/api/periods":
            time.sleep(0.6)  # the dependent field arrives late, like a real XHR
            if not user:
                return self._send(401, "[]", "application/json")
            return self._send(200, json.dumps(PERIODS.get(q.get("type", ""), [])), "application/json")
        if p == "/dashboard":
            if not user:  # soft failure: 200, no redirect
                return self._send(200, page("Dashboard", '<div class="banner" role="status">Your session has expired. '
                                            '<a href="/login">Sign in again</a> to continue.</div>'))
            return self._send(200, page("Dashboard", "<h1>Welcome back</h1><p>Use <a href='/accounts'>Accounts</a> "
                                        "to see balances and statements.</p>", user))
        if p == "/accounts":
            if self._need_login():
                return
            if S.fault == "flaky" and S.flaky_left > 0:
                S.flaky_left -= 1
                return self._send(503, page("Unavailable", "<h1>Service temporarily unavailable</h1>"))
            rows = "".join(f'<tr><td>{a["name"]}</td><td>••••{a["mask"]}</td>'
                           f'<td><a href="/accounts/{aid}" class="acct-link">{a["name"]}</a></td></tr>' for aid, a in ACCOUNTS.items())
            return self._send(200, page("Accounts", f"<h1>Your accounts</h1><table><tr><th>Account</th><th>Number</th>"
                                        f"<th>Open</th></tr>{rows}</table>", user))
        parts = p.strip("/").split("/")
        if len(parts) >= 2 and parts[0] == "accounts" and parts[1] in ACCOUNTS:
            if self._need_login():
                return
            aid, a = parts[1], ACCOUNTS[parts[1]]
            tabs = (f'<nav class="tabs" aria-label="Account sections"><a href="/accounts/{aid}">Overview</a>'
                    f'<a href="/accounts/{aid}/statements">Statements</a></nav>')
            if len(parts) == 2:
                return self._send(200, page(a["name"], f"<h1>{a['name']}</h1>{tabs}<p>Available balance: $2,413.07</p>", user))
            if parts[2] == "statements":
                return self._send(200, page("Statements", f"<h1>{a['name']} - Statements</h1>{tabs}"
                                            f"<p>Request a statement below. It opens in a new tab.</p>"
                                            f'<iframe name="statement-request" title="Request a statement" src="/frames/statement-request?account={aid}" '
                                            f'style="width:100%;height:420px;border:1px solid #ccc"></iframe>', user))
        if p == "/frames/statement-request":
            if self._need_login():
                return
            aid = q.get("account", "")
            button = "" if S.fault == "broken-form" else '<button type="button" id="gen" class="btn btn-primary">Generate statement</button>'
            return self._send(200, f"""<!doctype html><html><head><meta charset=utf-8><style>{CSS} body{{background:#fff}}</style></head><body>
<form id="stmt-form" class="stmt-form" onsubmit="return false" style="padding:16px">
 <div class="field"><label for="stype">Statement type</label>
  <select id="stype" name="type"><option value="">Select...</option><option value="monthly">Monthly</option>
  <option value="annual">Annual summary</option><option value="tax">Tax certificate</option></select></div>
 <div class="field"><label for="speriod">Period</label>
  <select id="speriod" name="period" disabled><option value="">Choose a statement type first</option></select></div>
 <fieldset class="field"><legend>Format</legend>
  <label><input type="radio" name="format" value="pdf" checked> PDF</label>
  <label><input type="radio" name="format" value="csv"> CSV</label></fieldset>
 <div class="field"><label><input type="checkbox" name="txns" id="txns" checked> Include transactions</label></div>
 {button}
 <p id="msg" class="err" role="alert"></p>
</form>
<script>
const t = document.getElementById('stype'), per = document.getElementById('speriod');
t.addEventListener('change', async () => {{
  per.disabled = true; per.innerHTML = '<option value="">Loading...</option>';
  if (!t.value) return;
  const r = await fetch('/api/periods?type=' + encodeURIComponent(t.value));
  const list = await r.json();
  per.innerHTML = '<option value="">Select a period</option>' + list.map(v => `<option value="${{v}}">${{v}}</option>`).join('');
  per.disabled = false;
}});
const g = document.getElementById('gen');
if (g) g.addEventListener('click', () => {{
  if (!t.value || !per.value) {{ document.getElementById('msg').textContent = 'Choose a type and a period.'; return; }}
  const f = document.querySelector('input[name=format]:checked').value;
  const qs = new URLSearchParams({{account: '{aid}', type: t.value, period: per.value, format: f,
                                   txns: document.getElementById('txns').checked ? '1' : '0'}});
  window.open('/statements/view?' + qs.toString(), '_blank');
}});
</script></body></html>""")
        if p == "/statements/view":
            if self._need_login():
                return
            a = ACCOUNTS.get(q.get("account", ""))
            if not a or q.get("period") not in PERIODS.get(q.get("type", ""), []):
                return self._send(404, page("Not found", "<h1>Statement not found</h1>", user))
            dl = "/statements/download?" + urlencode({k: q.get(k, "") for k in ("account", "type", "period", "format", "txns")})
            return self._send(200, page("Statement ready", f"<h1>Your statement is ready</h1><p>{a['name']} - "
                                        f"{html.escape(q['type'])} - {html.escape(q['period'])}</p>"
                                        f'<p><a class="btn" href="{dl}">Download statement</a></p>', user))
        if p == "/statements/download":
            if self._need_login():
                return
            a = ACCOUNTS.get(q.get("account", ""))
            if not a:
                return self._send(404, "not found", "text/plain")
            fmt = q.get("format", "pdf")
            lines = _statement_lines(a, q.get("type", ""), q.get("period", ""), q.get("txns") == "1")
            base = f"Northwind_{a['mask']}_{q.get('type')}_{q.get('period')}"
            if fmt == "csv":
                body = "\n".join(lines).encode()
                return self._send(200, body, "text/csv", {"Content-Disposition": f'attachment; filename="{base}.csv"'})
            return self._send(200, make_pdf(lines), "application/pdf",
                              {"Content-Disposition": f'attachment; filename="{base}.pdf"'})
        self._send(404, page("Not found", "<h1>Not found</h1>", user))

    def do_POST(self):
        u = urlparse(self.path)
        f = self._form()
        if u.path == "/login":
            if f.get("username") == USER and f.get("password") == PASSWORD:
                pid = secrets.token_hex(16)
                S.pending[pid] = USER
                return self._redirect("/login/verify", {"nw_pending": pid, "nw_next": f.get("next", "/dashboard")})
            return self._redirect("/login?e=1")
        if u.path == "/login/verify":
            pid = self._cookies().get("nw_pending")
            if not pid or pid.value not in S.pending:
                return self._redirect("/login")
            code, now = f.get("otp", ""), time.time()
            with S.lock:
                ok_step = None
                for step in (int(now // 30) - 1, int(now // 30), int(now // 30) + 1):
                    if hmac.compare_digest(_totp(TOTP_SECRET, step), code) and step not in S.used_steps:
                        ok_step = step
                if ok_step is None:
                    return self._redirect("/login/verify?e=1")
                S.used_steps.add(ok_step)
            user = S.pending.pop(pid.value)
            sid = secrets.token_hex(24)
            S.sessions[sid] = user
            nxt = self._cookies().get("nw_next")
            return self._redirect(nxt.value if nxt else "/dashboard", {"nw_sid": sid, "nw_pending": "deleted"})
        self._send(405, "method not allowed", "text/plain")


def _statement_lines(a: dict, typ: str, period: str, txns: bool) -> list[str]:
    seed = int(hashlib.sha256(f"{a['mask']}{typ}{period}".encode()).hexdigest()[:8], 16)
    lines = ["Northwind Bank - Account Statement", "", f"Account: {a['name']} ending {a['mask']}",
             f"Statement type: {typ}", f"Period: {period}", ""]
    bal = 1000 + seed % 5000
    lines.append(f"Opening balance: {bal:.2f}")
    if txns:
        lines.append("")
        lines.append("Date        Description                 Amount")
        for i in range(8):
            amt = ((seed >> i) % 400) - 150 + i * 3.25
            bal += amt
            lines.append(f"{period[:7]}-{(i * 3 + 1):02d}  {['Grocery', 'Salary', 'Utilities', 'Coffee', 'Transfer', 'Rent', 'Refund', 'Fuel'][i]:<26}  {amt:>9.2f}")
    lines += ["", f"Closing balance: {bal:.2f}", "", "This is a generated test document."]
    return lines


def serve(port: int = 8765, fault: str = "") -> ThreadingHTTPServer:
    if fault:
        S.fault = fault
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    return httpd


def main(argv=None):
    ap = argparse.ArgumentParser(description="Northwind mock portal")
    ap.add_argument("--port", type=int, default=int(os.environ.get("MOCK_PORT", 8765)))
    ap.add_argument("--fault", default=os.environ.get("MOCK_FAULT", ""), choices=["", "flaky", "broken-form"])
    a = ap.parse_args(argv)
    httpd = serve(a.port, a.fault)
    print(f"mock portal on http://127.0.0.1:{a.port}  (user={USER}, fault={a.fault or 'none'})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
