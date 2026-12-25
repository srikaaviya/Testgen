"""Isolated Sandbox Runner service (Service B) for executing untrusted pytest suites.

Designed to run in its own Google Cloud Run container (gVisor) with **zero** LLM API
keys or Secret Manager permissions. Service A generates/heals tests and calls this
service over a private authenticated HTTP endpoint (`POST /run`) to execute pytest
and collect line + branch coverage safely.
"""

from __future__ import annotations

import asyncio
import hmac
import os
import re
import tempfile
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from pytestgen_ai.coverage_run import VerificationResult, run_pytest_with_coverage
from pytestgen_ai.sandbox import SANDBOX_MAX_TIMEOUT, SandboxViolationError, assert_code_safe

_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9_]")
MAX_SOURCE_BYTES = 100_000
MAX_TEST_BYTES = 200_000
MAX_RAW_OUTPUT_CHARS = 16_000

app = FastAPI(
    title="pytestgen-ai Sandbox Runner",
    description="Zero-secret isolated pytest + branch coverage execution service (Service B)",
    version="0.2.0",
    docs_url=None,
    redoc_url=None,
)


class SandboxRunRequest(BaseModel):
    source_code: str
    test_code: str
    source_filename: str = "module.py"
    test_filename: str = "test_module.py"
    branch: bool = True
    timeout: int = Field(default=SANDBOX_MAX_TIMEOUT, ge=1, le=SANDBOX_MAX_TIMEOUT)


class FailureItem(BaseModel):
    test_name: str
    error_type: str
    message: str
    traceback: str
    classification: str


class CoverageItem(BaseModel):
    line_percent: float
    branch_percent: float
    missing_lines: list[int] = Field(default_factory=list)
    missing_branches: list[list[int]] = Field(default_factory=list)
    covered_lines: int = 0
    total_lines: int = 0
    covered_branches: int = 0
    total_branches: int = 0


class SandboxRunResponse(BaseModel):
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    failures: list[FailureItem] = Field(default_factory=list)
    coverage: CoverageItem | None = None
    returncode: int = 0
    raw_output: str = ""


def _sanitize_stem(raw_filename: str, fallback: str) -> str:
    base = Path(raw_filename).name
    stem = _SAFE_STEM_RE.sub("_", Path(base).stem).strip("_")
    if not stem or stem[0].isdigit():
        stem = f"{fallback}_{stem}" if stem else fallback
    return stem


def _sanitize_filenames(source_filename: str, test_filename: str) -> tuple[str, str]:
    src_stem = _sanitize_stem(source_filename, "module")
    test_stem = _sanitize_stem(test_filename, f"test_{src_stem}")
    if not test_stem.startswith("test_"):
        test_stem = f"test_{test_stem}"
    if test_stem == src_stem:
        test_stem = f"test_{src_stem}"
    return f"{src_stem}.py", f"{test_stem}.py"


def _verify_shared_token(x_sandbox_token: str | None) -> None:
    """Enforce optional shared-secret header when SANDBOX_RUNNER_TOKEN is configured."""
    expected = os.getenv("SANDBOX_RUNNER_TOKEN", "").strip()
    if not expected:
        return
    provided = (x_sandbox_token or "").strip()
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Unauthorized sandbox runner request")


def _serialize_result(result: VerificationResult) -> SandboxRunResponse:
    cov_item: CoverageItem | None = None
    if result.coverage is not None:
        cov_item = CoverageItem(
            line_percent=result.coverage.line_percent,
            branch_percent=result.coverage.branch_percent,
            missing_lines=list(result.coverage.missing_lines),
            missing_branches=[[a, b] for a, b in result.coverage.missing_branches],
            covered_lines=result.coverage.covered_lines,
            total_lines=result.coverage.total_lines,
            covered_branches=result.coverage.covered_branches,
            total_branches=result.coverage.total_branches,
        )

    failures = [
        FailureItem(
            test_name=f.test_name,
            error_type=f.error_type,
            message=f.message,
            traceback=f.traceback,
            classification=f.classification,
        )
        for f in result.failures
    ]

    return SandboxRunResponse(
        passed=result.passed,
        failed=result.failed,
        errors=result.errors,
        skipped=result.skipped,
        failures=failures,
        coverage=cov_item,
        returncode=result.returncode,
        raw_output=(result.raw_output or "")[-MAX_RAW_OUTPUT_CHARS:],
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "sandbox-runner", "version": "0.2.0"}


@app.post("/run", response_model=SandboxRunResponse)
async def run_sandbox(
    payload: SandboxRunRequest,
    x_sandbox_token: Annotated[str | None, Header(alias="X-Sandbox-Token")] = None,
) -> SandboxRunResponse:
    """Execute pytest + branch coverage on submitted source and test code in isolation."""
    _verify_shared_token(x_sandbox_token)

    if len(payload.source_code.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise HTTPException(status_code=413, detail="Source code exceeds sandbox size limit")
    if len(payload.test_code.encode("utf-8")) > MAX_TEST_BYTES:
        raise HTTPException(status_code=413, detail="Test code exceeds sandbox size limit")

    # Defense-in-depth AST validation inside Service B before anything touches pytest
    try:
        assert_code_safe(payload.source_code)
    except SyntaxError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid source syntax: {exc.msg}")
    except SandboxViolationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        assert_code_safe(payload.test_code)
    except SyntaxError as exc:
        return SandboxRunResponse(
            errors=1,
            returncode=1,
            failures=[
                FailureItem(
                    test_name="sandbox_policy",
                    error_type="SyntaxError",
                    message=f"Syntax error in generated tests: {exc.msg}",
                    traceback="",
                    classification="test_bug",
                )
            ],
        )
    except SandboxViolationError as exc:
        return SandboxRunResponse(
            errors=1,
            returncode=1,
            failures=[
                FailureItem(
                    test_name="sandbox_policy",
                    error_type="SandboxViolationError",
                    message=str(exc),
                    traceback="",
                    classification="test_bug",
                )
            ],
        )

    safe_source, safe_test = _sanitize_filenames(payload.source_filename, payload.test_filename)
    effective_timeout = max(1, min(payload.timeout, SANDBOX_MAX_TIMEOUT))

    with tempfile.TemporaryDirectory(prefix="pytestgen_runner_") as tmpdir:
        tmp = Path(tmpdir)
        src_path = tmp / safe_source
        test_path = tmp / safe_test
        src_path.write_text(payload.source_code, encoding="utf-8")
        test_path.write_text(payload.test_code, encoding="utf-8")

        result = await asyncio.to_thread(
            run_pytest_with_coverage,
            test_filepath=str(test_path),
            source_filepath=str(src_path),
            branch=payload.branch,
            timeout=effective_timeout,
            sandboxed=True,
        )

    return _serialize_result(result)
