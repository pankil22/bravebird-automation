"""GitHub adapter (real portal): username + password + TOTP.

Path (4 pages deep from the dashboard):
  github.com -> <owner>/<repo> -> Releases -> "Draft a new release" form
  form fields: tag (pick or create), target branch (DEPENDENT: only applies when
  the tag is new), release title, notes, pre-release checkbox
Document: an asset of an existing release (default "Source code (zip)"),
captured as a native download; print-to-PDF of the release page is the
configured fallback.

The form is filled but NOT submitted unless ``draft.submit`` is true in the
input, so a run never changes the repository by default.

GitHub changes its markup often. Every element is described several ways (see
resolver.py) and every lookup is logged with the winning strategy, so when a
strategy stops working you see it in run.log before the run breaks.
"""
from __future__ import annotations

import dataclasses
import logging
import re
from datetime import datetime

from ..otp import Challenge, CodeProvider, provider_from_env
from ..resolver import Target, rx
from ..retry import AuthError, FinalError, RetryableError
from ..session import SessionCheck
from .base import Portal, RunContext, Stage, require
from .common import click_and_wait

log = logging.getLogger("portal.github")
GH = "https://github.com"
I = re.I

T = {
    "username": Target("login.username", role="textbox", name=re.compile(r"username or email", I),
                       label=re.compile(r"username or email", I), near_text=re.compile(r"username or email address", I),
                       near_kind="textbox", structure=["input[name=login]", "input[autocomplete~=username]"],
                       css=["#login_field"]),
    "password": Target("login.password", label=re.compile(r"^\s*password\s*$", I), near_text=rx("Password"),
                       near_kind="password", structure=["input[type=password][name=password]", "input[type=password]"],
                       css=["#password"]),
    "sign_in": Target("login.submit", role="button", name=rx("Sign in"),
                      structure=["input[type=submit][name=commit]", "form[action='/session'] [type=submit]"],
                      css=[".js-sign-in-button"]),
    "otp": Target("2fa.code", role="textbox", name=re.compile(r"(authentication|verification) code", I),
                  label=re.compile(r"(authentication|verification) code", I),
                  near_text=re.compile(r"authentication code", I), near_kind="textbox",
                  structure=["input[autocomplete=one-time-code]", "input[name=app_otp]", "input[name=otp]"],
                  css=["#app_totp", "#otp"]),
    "verify": Target("2fa.verify", role="button", name=re.compile(r"^\s*verify\s*$", I),
                     structure=["form[action*='two-factor'] [type=submit]", "form [type=submit]"]),
    "device_code": Target("device.code", role="textbox", label=re.compile(r"(device )?verification code", I),
                          structure=["input[name=otp]", "input[autocomplete=one-time-code]"], css=["#otp"]),
    "releases_link": Target("nav.releases", role="link", name=re.compile(r"^\s*releases(\s+\d+)?\s*$", I)),
    "new_release": Target("nav.new_release", role="link", name=re.compile(r"draft a new release", I),
                          structure=["a[href$='/releases/new']"]),
    "tag_picker": Target("form.tag_picker", role="button", name=re.compile(r"(choose|select) (a )?tag|^\s*tag\s*$", I),
                         structure=["summary:has-text('Choose a tag')", "button:has-text('Choose a tag')",
                                    "button:has-text('Select tag')"]),
    "tag_filter": Target("form.tag_filter", role="textbox", name=re.compile(r"(find|search|create).*tag|tag name", I),
                         label=re.compile(r"(find|search|create).*tag|tag", I),
                         structure=["input[placeholder*='tag' i]", "input[name='release[tag_name]']"],
                         css=["#tag-name", ".js-release-tag-field"]),
    "target_picker": Target("form.target_picker", role="button", name=re.compile(r"^\s*target\b", I),
                            structure=["summary:has-text('Target')", "button:has-text('Target')"]),
    "target_filter": Target("form.target_filter", role="textbox", name=re.compile(r"(filter|find|search).*branch", I),
                            structure=["input[placeholder*='branch' i]"]),
    "title": Target("form.title", role="textbox", name=re.compile(r"release title|^\s*title\s*$", I),
                    label=re.compile(r"release title|^\s*title\s*$", I), near_text=re.compile(r"release title", I),
                    near_kind="textbox", structure=["input[name='release[name]']", "input[placeholder*='title' i]"],
                    css=["#release_name"]),
    "notes": Target("form.notes", role="textbox", name=re.compile(r"describe this release|release notes|description", I),
                    label=re.compile(r"describe this release|release notes|description", I),
                    near_kind="textarea", structure=["textarea[name='release[body]']", "form textarea"],
                    css=["#release_body"]),
    "prerelease": Target("form.prerelease", role="checkbox", name=re.compile(r"pre-?release", I),
                         label=re.compile(r"pre-?release", I), near_text=re.compile(r"set as a pre-?release", I),
                         near_kind="checkbox", structure=["input[type=checkbox][name='release[prerelease]']"]),
    "save_draft": Target("form.save_draft", role="button", name=re.compile(r"save draft", I),
                         structure=["button[value=draft]", "button[name=draft]"]),
    "assets_toggle": Target("release.assets", role="button", name=re.compile(r"^\s*assets\b", I),
                            structure=["details summary:has-text('Assets')"], require_visible=True),
}


