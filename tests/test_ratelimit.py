"""Tests for per-IP sliding-window rate limiting and BYOK quota bypass."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from pytestgen_ai import api as api_module
from pytestgen_ai.ratelimit import SlidingWindowQuota


class StubProvider:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls = 0

    async def complete(self, prompt: str, system: str = "") -> str:
        self.calls += 1
        return self.reply


def test_sliding_window_enforces_limit_and_recovers_after_window():
    now = [1000.0]
    quota = SlidingWindowQuota(max_requests=2, window_seconds=60.0, clock=lambda: now[0])

    # Peek before any usage
    initial = quota.peek("1.2.3.4")
    assert initial.allowed is True
    assert initial.remaining == 2

    # First two requests succeed
    r1 = quota.check_and_consume("1.2.3.4")
    assert r1.allowed is True
    assert r1.remaining == 1

    now[0] += 10.0
    r2 = quota.check_and_consume("1.2.3.4")
    assert r2.allowed is True
    assert r2.remaining == 0

    # Third request within 60s is blocked with accurate Retry-After
    now[0] += 5.0
    r3 = quota.check_and_consume("1.2.3.4")
    assert r3.allowed is False
    assert r3.remaining == 0
    assert r3.retry_after_seconds == 45

    # Different IP is unaffected
    other = quota.check_and_consume("9.9.9.9")
    assert other.allowed is True
    assert other.remaining == 1

    # Advance clock past the oldest hit (t=1000 + 60 = 1060) -> slot opens again!
    now[0] = 1061.0
    r4 = quota.check_and_consume("1.2.3.4")
    assert r4.allowed is True
    assert r4.remaining == 0


def test_byok_bypasses_quota_and_does_not_consume_free_runs():
    quota = SlidingWindowQuota(max_requests=1, window_seconds=3600.0)

    # BYOK run does not decrement free quota
    byok_first = quota.check_and_consume("5.5.5.5", has_byok=True)
    assert byok_first.allowed is True
    assert byok_first.unlimited is True
    assert quota.peek("5.5.5.5").remaining == 1

    # Exhaust the 1 free run
    free_run = quota.check_and_consume("5.5.5.5", has_byok=False)
    assert free_run.allowed is True
    assert free_run.remaining == 0

    blocked = quota.check_and_consume("5.5.5.5", has_byok=False)
    assert blocked.allowed is False

    # BYOK still works even when free quota is 0!
    byok_after = quota.check_and_consume("5.5.5.5", has_byok=True)
    assert byok_after.allowed is True
    assert byok_after.unlimited is True


def test_sliding_window_rejects_non_positive_config():
    with pytest.raises(ValueError):
        SlidingWindowQuota(max_requests=0)
    with pytest.raises(ValueError):
        SlidingWindowQuota(max_requests=5, window_seconds=0)


def test_api_quota_endpoint_and_stream_rate_limit_with_byok_bypass(monkeypatch):
    stub = StubProvider("def test_inc():\n    assert inc(1) == 2\n")
    monkeypatch.setattr(api_module, "get_llm_provider", lambda **kwargs: stub)
    monkeypatch.setattr(
        api_module,
        "playground_quota",
        SlidingWindowQuota(max_requests=2, window_seconds=3600.0),
    )

    client = TestClient(api_module.app)
    ip_headers = {"X-Forwarded-For": "203.0.113.42, 10.0.0.1"}
    payload = {
        "code": "def inc(x: int) -> int:\n    return x + 1\n",
        "filename": "inc_mod.py",
        "provider": "groq",
        "verify": False,
    }

    # Initial quota check
    q0 = client.get("/api/quota", headers=ip_headers)
    assert q0.status_code == 200
    assert q0.json()["remaining"] == 2
    assert q0.json()["unlimited"] is False

    # Quota check with BYOK header shows unlimited
    q_byok = client.get("/api/quota", headers={**ip_headers, "X-LLM-API-Key": "gsk_user_key"})
    assert q_byok.status_code == 200
    assert q_byok.json()["unlimited"] is True

    # Malicious code rejected by sandbox must NOT consume free quota
    evil = client.post(
        "/api/playground/stream",
        headers=ip_headers,
        json={"code": "import subprocess\ndef x(): pass\n", "filename": "x.py"},
    )
    assert evil.status_code == 400
    assert client.get("/api/quota", headers=ip_headers).json()["remaining"] == 2

    # Run #1 and #2 succeed and decrement quota to 0
    r1 = client.post("/api/playground/stream", headers=ip_headers, json=payload)
    assert r1.status_code == 200
    assert '"remaining": 1' in r1.text

    r2 = client.post("/api/playground/stream", headers=ip_headers, json=payload)
    assert r2.status_code == 200
    assert '"remaining": 0' in r2.text

    # Run #3 without BYOK hits HTTP 429 with Retry-After header and PyPI install guidance
    r3 = client.post("/api/playground/stream", headers=ip_headers, json=payload)
    assert r3.status_code == 429
    assert int(r3.headers["Retry-After"]) >= 1
    detail = r3.json()["detail"]
    assert "pip install pytestgen-ai" in detail
    assert "https://pypi.org/project/pytestgen-ai/" in detail
    assert "BYOK" in detail

    # Run #4 WITH BYOK header succeeds immediately!
    r4 = client.post(
        "/api/playground/stream",
        headers={**ip_headers, "X-LLM-API-Key": "gsk_my_own_key"},
        json=payload,
    )
    assert r4.status_code == 200
    assert '"unlimited": true' in r4.text


def test_api_generate_enforces_quota_and_byok_bypass(monkeypatch):
    stub = StubProvider("def test_hi():\n    assert hi() == 'hi'\n")
    monkeypatch.setattr(api_module, "get_llm_provider", lambda **kwargs: stub)
    monkeypatch.setattr(
        api_module,
        "playground_quota",
        SlidingWindowQuota(max_requests=1, window_seconds=3600.0),
    )

    client = TestClient(api_module.app)
    code = b"def hi() -> str:\n    return 'hi'\n"
    ip_headers = {"X-Real-IP": "198.51.100.7"}

    first = client.post(
        "/generate",
        headers=ip_headers,
        files={"file": ("hi.py", code, "text/x-python")},
    )
    assert first.status_code == 200

    second = client.post(
        "/generate",
        headers=ip_headers,
        files={"file": ("hi.py", code, "text/x-python")},
    )
    assert second.status_code == 429

    byok = client.post(
        "/generate",
        headers={**ip_headers, "X-LLM-API-Key": "gsk_custom_key"},
        files={"file": ("hi.py", code, "text/x-python")},
    )
    assert byok.status_code == 200


def test_x_forwarded_for_uses_last_ip_to_prevent_spoofing(monkeypatch):
    stub = StubProvider("def test_ok():\n    assert ok() == 1\n")
    monkeypatch.setattr(api_module, "get_llm_provider", lambda **kwargs: stub)
    monkeypatch.setattr(
        api_module,
        "playground_quota",
        SlidingWindowQuota(max_requests=1, window_seconds=3600.0),
    )

    client = TestClient(api_module.app)
    payload = {"code": "def ok() -> int:\n    return 1\n", "filename": "ok.py", "verify": False}

    # Attacker tries spoofing the leftmost IP while Cloud Run appends the true IP at the end
    r1 = client.post(
        "/api/playground/stream",
        headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.99"},
        json=payload,
    )
    assert r1.status_code == 200

    r2 = client.post(
        "/api/playground/stream",
        headers={"X-Forwarded-For": "9.9.9.9, 203.0.113.99"},
        json=payload,
    )
    assert r2.status_code == 429

    # Different real (right-most) client IP still has its own quota
    r3 = client.post(
        "/api/playground/stream",
        headers={"X-Forwarded-For": "9.9.9.9, 198.51.100.55"},
        json=payload,
    )
    assert r3.status_code == 200
