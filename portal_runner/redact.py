"""Redaction of credentials, one-time codes and account identifiers.

Every string that leaves the process (logs, manifest, evidence bundle) goes
through ``REDACTOR.scrub``. Secrets are *registered* at runtime (password,
TOTP secret, every code the provider issues, username, account ids), and a
few generic patterns catch what was never registered (emails, codes next to
the word "code", tokens in query strings, hidden/password input values).
"""
from __future__ import annotations

import logging
import re
import threading
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# "code: 123456", "otp=123456", "totp 12345678"
_CODE_CTX = re.compile(r"(?i)\b((?:otp|totp|code|passcode|pin)[\"'\s:=]{1,4})\d{4,8}\b")
_SENSITIVE_QS = re.compile(r"(?i)(code|otp|token|password|passwd|secret|session|sid|state|key|auth|sig)")
_INPUT_TAG = re.compile(r"<input\b[^>]*>", re.I | re.S)
_VALUE_ATTR = re.compile(r"""(\bvalue\s*=\s*)("[^"]*"|'[^']*'|[^\s>]+)""", re.I)
_SENSITIVE_INPUT = re.compile(
    r"""(?i)type\s*=\s*["']?(password|hidden)|(name|id|autocomplete)\s*=\s*["']?[^"'\s>]*(otp|code|token|password|secret|csrf)""")
_META_TOKEN = re.compile(r"""(<meta\b[^>]*name\s*=\s*["'][^"']*(csrf|token)[^"']*["'][^>]*content\s*=\s*)("[^"]*"|'[^']*')""", re.I)


class Redactor:
    def __init__(self) -> None:
        self._secrets: dict[str, str] = {}
        self._lock = threading.Lock()

    def register(self, value: Any, label: str = "secret") -> None:
        """Remember a value that must never be written anywhere."""
        if value is None:
            return
        v = str(value).strip()
        if len(v) < 4:  # too short to redact safely without mangling text
            return
        with self._lock:
            self._secrets[v] = label
            # also catch the URL-encoded and lower-case forms
            from urllib.parse import quote
            self._secrets.setdefault(quote(v, safe=""), label)
            if v.lower() != v:
                self._secrets.setdefault(v.lower(), label)

    def secrets(self) -> list[str]:
        with self._lock:
            return list(self._secrets)

    def scrub(self, text: Any) -> Any:
        if text is None:
            return text
        s = str(text)
        with self._lock:
            items = sorted(self._secrets.items(), key=lambda kv: len(kv[0]), reverse=True)
        for value, label in items:
            if value in s:
                s = s.replace(value, f"[REDACTED:{label}]")
        s = _EMAIL.sub("[REDACTED:email]", s)
        s = _CODE_CTX.sub(lambda m: m.group(1) + "[REDACTED:code]", s)
        return s

    def scrub_url(self, url: str | None) -> str | None:
        if not url:
            return url
        try:
            parts = urlsplit(url)
            q = [(k, "[REDACTED]" if _SENSITIVE_QS.search(k) else v) for k, v in parse_qsl(parts.query, keep_blank_values=True)]
            url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q, safe="[]:"), ""))
        except ValueError:
            pass
        return self.scrub(url)

    def scrub_html(self, html: str) -> str:
        def fix_input(m: re.Match) -> str:
            tag = m.group(0)
            if _SENSITIVE_INPUT.search(tag):
                tag = _VALUE_ATTR.sub(lambda v: v.group(1) + '"[REDACTED]"', tag)
            return tag
        html = _INPUT_TAG.sub(fix_input, html)
        html = _META_TOKEN.sub(lambda m: m.group(1) + '"[REDACTED]"', html)
        return self.scrub(html)

    def scrub_obj(self, obj: Any) -> Any:
        if isinstance(obj, dict):
            return {k: self.scrub_obj(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.scrub_obj(v) for v in obj]
        if isinstance(obj, str):
            return self.scrub_url(obj) if obj.startswith(("http://", "https://")) else self.scrub(obj)
        return obj


REDACTOR = Redactor()


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return REDACTOR.scrub(super().format(record))


def setup_logging(log_file=None, level=logging.INFO) -> None:
    root = logging.getLogger()
    root.setLevel(level)
    fmt = RedactingFormatter("%(asctime)s %(levelname)-5s %(name)s | %(message)s", "%H:%M:%S")
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers):
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)
    if log_file:
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
        return fh
    return None
