"""Adapter for the bundled Northwind mock portal (mock_portal/server.py).

Path: dashboard -> Accounts -> <account> -> Statements tab -> form in an iframe
(Statement type -> Period is dependent) -> Generate opens a new tab ->
Download is a native download. Print-to-PDF of the statement tab is available
as an alternative capture method from the input JSON.
"""
from __future__ import annotations

import json
import logging
import re

from ..otp import Challenge, CodeProvider, TotpProvider
from ..resolver import Target, rx
from ..retry import AuthError, FinalError, RetryableError
from ..session import SessionCheck
from .base import Portal, RunContext, Stage
from .common import click_and_wait, select_when_ready

log = logging.getLogger("portal.mock")

T = {
    "username": Target("login.username", role="textbox", name=rx("Username"), label=rx("Username"),
                       near_text=rx("Username"), near_kind="textbox",
                       structure=["input[autocomplete=username]", "input[name=username]"], css=["#username", ".login-user"]),
    "password": Target("login.password", label=rx("Password"), near_text=rx("Password"), near_kind="password",
                       structure=["input[type=password]"], css=["#password"]),
    "continue": Target("login.continue", role="button", name=rx("Continue"),
                       structure=["form button[type=submit]", "form input[type=submit]"], css=["#login-btn"]),
    "otp": Target("2fa.code", role="textbox", name=rx("Authentication code"), label=rx("Authentication code"),
                  near_text=rx("Authentication code"), near_kind="textbox",
                  structure=["input[autocomplete=one-time-code]", "input[inputmode=numeric]"], css=["#otp"]),
    "verify": Target("2fa.verify", role="button", name=rx("Verify"), structure=["form button[type=submit]"]),
    "nav_accounts": Target("nav.accounts", role="link", name=rx("Accounts"),
                           structure=["nav >> role=link[name='Accounts']", "nav a[href$='/accounts']"],
                           css=[".main-nav a[href='/accounts']"]),
    "account": Target("nav.account", role="link", near_kind="link", structure=["table a[href^='/accounts/']"],
                      css=[".acct-link"]),
    "statements_tab": Target("nav.statements", role="link", name=rx("Statements"), near_text=None,
                             structure=["nav[aria-label='Account sections'] a[href$='/statements']"],
                             css=[".tabs a[href$='/statements']"]),
    "stmt_type": Target("form.statement_type", role="combobox", name=rx("Statement type"), label=rx("Statement type"),
                        near_text=rx("Statement type"), near_kind="select",
                        structure=["select[name=type]", "select:has(option[value=monthly])"], css=["#stype"]),
    "period": Target("form.period", role="combobox", name=rx("Period"), label=rx("Period"),
                     near_text=rx("Period"), near_kind="select",
                     structure=["select[name=period]"], css=["#speriod"]),
    "txns": Target("form.include_transactions", role="checkbox", name=rx("Include transactions"),
                   label=rx("Include transactions"), near_text=rx("Include transactions"), near_kind="checkbox",
                   structure=["input[type=checkbox][name=txns]"], css=["#txns"]),
    "generate": Target("form.generate", role="button", name=rx("Generate statement"),
                       near_text=None, structure=["form button[type=button]"], css=["#gen", ".btn-primary"]),
    "download": Target("statement.download", role="link", name=re.compile(r"download", re.I),
                       structure=["a[href*='/statements/download']", "a[download]"], css=["a.btn"]),
}


def format_target(fmt: str) -> Target:
    return Target(f"form.format[{fmt}]", role="radio", name=rx(fmt), label=rx(fmt), near_text=rx(fmt),
                  near_kind="radio", structure=[f"input[type=radio][value='{fmt.lower()}']"])