def _expand(s: str) -> str:
    now = datetime.now()
    return (s.replace("{date}", now.strftime("%Y-%m-%d")).replace("{datetime}", now.strftime("%Y%m%d-%H%M%S"))
            .replace("{stamp}", now.strftime("%Y%m%d%H%M")))


class GitHubPortal(Portal):
    name = "github"
    mask_selectors = ["img.avatar", "img.avatar-user", "[data-login]"]

    def __init__(self, inputs, env):
        super().__init__(inputs, env)
        self.repo = inputs["repo"].strip("/")
        if self.repo.count("/") != 1:
            raise SystemExit("input 'repo' must look like owner/name")

    @property
    def username(self) -> str:
        return require(self.env, "GITHUB_USERNAME")

    def secrets(self):
        out = [(self.env.get("GITHUB_PASSWORD"), "password"), (self.env.get("GITHUB_TOTP_SECRET"), "totp-secret"),
               (self.env.get("GITHUB_USERNAME"), "account"), (self.env.get("GITHUB_EMAIL"), "account")]
        return [(v, l) for v, l in out if v]

    def code_provider(self) -> CodeProvider:
        p = provider_from_env("GITHUB", self.env)
        if p is None:
            raise FinalError("set GITHUB_TOTP_SECRET (base32 secret shown as 'setup key' when enabling 2FA)")
        return p

    # ------------------------------------------------------------ session
    async def check_session(self, ctx: RunContext) -> SessionCheck:
        """github.com/ does not redirect a logged-out visitor - it shows the
        marketing page - so 'not redirected' proves nothing. We require:
        no login URL, the <meta name=user-login> identity equal to our user,
        and /settings/profile answering 200 without a redirect."""
        page, reasons = ctx.page, []
        resp = await page.goto(GH + "/", wait_until="domcontentloaded")
        if resp and resp.status >= 500:
            raise RetryableError(f"probe got HTTP {resp.status}")
        url_ok = "/login" not in page.url and "/session" not in page.url
        reasons.append("url: not redirected" if url_ok else "url: redirected to login")
        meta = page.locator('meta[name="user-login"]')
        who = (await meta.get_attribute("content") or "") if await meta.count() else ""
        marker_ok = who.lower() == self.username.lower()
        reasons.append("identity marker: matches" if marker_ok else "identity marker: missing or other user")
        api = await ctx.context.request.get(GH + "/settings/profile", max_redirects=0)
        api_ok = api.status == 200
        reasons.append(f"settings probe: HTTP {api.status}")
        return SessionCheck(url_ok and marker_ok and api_ok, reasons)

    # ------------------------------------------------------------ login
    async def login(self, ctx: RunContext, provider: CodeProvider) -> None:
        page = ctx.page
        await ctx.goto(GH + "/login")
        await (await ctx.resolve(T["username"])).fill(self.username)
        await (await ctx.resolve(T["password"])).fill(require(self.env, "GITHUB_PASSWORD"))
        await click_and_wait(page, await ctx.resolve(T["sign_in"]))

        if re.search(r"/(login|session)$", page.url):
            flash = await page.locator(".flash-error, [role=alert]").all_inner_texts()
            raise AuthError("sign-in rejected: " + (" ".join(flash).strip()[:200] or "still on login page"))
        if "/sessions/verified-device" in page.url:
            await self._second_factor(ctx, provider, kind="email", field=T["device_code"])
            return
        if "/sessions/two-factor" in page.url:
            if not re.search(r"/two-factor(/app)?$", page.url):   # webauthn / mobile prompt first
                log.info("login: switching 2FA method to authenticator app")
                await ctx.goto(GH + "/sessions/two-factor/app")
            await self._second_factor(ctx, provider, kind="totp", field=T["otp"])
            return
        ctx.notes["second_factor"] = "not requested by GitHub (is 2FA enabled on this account?)"
        log.warning("login: GitHub did not ask for a second factor")

    async def _second_factor(self, ctx: RunContext, provider: CodeProvider, kind: str, field: Target):
        page = ctx.page
        for attempt in (1, 2):
            code = await provider.get_code(Challenge("github", kind, attempt))
            box = await ctx.resolve(field)
            await box.fill(code)                 # GitHub auto-submits on the 6th digit
            try:
                await page.wait_for_url(lambda u: "two-factor" not in u and "verified-device" not in u, timeout=4000)
            except Exception:  # noqa: BLE001 - not auto-submitted; press Verify
                try:
                    btn = await ctx.resolve(T["verify"], timeout_ms=2000)
                    await btn.click()
                    await page.wait_for_url(lambda u: "two-factor" not in u and "verified-device" not in u, timeout=8000)
                except Exception:  # noqa: BLE001
                    pass
            if "two-factor" not in page.url and "verified-device" not in page.url:
                ctx.notes["second_factor_attempts"] = attempt
                log.info("login: second factor (%s) accepted on attempt %d", kind, attempt)
                return
            log.warning("login: second factor rejected (attempt %d)%s", attempt,
                        " - retrying once with a fresh code" if attempt == 1 else "")
        raise AuthError("second factor rejected twice")

    # ------------------------------------------------------------ flow
    def stages(self) -> list[Stage]:
        return [
            Stage("nav.repo", self.nav_repo),
            Stage("nav.releases", self.nav_releases),
            Stage("nav.new_release", self.nav_new_release),
            Stage("form.fill", self.fill_form),
            Stage("capture.document", self.capture),
        ]

    async def nav_repo(self, ctx: RunContext):
        # from the dashboard, the repo link is in the sidebar; fall back to the URL
        if ctx.page.url.rstrip("/") != GH:
            await ctx.goto(GH + "/")
        link = Target("nav.repo_link", role="link", name=re.compile(rf"^\s*{re.escape(self.repo)}\s*$", I),
                      structure=[f"a[href='/{self.repo}']"])
        try:
            await click_and_wait(ctx.page, await ctx.resolve(link, timeout_ms=5000), re.escape(self.repo))
        except RetryableError:
            log.info("nav: repo not linked from dashboard, opening by URL")
            await ctx.goto(f"{GH}/{self.repo}")

    async def nav_releases(self, ctx: RunContext):
        if not ctx.page.url.rstrip("/").endswith(self.repo):
            await ctx.goto(f"{GH}/{self.repo}")
        t = dataclasses.replace(T["releases_link"], structure=[f"a[href='/{self.repo}/releases']"])
        try:
            await click_and_wait(ctx.page, await ctx.resolve(t, timeout_ms=5000), r"/releases$")
        except RetryableError:
            log.info("nav: no Releases link on the repo page, opening by URL")
            await ctx.goto(f"{GH}/{self.repo}/releases")

    async def nav_new_release(self, ctx: RunContext):
        if not ctx.page.url.endswith("/releases"):
            await ctx.goto(f"{GH}/{self.repo}/releases")
        await click_and_wait(ctx.page, await ctx.resolve(T["new_release"]), r"/releases/new")

    async def fill_form(self, ctx: RunContext):
        d = self.inputs.get("draft", {})
        page = ctx.page
        tag, target = _expand(d.get("tag", "auto-{stamp}")), d.get("target", "main")

        # 1. tag: open the picker, type, choose "create new tag" or the existing tag
        try:
            await (await ctx.resolve(T["tag_picker"], timeout_ms=5000)).click()
        except RetryableError:
            log.info("form: no tag picker button, assuming a plain tag field")
        tag_box = await ctx.resolve(T["tag_filter"])
        await tag_box.fill(tag)
        create = page.get_by_role("menuitem", name=re.compile(r"create new tag", I)).or_(
            page.get_by_role("option", name=re.compile(r"create new tag", I))).or_(
            page.get_by_text(re.compile(rf"create new tag:?\s*{re.escape(tag)}", I)))
        existing = page.get_by_role("menuitemradio", name=rx(tag)).or_(page.get_by_role("option", name=rx(tag)))
        is_new = None
        for _ in range(20):
            if await create.count():
                await create.first.click()
                is_new = True
                break
            if await existing.count():
                await existing.first.click()
                is_new = False
                break
            await page.wait_for_timeout(250)
        if is_new is None:
            await tag_box.press("Enter")
            is_new = True

        # 2. target branch: DEPENDENT on step 1 - only meaningful for a new tag
        dep = {"tag": tag, "tag_is_new": is_new}
        if is_new:
            picker = await ctx.resolve(T["target_picker"])
            await picker.click()
            try:
                await (await ctx.resolve(T["target_filter"], timeout_ms=3000)).fill(target)
            except RetryableError:
                pass
            branch = page.get_by_role("menuitemradio", name=rx(target)).or_(
                page.get_by_role("option", name=rx(target))).or_(page.get_by_role("menuitem", name=rx(target)))
            try:
                await branch.first.click(timeout=5000)
            except Exception as e:  # noqa: BLE001
                raise FinalError(f"branch '{target}' not offered as a release target") from e
            dep["target"] = target
        else:
            dep["target"] = "n/a (existing tag fixes the commit)"
        ctx.notes["dependent_field"] = dep

        # 3. title + notes + pre-release
        await (await ctx.resolve(T["title"])).fill(_expand(d.get("title", "Automation check {date}")))
        await (await ctx.resolve(T["notes"])).fill(_expand(d.get("notes", "Filled by portal_runner.")))
        if "prerelease" in d:
            box = await ctx.resolve(T["prerelease"])
            await box.set_checked(bool(d["prerelease"]))

        if d.get("submit"):
            await click_and_wait(page, await ctx.resolve(T["save_draft"]))
            ctx.notes["draft_saved"] = True
        else:
            ctx.notes["draft_saved"] = False

    async def capture(self, ctx: RunContext):
        rel = self.inputs["release"]
        tag, asset = rel["tag"], rel.get("asset", "Source code (zip)")
        method = self.inputs.get("capture", {}).get("method", "download")
        fallback = self.inputs.get("capture", {}).get("fallback", "print_pdf")
        page = ctx.page
        resp = await page.goto(f"{GH}/{self.repo}/releases/tag/{tag}", wait_until="domcontentloaded")
        if resp and resp.status == 404:
            raise FinalError(f"release '{tag}' not found in the repository")
        await page.wait_for_load_state("load")
        await page.locator("details:has-text('Assets'), a:has-text('Source code')").first.wait_for(
            state="visible", timeout=10000
        )
        try:
            await page.wait_for_load_state("networkidle", timeout=2000)
        except Exception:  # noqa: BLE001
            pass

        if method == "print_pdf":
            await ctx.print_pdf(page, f"release_{tag}.pdf")
            return
        try:  # assets list may be collapsed and lazy-loaded
            toggle = await ctx.resolve(T["assets_toggle"], timeout_ms=2000)
            if await toggle.get_attribute("aria-expanded") == "false":
                await toggle.click()
        except RetryableError:
            pass
        link_t = Target("release.asset_link", role="link", name=re.compile(rf"^\s*{re.escape(asset)}\s*$", I),
                        near_kind="link", structure=[f"a[href$='/{asset}']", f"a:has-text('{asset}')"])
        try:
            link = await ctx.resolve(link_t)
        except RetryableError as e:
            if fallback == "print_pdf":
                log.warning("capture: asset '%s' not found, printing the release page instead", asset)
                await ctx.print_pdf(page, f"release_{tag}.pdf")
                return
            raise FinalError(f"asset '{asset}' not listed on release {tag}") from e
        href = await link.get_attribute("href")
        try:
            async with page.expect_download(timeout=30000) as dl:
                await link.click()
            await ctx.save_download(await dl.value, "native_download", href and (GH + href if href.startswith("/") else href))
        except Exception as e:  # noqa: BLE001 - some assets open inline in a tab instead
            if not href:
                raise
            log.info("capture: no download event (%s); fetching with the session instead", type(e).__name__)
            r = await ctx.context.request.get(GH + href if href.startswith("/") else href)
            if not r.ok:
                raise RetryableError(f"asset fetch HTTP {r.status}") from e
            ctx.save_bytes(await r.body(), href.rsplit("/", 1)[-1], "session_fetch", href)

    @classmethod
    def target_sets(cls):
        return {
            "login": [T["username"], T["password"], T["sign_in"]],
            "two_factor": [T["otp"]],
            "release_form": [T["title"], T["notes"], T["prerelease"]],
        }
