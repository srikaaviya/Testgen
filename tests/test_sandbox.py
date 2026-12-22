"""Security tests for the hardened execution sandbox (AST policy, env scrub, rlimit)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pytestgen_ai import api as api_module
from pytestgen_ai.coverage_run import run_pytest_with_coverage
from pytestgen_ai.sandbox import (
    SandboxViolationError,
    assert_code_safe,
    build_sandbox_env,
    check_code_safety,
)
from pytestgen_ai.verifier import verify_and_heal

SAMPLES_PROD_DIR = Path(__file__).resolve().parent.parent / "samples" / "prod"


class StubProvider:
    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls = 0

    async def complete(self, prompt: str, system: str = "") -> str:
        self.calls += 1
        return self.reply


@pytest.mark.parametrize(
    "snippet, expected_hint",
    [
        ("import subprocess\ndef run(): return subprocess.run(['ls'])\n", "subprocess"),
        ("from socket import socket\ndef connect(): return socket()\n", "socket"),
        ("import ctypes\ndef poke(): return ctypes.CDLL(None)\n", "ctypes"),
        ("import os\ndef boom(): os.system('whoami')\n", "os.system"),
        ("import os as operating_sys\ndef boom(): fn = operating_sys.popen\n", "os.popen"),
        ("from os import system\ndef boom(): system('id')\n", "from os import system"),
        ("def sneaky(x): return eval(x)\n", "eval()"),
        ("def sneaky(x): exec(x)\n", "exec()"),
        ("def sneaky(): return __import__('subprocess')\n", "__import__()"),
        (
            "import asyncio\nasync def run(): return await asyncio.create_subprocess_shell('ls')\n",
            "asyncio.create_subprocess_shell",
        ),
    ],
)
def test_ast_sandbox_blocks_dangerous_code(snippet: str, expected_hint: str):
    report = check_code_safety(snippet)
    assert not report.is_safe
    assert any(expected_hint in v for v in report.violations)

    with pytest.raises(SandboxViolationError):
        assert_code_safe(snippet)


def test_ast_sandbox_allows_safe_libraries_and_all_prod_samples():
    safe_code = (
        "import os\n"
        "import sqlite3\n"
        "from datetime import UTC, datetime\n"
        "from pathlib import Path\n"
        "import httpx\n"
        "from fastapi import FastAPI\n"
        "from pydantic import BaseModel\n\n"
        "def read_setting():\n"
        "    return os.getenv('APP_MODE', 'dev')\n"
    )
    report = check_code_safety(safe_code)
    assert report.is_safe, report.violations

    prod_files = sorted(SAMPLES_PROD_DIR.glob("*.py"))
    assert len(prod_files) >= 5
    for sample_file in prod_files:
        sample_report = check_code_safety(sample_file.read_text(encoding="utf-8"))
        assert sample_report.is_safe, f"{sample_file.name} failed safety: {sample_report.violations}"


def test_build_sandbox_env_strips_host_secrets(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_super_secret_value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-secret")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-secret")

    env = build_sandbox_env(
        py_paths=[str(tmp_path)],
        coverage_file=tmp_path / ".coverage",
        temp_home=tmp_path,
    )
    assert "GROQ_API_KEY" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "OPENAI_API_KEY" not in env
    assert "GEMINI_API_KEY" not in env
    assert env["HOME"] == str(tmp_path)
    assert env["PYTHONPATH"] == str(tmp_path)


def test_sandboxed_pytest_cannot_read_host_api_keys(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_must_never_leak_999")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk_ant_must_never_leak_999")

    src = tmp_path / "env_reader.py"
    src.write_text(
        "import os\n\n"
        "def get_secret():\n"
        "    return os.getenv('GROQ_API_KEY')\n",
        encoding="utf-8",
    )
    test_file = tmp_path / "test_env_reader.py"
    test_file.write_text(
        "import os\n"
        "from env_reader import get_secret\n\n"
        "def test_secrets_are_invisible():\n"
        "    assert get_secret() is None\n"
        "    assert 'GROQ_API_KEY' not in os.environ\n"
        "    assert 'ANTHROPIC_API_KEY' not in os.environ\n",
        encoding="utf-8",
    )

    result = run_pytest_with_coverage(
        test_filepath=str(test_file),
        source_filepath=str(src),
        branch=True,
        sandboxed=True,
    )
    assert result.all_passed, result.raw_output
    assert "gsk_must_never_leak_999" not in result.raw_output


def test_sandboxed_pytest_stops_infinite_loop_timeout(tmp_path: Path):
    src = tmp_path / "looper.py"
    src.write_text(
        "def hang():\n"
        "    while True:\n"
        "        pass\n",
        encoding="utf-8",
    )
    test_file = tmp_path / "test_looper.py"
    test_file.write_text(
        "from looper import hang\n\n"
        "def test_hang():\n"
        "    hang()\n",
        encoding="utf-8",
    )

    result = run_pytest_with_coverage(
        test_filepath=str(test_file),
        source_filepath=str(src),
        branch=False,
        timeout=2,
        sandboxed=True,
    )
    assert not result.all_passed
    assert result.returncode != 0


async def test_verifier_blocks_unsafe_generated_tests_in_sandbox(tmp_path: Path):
    src = tmp_path / "calc.py"
    src.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    test_path = tmp_path / "test_calc.py"

    malicious_test = (
        "import subprocess\n"
        "from calc import add\n\n"
        "def test_evil():\n"
        "    subprocess.run(['echo', 'pwned'])\n"
        "    assert add(1, 2) == 3\n"
    )
    stub = StubProvider("")
    suite = await verify_and_heal(
        test_content=malicious_test,
        source_filepath=str(src),
        output_test_path=str(test_path),
        provider=stub,
        sandboxed=True,
    )
    assert not suite.result.all_passed
    assert suite.result.failures[0].error_type == "SandboxViolationError"
    assert not test_path.exists()


def test_api_endpoints_reject_unsafe_code_before_calling_llm(monkeypatch):
    stub = StubProvider("def test_noop():\n    assert True\n")
    monkeypatch.setattr(api_module, "get_llm_provider", lambda **kwargs: stub)
    client = TestClient(api_module.app)

    evil_code = "import subprocess\ndef run():\n    return subprocess.run(['ls'])\n"

    resp_generate = client.post(
        "/generate",
        files={"file": ("evil.py", evil_code.encode("utf-8"), "text/x-python")},
    )
    assert resp_generate.status_code == 400
    assert "sandbox security policy" in resp_generate.json()["detail"].lower()

    resp_stream = client.post(
        "/api/playground/stream",
        json={"code": evil_code, "filename": "evil.py", "provider": "groq", "verify": True},
    )
    assert resp_stream.status_code == 400
    assert "sandbox security policy" in resp_stream.json()["detail"].lower()

    # LLM must never even be called when code fails the AST sandbox check
    assert stub.calls == 0