class MockPortal(Portal):
    name = "mock"
    mask_selectors = ["[data-testid=user-menu]"]

    def __init__(self, inputs, env):
        super().__init__(inputs, env)
        self.base = inputs.get("base_url", env.get("MOCK_BASE_URL", "http://127.0.0.1:8765")).rstrip("/")
        self.username = env.get("MOCK_USERNAME", "rivera_test")
        self.password = env.get("MOCK_PASSWORD", "correct-horse-battery")
        self.secret = env.get("MOCK_TOTP_SECRET", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")

    def secrets(self):
        from mock_portal.server import ACCOUNTS
        out = [(self.username, "account"), (self.password, "password"), (self.secret, "totp-secret")]
        for aid, a in ACCOUNTS.items():
            out += [(aid, "account-id"), (a["mask"], "account-number")]
        return out

    def code_provider(self) -> CodeProvider:
        return TotpProvider(self.secret)

    # ------------------------------------------------------------ session
    async def check_session(self, ctx: RunContext) -> SessionCheck:
        """Three independent signals; all must pass. The dashboard does NOT
        redirect when the session is dead - it renders an 'expired' banner with
        HTTP 200 - so checking for a login redirect alone would be fooled."""
        page, reasons = ctx.page, []
        resp = await page.goto(self.base + "/dashboard", wait_until="domcontentloaded")
        if resp and resp.status >= 500:
            raise RetryableError(f"probe got HTTP {resp.status}")
        url_ok = "/login" not in page.url
        reasons.append("url: not redirected" if url_ok else "url: redirected to login")
        meta = page.locator('meta[name="account-user"]')
        who = await meta.get_attribute("content") if await meta.count() else None
        marker_ok = who == self.username
        reasons.append("identity marker: matches" if marker_ok else "identity marker: missing or other user")
        api = await ctx.context.request.get(self.base + "/api/me")
        api_ok = api.status == 200 and (await api.json()).get("username") == self.username
        reasons.append(f"api probe: HTTP {api.status}")
        return SessionCheck(url_ok and marker_ok and api_ok, reasons)

    # ------------------------------------------------------------ login
    async def login(self, ctx: RunContext, provider: CodeProvider) -> None:
        page = ctx.page
        await ctx.goto(self.base + "/login")
        await (await ctx.resolve(T["username"])).fill(self.username)
        await (await ctx.resolve(T["password"])).fill(self.password)
        await click_and_wait(page, await ctx.resolve(T["continue"]))
        if "/login/verify" not in page.url:
            raise AuthError("username/password rejected (no second-factor page)")
        for attempt in (1, 2):
            code = await provider.get_code(Challenge("mock", "totp", attempt))
            await (await ctx.resolve(T["otp"])).fill(code)
            await click_and_wait(page, await ctx.resolve(T["verify"]))
            if "/login" not in page.url:
                log.info("login: second factor accepted on attempt %d", attempt)
                ctx.notes["second_factor_attempts"] = attempt
                return
            log.warning("login: second factor rejected (attempt %d)%s", attempt,
                        " - retrying once with a fresh code" if attempt == 1 else "")
        raise AuthError("second factor rejected twice")

    # ------------------------------------------------------------ flow
    def stages(self) -> list[Stage]:
        return [
            Stage("nav.accounts", self.nav_accounts, attempts=4),
            Stage("nav.account", self.nav_account),
            Stage("nav.statements", self.nav_statements),
            Stage("form.fill", self.fill_form),
            Stage("capture.document", self.capture),
        ]

    async def nav_accounts(self, ctx: RunContext):
        if not ctx.page.url.endswith("/dashboard"):
            await ctx.goto(self.base + "/dashboard")
        await click_and_wait(ctx.page, await ctx.resolve(T["nav_accounts"]), r"/accounts$")

    async def nav_account(self, ctx: RunContext):
        name = self.inputs["account"]
        if not ctx.page.url.endswith("/accounts"):
            await ctx.goto(self.base + "/accounts")
        t = T["account"].with_name(rx(name), name)
        try:
            link = await ctx.resolve(t, timeout_ms=4000)
        except RetryableError as e:
            raise FinalError(f"account '{name}' is not listed on the accounts page") from e
        await click_and_wait(ctx.page, link, r"/accounts/[^/]+$")
        ctx.shared["account_url"] = ctx.page.url

    async def nav_statements(self, ctx: RunContext):
        if not ctx.page.url.startswith(ctx.shared["account_url"]):
            await ctx.goto(ctx.shared["account_url"])
        await click_and_wait(ctx.page, await ctx.resolve(T["statements_tab"]), r"/statements$")
        ctx.shared["statements_page"] = ctx.page

    async def fill_form(self, ctx: RunContext):
        s = self.inputs["statement"]
        ctx.page = ctx.shared["statements_page"]
        typ = await ctx.resolve(T["stmt_type"])
        r1 = await select_when_ready(typ, s["type"])
        period = await ctx.resolve(T["period"])
        r2 = await select_when_ready(period, s["period"])        # dependent on the type
        fmt = await ctx.resolve(format_target(s.get("format", "PDF")))
        await fmt.check()
        box = await ctx.resolve(T["txns"])
        await box.set_checked(bool(s.get("include_transactions", True)))
        ctx.notes["dependent_field"] = {"parent": r1["selected"]["text"], "child": r2["selected"]["text"],
                                        "child_options_after_parent": r2["options_available"]}
        ctx.notes["form_frame"] = "iframe 'statement-request'"

    async def capture(self, ctx: RunContext):
        page = ctx.page = ctx.shared["statements_page"]
        method = self.inputs.get("capture", {}).get("method", "download")
        gen = await ctx.resolve(T["generate"])
        async with page.context.expect_page() as new_tab:          # quirk: new tab
            await gen.click()
        tab = await new_tab.value
        await tab.wait_for_load_state("domcontentloaded")
        ctx.page = tab
        if "Not found" in (await tab.title()):
            raise FinalError("portal says the requested statement does not exist")
        if method == "print_pdf":
            await ctx.print_pdf(tab, f"statement_{self.inputs['statement']['period']}.pdf")
        else:
            link = await ctx.resolve(T["download"], page=tab)
            async with tab.expect_download() as dl:                  # quirk: native download
                await link.click()
            await ctx.save_download(await dl.value, "native_download", tab.url)
        ctx.notes["new_tab"] = True

    @classmethod
    def target_sets(cls):
        return {
            "login": [T["username"], T["password"], T["continue"]],
            "statement_form": [T["stmt_type"], T["period"], T["txns"],
                               format_target("PDF"), T["generate"]],
        }
