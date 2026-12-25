"""Tests for the 2-service isolated sandbox architecture (Service A <-> Service B)."""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from pytestgen_ai import api as api_module
from pytestgen_ai import sandbox_client, sandbox_runner
from pytestgen_ai import verifier as verifier_module
from pytestgen_ai.ratelimit import SlidingWindowQuota
from pytestgen_ai.sandbox_client import (
    SandboxRunnerError,
    clear_oidc_token_cache,
    run_pytest_in_remote_sandbox,
)


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        if data_lines:
            events.append((event_name, json.loads("\n".join(data_lines))))
    return events


def test_sandbox_runner_health_and_execution(monkeypatch):
    monkeypatch.delenv("SANDBOX_RUNNER_TOKEN", raising=False)
    client = TestClient(sandbox_runner.app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["service"] == "sandbox-runner"

    resp = client.post(
        "/run",
        json={
            "source_filename": "math_mod.py",
            "test_filename": "test_math_mod.py",
            "source_code": (
                "def sign(x: int) -> str:\n"
                "    if x >= 0:\n"
                "        return 'pos'\n"
                "    return 'neg'\n"
            ),
            "test_code": (
                "from math_mod import sign\n\n"
                "def test_sign_pos():\n"
                "    assert sign(5) == 'pos'\n"
            ),
            "branch": True,
            "timeout": 15,
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["passed"] == 1
    assert body["failed"] == 0
    assert body["returncode"] == 0
    assert body["coverage"]["line_percent"] < 100.0
    assert 4 in body["coverage"]["missing_lines"]


def test_sandbox_runner_enforces_token_and_ast_safety(monkeypatch):
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "super-secret-runner-token")
    client = TestClient(sandbox_runner.app)

    # Missing or wrong token rejected
    unauth = client.post(
        "/run",
        json={"source_code": "def f(): return 1\n", "test_code": "def test_f(): assert True\n"},
    )
    assert unauth.status_code == 401

    wrong = client.post(
        "/run",
        headers={"X-Sandbox-Token": "wrong-token"},
        json={"source_code": "def f(): return 1\n", "test_code": "def test_f(): assert True\n"},
    )
    assert wrong.status_code == 401

    # Valid token + unsafe source code blocked with 400
    bad_src = client.post(
        "/run",
        headers={"X-Sandbox-Token": "super-secret-runner-token"},
        json={
            "source_code": "import subprocess\ndef f(): return subprocess.run(['ls'])\n",
            "test_code": "def test_f(): assert True\n",
        },
    )
    assert bad_src.status_code == 400
    assert "sandbox security policy" in bad_src.json()["detail"].lower()

    # Valid token + unsafe generated test returns structured SandboxViolationError failure
    bad_test = client.post(
        "/run",
        headers={"X-Sandbox-Token": "super-secret-runner-token"},
        json={
            "source_code": "def f(): return 1\n",
            "test_code": "import subprocess\ndef test_f(): subprocess.run(['id'])\n",
        },
    )
    assert bad_test.status_code == 200
    assert bad_test.json()["failures"][0]["error_type"] == "SandboxViolationError"


def test_two_service_self_healing_flow_never_runs_local_pytest(monkeypatch, respx_mock):
    """Service A delegates initial run + self-heal re-verification to Service B over HTTP."""

    class SequenceProvider:
        def __init__(self, replies: list[str]) -> None:
            self.replies = list(replies)

        async def complete(self, prompt: str, system: str = "") -> str:
            return self.replies.pop(0)

    provider = SequenceProvider(
        [
            # Initial generated test has a deliberate bug -> triggers Service B fail + self-heal
            (
                "def test_double_pos():\n    assert double(4) == 999\n\n"
                "def test_double_zero():\n    assert double(0) == 0\n"
            ),
            # Repaired test sent back to Service B -> passes with 100% line & branch coverage
            "def test_double_pos():\n    assert double(4) == 8\n",
        ]
    )

    monkeypatch.setattr(api_module, "get_llm_provider", lambda **kwargs: provider)
    monkeypatch.setattr(
        api_module,
        "playground_quota",
        SlidingWindowQuota(max_requests=5, window_seconds=3600.0),
    )
    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://sandbox-b.internal")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "shared-dev-token")

    # Guarantee Service A NEVER calls local run_pytest_with_coverage directly!
    def _forbid_local_pytest(*args, **kwargs):
        raise AssertionError("Service A must not execute pytest locally when SANDBOX_RUNNER_URL is set")

    monkeypatch.setattr(verifier_module, "run_pytest_with_coverage", _forbid_local_pytest)

    # Forward HTTP calls from Service A's sandbox_client straight into real Service B app
    runner_client = TestClient(sandbox_runner.app)
    remote_calls = 0

    def _forward_to_service_b(request: httpx.Request) -> httpx.Response:
        nonlocal remote_calls
        remote_calls += 1
        assert request.headers.get("X-Sandbox-Token") == "shared-dev-token"
        resp = runner_client.post(
            "/run",
            headers={"X-Sandbox-Token": request.headers["X-Sandbox-Token"]},
            json=json.loads(request.content.decode("utf-8")),
        )
        return httpx.Response(resp.status_code, json=resp.json())

    respx_mock.post("http://sandbox-b.internal/run").mock(side_effect=_forward_to_service_b)

    service_a = TestClient(api_module.app)
    resp = service_a.post(
        "/api/playground/stream",
        json={
            "filename": "calculator.py",
            "code": (
                "def double(x: int) -> int:\n"
                "    if x == 0:\n"
                "        return 0\n"
                "    return x * 2\n"
            ),
            "provider": "groq",
            "verify": True,
            "branch_cov": True,
        },
    )
    assert resp.status_code == 200
    events = _parse_sse_events(resp.text)
    stages = [data["stage"] for name, data in events if name == "status"]
    assert stages == ["ast_parsed", "generating", "verifying", "self_healing", "verified"]

    complete = next(data for name, data in events if name == "complete")
    assert complete["passed"] == 2
    assert complete["failed"] == 0
    assert complete["retries_used"] == 1
    assert complete["line_coverage"] == 100.0
    assert complete["branch_coverage"] == 100.0
    assert remote_calls == 2


@pytest.mark.asyncio
async def test_sandbox_client_fetches_and_caches_cloud_run_oidc_token(monkeypatch, respx_mock):
    clear_oidc_token_cache()
    monkeypatch.delenv("SANDBOX_RUNNER_TOKEN", raising=False)
    monkeypatch.setenv("SANDBOX_RUNNER_USE_OIDC", "1")

    meta_route = respx_mock.get(sandbox_client._GCE_METADATA_IDENTITY_URL).mock(
        return_value=httpx.Response(200, text="eyJhbGciOiJSUzI1NiJ9.mock_oidc_token")
    )

    def _runner_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer eyJhbGciOiJSUzI1NiJ9.mock_oidc_token"
        return httpx.Response(200, json={"passed": 1, "failed": 0, "returncode": 0})

    runner_route = respx_mock.post("https://sandbox-b-123.run.app/run").mock(
        side_effect=_runner_handler
    )

    r1 = await run_pytest_in_remote_sandbox(
        runner_url="https://sandbox-b-123.run.app",
        source_code="def a(): return 1\n",
        test_code="def test_a(): assert True\n",
        source_filename="a.py",
        test_filename="test_a.py",
    )
    r2 = await run_pytest_in_remote_sandbox(
        runner_url="https://sandbox-b-123.run.app",
        source_code="def a(): return 1\n",
        test_code="def test_a(): assert True\n",
        source_filename="a.py",
        test_filename="test_a.py",
    )
    assert r1.passed == 1 and r2.passed == 1
    assert runner_route.call_count == 2
    # Metadata server queried only once thanks to in-memory OIDC token cache
    assert meta_route.call_count == 1
    clear_oidc_token_cache()


@pytest.mark.asyncio
async def test_sandbox_client_fails_closed_on_runner_outage(respx_mock):
    respx_mock.post("http://sandbox-down.internal/run").mock(
        return_value=httpx.Response(503, text="Service Unavailable")
    )
    with pytest.raises(SandboxRunnerError):
        await run_pytest_in_remote_sandbox(
            runner_url="http://sandbox-down.internal",
            source_code="def a(): return 1\n",
            test_code="def test_a(): assert True\n",
            source_filename="a.py",
            test_filename="test_a.py",
        )
