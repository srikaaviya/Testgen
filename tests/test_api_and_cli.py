import json
from pathlib import Path

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from pytestgen_ai import api as api_module
from pytestgen_ai import cli as cli_module
from pytestgen_ai.cli import app as cli_app
from pytestgen_ai.cli import discover_python_files

runner = CliRunner()


class StubProvider:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls = 0

    async def complete(self, prompt: str, system: str = "") -> str:
        self.calls += 1
        return self.reply


def test_api_health():
    client = TestClient(api_module.app)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_api_serves_web_ui_and_samples():
    client = TestClient(api_module.app)

    index_resp = client.get("/")
    assert index_resp.status_code == 200
    assert "pytestgen-ai" in index_resp.text
    assert "quota-badge" not in index_resp.text

    js_resp = client.get("/static/app.js")
    assert js_resp.status_code == 200
    assert "/api/samples" in js_resp.text
    assert "https://pypi.org/project/pytestgen-ai/" in js_resp.text

    samples_resp = client.get("/api/samples")
    assert samples_resp.status_code == 200
    samples = samples_resp.json()["samples"]
    assert len(samples) == 5
    assert samples[0]["filename"] == "pricing_service.py"
    assert "class PricingService" in samples[0]["code"]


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


def test_api_playground_stream_emits_sse_events_in_order(monkeypatch):
    class SequenceProvider:
        def __init__(self, replies: list[str]) -> None:
            self.replies = list(replies)

        async def complete(self, prompt: str, system: str = "") -> str:
            return self.replies.pop(0)

    provider = SequenceProvider(
        [
            # First reply has a wrong assertion to trigger self_healing!
            (
                "def test_double_pos():\n    assert double(4) == 999\n\n"
                "def test_double_zero():\n    assert double(0) == 0\n"
            ),
            # Second reply repairs test_double_pos
            "def test_double_pos():\n    assert double(4) == 8\n",
        ]
    )
    monkeypatch.setattr(api_module, "get_llm_provider", lambda **kwargs: provider)

    client = TestClient(api_module.app)
    resp = client.post(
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
    assert resp.headers["content-type"].startswith("text/event-stream")

    events = _parse_sse_events(resp.text)
    status_stages = [data["stage"] for name, data in events if name == "status"]
    assert status_stages == ["ast_parsed", "generating", "verifying", "self_healing", "verified"]

    complete_events = [data for name, data in events if name == "complete"]
    assert len(complete_events) == 1
    result = complete_events[0]
    assert result["filename"] == "test_calculator.py"
    assert result["passed"] == 2
    assert result["failed"] == 0
    assert result["retries_used"] == 1
    assert result["line_coverage"] == 100.0
    assert result["branch_coverage"] == 100.0


def test_api_playground_stream_emits_error_event_for_syntax_error(monkeypatch):
    monkeypatch.setattr(api_module, "get_llm_provider", lambda **kwargs: StubProvider(""))
    client = TestClient(api_module.app)
    resp = client.post(
        "/api/playground/stream",
        json={"filename": "bad.py", "code": "def broken(:\n    pass\n", "verify": False},
    )
    assert resp.status_code == 200
    events = _parse_sse_events(resp.text)
    assert len(events) == 1
    assert events[0][0] == "error"
    assert "syntax" in events[0][1]["message"].lower()


def test_api_generate_preserves_real_module_name_and_supports_requests_and_verify(monkeypatch):
    stub = StubProvider(
        "def test_double_positive():\n"
        "    assert double(4) == 8\n\n"
        "def test_double_zero():\n"
        "    assert double(0) == 0\n"
    )
    monkeypatch.setattr(api_module, "get_llm_provider", lambda **kwargs: stub)

    client = TestClient(api_module.app)
    code = b"def double(x: int) -> int:\n    if x == 0:\n        return 0\n    return x * 2\n"
    resp = client.post(
        "/generate?verify=true&branch_cov=true",
        files={"file": ("calculator.py", code, "text/x-python")},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["filename"] == "test_calculator.py"
    # Regression check for v0.1.0 bug: must NOT import from tmpXXXX!
    assert "from calculator import double" in body["test_content"]
    assert "from tmp" not in body["test_content"]
    assert body["passed"] == 2
    assert body["failed"] == 0
    assert body["line_coverage"] == 100.0
    assert body["branch_coverage"] == 100.0


def test_api_allows_httpx_files_and_skips_selenium(monkeypatch):
    stub = StubProvider("def test_fetch():\n    assert True\n")
    monkeypatch.setattr(api_module, "get_llm_provider", lambda **kwargs: stub)
    client = TestClient(api_module.app)

    http_code = b"import httpx\ndef fetch():\n    return httpx.get('https://example.com')\n"
    resp = client.post("/generate", files={"file": ("client.py", http_code, "text/x-python")})
    assert resp.status_code == 200
    assert resp.json()["file_type"] == "requests"

    sel_code = b"from selenium import webdriver\ndef open_page():\n    pass\n"
    resp2 = client.post("/generate", files={"file": ("e2e.py", sel_code, "text/x-python")})
    assert resp2.status_code == 400
    assert "selenium" in resp2.json()["detail"]


def test_discover_python_files_skips_tests_venvs_and_init(tmp_path: Path):
    (tmp_path / "app.py").write_text("def ok(): return 1\n", encoding="utf-8")
    (tmp_path / "test_app.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    (tmp_path / "app_test.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    (tmp_path / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "conftest.py").write_text("", encoding="utf-8")
    venv_dir = tmp_path / ".venv" / "lib"
    venv_dir.mkdir(parents=True)
    (venv_dir / "pkg.py").write_text("def nope(): pass\n", encoding="utf-8")

    found = discover_python_files(tmp_path)
    assert [p.name for p in found] == ["app.py"]


def test_cli_single_file_verify_and_output_dir(tmp_path: Path, monkeypatch):
    src = tmp_path / "math_ops.py"
    src.write_text(
        "def is_even(n: int) -> bool:\n"
        "    if n % 2 == 0:\n"
        "        return True\n"
        "    return False\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "tests_out"

    stub = StubProvider(
        "def test_is_even_true():\n"
        "    assert is_even(4) is True\n\n"
        "def test_is_even_false():\n"
        "    assert is_even(3) is False\n"
    )
    monkeypatch.setattr(cli_module, "create_provider", lambda **kwargs: stub)

    result = runner.invoke(cli_app, [str(src), "--output", str(out_dir)])
    assert result.exit_code == 0, result.output
    assert "2 passed, 0 failed" in result.output
    assert "100.0% branch" in result.output
    assert (out_dir / "test_math_ops.py").exists()


def test_api_client_saves_generated_tests(tmp_path: Path, respx_mock):
    import httpx

    from pytestgen_ai.api_client import generate_tests_via_api

    src = tmp_path / "sample_mod.py"
    src.write_text("def hi(): return 'hi'\n", encoding="utf-8")

    respx_mock.post("http://127.0.0.1:8000/generate").mock(
        return_value=httpx.Response(
            200,
            json={
                "filename": "test_sample_mod.py",
                "test_content": "from sample_mod import hi\n\ndef test_hi():\n    assert hi() == 'hi'\n",
                "file_type": "pure",
                "function_count": 1,
                "passed": 1,
                "line_coverage": 100.0,
                "branch_coverage": 100.0,
            },
        )
    )

    generate_tests_via_api(str(src), verify=True)
    out = tmp_path / "test_sample_mod.py"
    assert out.exists()
    assert "def test_hi():" in out.read_text(encoding="utf-8")


def test_cli_folder_and_no_verify_and_missing_args(tmp_path: Path, monkeypatch):
    # Missing args exits with 1
    bad = runner.invoke(cli_app, [])
    assert bad.exit_code == 1

    # Folder mode skips test_*.py and runs with --no-verify
    (tmp_path / "calc.py").write_text("def inc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (tmp_path / "test_existing.py").write_text("def test_noop():\n    assert True\n", encoding="utf-8")
    out_dir = tmp_path / "out"

    stub = StubProvider("def test_inc():\n    assert inc(1) == 2\n")
    monkeypatch.setattr(cli_module, "create_provider", lambda **kwargs: stub)

    res = runner.invoke(cli_app, ["--folder", str(tmp_path), "--output", str(out_dir), "--no-verify"])
    assert res.exit_code == 0, res.output
    assert (out_dir / "test_calc.py").exists()
    assert not (out_dir / "test_test_existing.py").exists()


def test_safe_error_message_sanitizes_internal_and_provider_errors(monkeypatch):
    import httpx

    from pytestgen_ai.ratelimit import SlidingWindowQuota
    from pytestgen_ai.sandbox_client import SandboxRunnerError

    def _http_err(status: int, url: str = "https://api.example.com?key=SECRET_KEY_123") -> httpx.HTTPStatusError:
        req = httpx.Request("POST", url)
        resp = httpx.Response(status, request=req)
        return httpx.HTTPStatusError(f"Error {status} for {url}", request=req, response=resp)

    assert "Authentication failed" in api_module._safe_error_message(_http_err(401))
    assert "SECRET_KEY_123" not in api_module._safe_error_message(_http_err(403))
    assert "rate limit" in api_module._safe_error_message(_http_err(429)).lower()
    assert "rejected the request" in api_module._safe_error_message(_http_err(400)).lower()
    assert "temporarily unavailable" in api_module._safe_error_message(_http_err(503)).lower()
    assert "timed out" in api_module._safe_error_message(httpx.ReadTimeout("timeout")).lower()
    assert "Could not reach" in api_module._safe_error_message(httpx.ConnectError("dns fail"))
    assert "BYOK" in api_module._safe_error_message(RuntimeError("GROQ_API_KEY is not set"))
    assert "sandbox" in api_module._safe_error_message(SandboxRunnerError("internal url")).lower()
    assert "SECRET" not in api_module._safe_error_message(ValueError("SECRET internal dump"))

    # End-to-end SSE stream test: provider 401 never leaks raw URL/key to the browser
    class FailingProvider:
        async def complete(self, prompt: str, system: str = "") -> str:
            raise _http_err(401, "https://generativelanguage.googleapis.com?key=LEAK_ME")

    monkeypatch.setattr(api_module, "get_llm_provider", lambda **kwargs: FailingProvider())
    monkeypatch.setattr(
        api_module,
        "playground_quota",
        SlidingWindowQuota(max_requests=5, window_seconds=3600.0),
    )
    client = TestClient(api_module.app)
    resp = client.post(
        "/api/playground/stream",
        json={"filename": "ok.py", "code": "def ok() -> int:\n    return 1\n", "verify": False},
    )
    assert resp.status_code == 200
    events = _parse_sse_events(resp.text)
    error_events = [data for name, data in events if name == "error"]
    assert len(error_events) == 1
    assert error_events[0]["message"] == "Authentication failed — please check your API key."
    assert "LEAK_ME" not in resp.text
