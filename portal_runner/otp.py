"""Second-factor code providers.

Contract (from the brief):  ``async def get_code(challenge) -> str``

* ``TotpProvider`` - the real implementation used for GitHub: RFC 6238 TOTP
  computed from the base32 secret you get when enabling 2FA.
* ``ImapProvider`` - polls a mailbox for an emailed code (GitHub "verify your
  device", e-commerce OTP mails). Optional, configured by env vars.

Codes are registered with the redactor the moment they are produced and are
never logged.
"""
from __future__ import annotations

import asyncio
import base64
import email
import hashlib
import hmac
import imaplib
import logging
import re
import struct
import time
from dataclasses import dataclass, field
from email.header import decode_header
from typing import Protocol

from .redact import REDACTOR

log = logging.getLogger("otp")


@dataclass
class Challenge:
    portal: str
    kind: str = "totp"          # totp | email | sms
    attempt: int = 1            # 2 means the previous code was rejected
    issued_at: float = field(default_factory=time.time)  # for inbox polling: ignore older mail
    hint: str = ""


class CodeProvider(Protocol):
    async def get_code(self, challenge: Challenge) -> str: ...


# ---------------------------------------------------------------- TOTP
def _b32decode(secret: str) -> bytes:
    s = re.sub(r"[\s-]", "", secret).upper()
    s += "=" * (-len(s) % 8)
    return base64.b32decode(s)


def totp_at(secret_b32: str, for_time: float, digits: int = 6, period: int = 30, algorithm: str = "sha1") -> str:
    key = _b32decode(secret_b32)
    counter = int(for_time // period)
    mac = hmac.new(key, struct.pack(">Q", counter), getattr(hashlib, algorithm)).digest()
    offset = mac[-1] & 0x0F
    value = (struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(value).zfill(digits)


class TotpProvider:
    """Computes TOTP codes. On a retry (``challenge.attempt > 1``) or when the
    current window's code was already used in this process, it waits for the
    next 30 s window: portals reject a replayed code, and a code computed in
    the last couple of seconds of its window often expires in flight."""

    def __init__(self, secret_b32: str, digits: int = 6, period: int = 30,
                 algorithm: str = "sha1", min_remaining: float = 3.0):
        _b32decode(secret_b32)  # validate early, fail fast on a typo
        self._secret = secret_b32
        self.digits, self.period, self.algorithm = digits, period, algorithm
        self.min_remaining = min_remaining
        self._last_step: int | None = None
        REDACTOR.register(secret_b32, "totp-secret")

    async def get_code(self, challenge: Challenge) -> str:
        now = time.time()
        step = int(now // self.period)
        remaining = self.period - (now % self.period)
        if challenge.attempt > 1 or step == self._last_step or remaining < self.min_remaining:
            log.info("totp: waiting %.1fs for the next time window (attempt %d)", remaining + 0.5, challenge.attempt)
            await asyncio.sleep(remaining + 0.5)
            step += 1
        self._last_step = step
        code = totp_at(self._secret, step * self.period + 1, self.digits, self.period, self.algorithm)
        REDACTOR.register(code, "code")
        log.info("totp: code issued for %s (attempt %d)", challenge.portal, challenge.attempt)
        return code


# ---------------------------------------------------------------- IMAP
class ImapProvider:
    """Polls an IMAP inbox for the newest message that arrived after the
    challenge and matches ``sender``/``subject``; extracts the code with
    ``pattern``. Runs the blocking imaplib calls in a worker thread."""

    def __init__(self, host: str, user: str, password: str, *, sender: str = "", subject: str = "",
                 pattern: str = r"\b(\d{6,8})\b", folder: str = "INBOX", timeout: float = 120, poll: float = 5):
        self.host, self.user, self.password = host, user, password
        self.sender, self.subject, self.folder = sender, subject, folder
        self.pattern = re.compile(pattern)
        self.timeout, self.poll = timeout, poll
        REDACTOR.register(password, "imap-password")
        REDACTOR.register(user, "account")

    def _fetch_once(self, since_ts: float, seen: set[bytes]) -> str | None:
        with imaplib.IMAP4_SSL(self.host) as m:
            m.login(self.user, self.password)
            m.select(self.folder)
            crit = ["UNSEEN"]
            if self.sender:
                crit += ["FROM", f'"{self.sender}"']
            if self.subject:
                crit += ["SUBJECT", f'"{self.subject}"']
            typ, data = m.search(None, *crit)
            ids = (data[0] or b"").split()
            for mid in reversed(ids):
                if mid in seen:
                    continue
                typ, msg_data = m.fetch(mid, "(RFC822)")
                msg = email.message_from_bytes(msg_data[0][1])
                date = email.utils.parsedate_to_datetime(msg.get("Date")) if msg.get("Date") else None
                if date and date.timestamp() < since_ts - 30:
                    seen.add(mid)
                    continue
                body = _text_of(msg)
                match = self.pattern.search(body)
                seen.add(mid)
                if match:
                    m.store(mid, "+FLAGS", "\\Seen")
                    return match.group(1)
        return None

    async def get_code(self, challenge: Challenge) -> str:
        deadline = time.time() + self.timeout
        seen: set[bytes] = set()
        while time.time() < deadline:
            code = await asyncio.to_thread(self._fetch_once, challenge.issued_at, seen)
            if code:
                REDACTOR.register(code, "code")
                log.info("imap: code received for %s (attempt %d)", challenge.portal, challenge.attempt)
                return code
            await asyncio.sleep(self.poll)
        raise TimeoutError("no code arrived in the inbox in time")


def _text_of(msg: email.message.Message) -> str:
    parts = []
    subj = msg.get("Subject", "")
    parts.append("".join(t.decode(c or "utf-8", "ignore") if isinstance(t, bytes) else t for t, c in decode_header(subj)))
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_type() in ("text/plain", "text/html"):
            payload = part.get_payload(decode=True) or b""
            txt = payload.decode(part.get_content_charset() or "utf-8", "ignore")
            parts.append(re.sub(r"<[^>]+>", " ", txt))
    return "\n".join(parts)


def provider_from_env(prefix: str, env: dict) -> CodeProvider | None:
    """``{PREFIX}_TOTP_SECRET`` -> TOTP; else ``{PREFIX}_IMAP_HOST`` etc -> IMAP."""
    secret = env.get(f"{prefix}_TOTP_SECRET")
    if secret:
        return TotpProvider(secret)
    host = env.get(f"{prefix}_IMAP_HOST") or env.get("IMAP_HOST")
    if host:
        return ImapProvider(host, env.get("IMAP_USER", ""), env.get("IMAP_PASSWORD", ""),
                            sender=env.get(f"{prefix}_IMAP_SENDER", ""), subject=env.get(f"{prefix}_IMAP_SUBJECT", ""))
    return None
