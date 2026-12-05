"""Fast tests: no browser, no network."""
import asyncio
import json
import time

import pytest

from portal_runner.otp import Challenge, TotpProvider, totp_at
from portal_runner.redact import Redactor
from portal_runner.retry import FinalError, RetryableError, RetryOutcome, RetryPolicy, is_retryable, with_retry
from portal_runner.session import SessionStore
from portal_runner.offline import corrupt_state, mutate_html

RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # base32 of "12345678901234567890"


@pytest.mark.parametrize("t,expected", [(59, "94287082"), (1111111109, "07081804"),
                                        (1234567890, "89005924"), (2000000000, "69279037")])
def test_totp_rfc6238_vectors(t, expected):
    assert totp_at(RFC_SECRET, t, digits=8) == expected


def test_totp_retry_waits_for_next_window(monkeypatch):
    slept = []

    async def fake_sleep(s):
        slept.append(s)
    monkeypatch.setattr("portal_runner.otp.asyncio.sleep", fake_sleep)
    p = TotpProvider(RFC_SECRET, min_remaining=0)
    c1 = asyncio.run(p.get_code(Challenge("t", attempt=1)))
    c2 = asyncio.run(p.get_code(Challenge("t", attempt=2)))
    assert c1 != c2 or slept, "second attempt must move to a new window"
    assert slept, "provider should wait for the next window on retry"


def test_redaction_of_secrets_codes_and_inputs():
    r = Redactor()
    r.register("hunter2-password", "password")
    r.register("alice_dev", "account")
    text = "login alice_dev with hunter2-password, otp=123456, mail alice@example.com"
    out = r.scrub(text)
    assert "hunter2" not in out and "alice_dev" not in out and "123456" not in out and "example.com" not in out
    html = '<input type="password" value="hunter2-password"><input name="app_otp" value="654321"><input name="q" value="ok">'
    h = r.scrub_html(html)
    assert "654321" not in h and "hunter2" not in h and 'value="ok"' in h
    assert "token=[REDACTED]" in r.scrub_url("https://x.test/cb?token=abc&page=2")


def test_retry_classification_and_budget():
    assert is_retryable(RetryableError()) and not is_retryable(FinalError()) and not is_retryable(KeyError())
    calls = []

    async def flaky(a):
        calls.append(a)
        if a < 3:
            raise RetryableError("503")
        return "ok"
    out = RetryOutcome()
    assert asyncio.run(with_retry(flaky, RetryPolicy(attempts=3, base_delay=0.01), out)) == "ok"
    assert len(out.history) == 2

    async def final(a):
        calls.append(a)
        raise FinalError("bad input")
    out2 = RetryOutcome()
    with pytest.raises(FinalError):
        asyncio.run(with_retry(final, RetryPolicy(attempts=3, base_delay=0.01), out2))
    assert len(out2.history) == 1  # final errors are not retried


def test_session_store_treats_damage_as_dead(tmp_path):
    store = SessionStore(tmp_path, "p")
    assert store.load()[0] is None
    store.path.write_text(json.dumps({"cookies": [{"name": "s", "value": "v", "expires": time.time() + 999}], "origins": []}))
    assert store.load()[0] is not None
    corrupt_state(store.path, "expire")
    assert store.load()[0] is None
    store.path.write_text(json.dumps({"cookies": [{"name": "s", "value": "v", "expires": -1}]}))
    corrupt_state(store.path, "truncate")
    state, reason = store.load()
    assert state is None and "unreadable" in reason


def test_mutation_changes_classes_order_and_adds_iframe():
    src = '<html><body><form class="f"><div class="a"><label for="u">User</label><input id="u" class="in"></div>' \
          '<button class="b">Go</button></form></body></html>'
    out = mutate_html(src, seed=1)
    assert 'class="f"' not in out and "<iframe" in out and "srcdoc" in out
