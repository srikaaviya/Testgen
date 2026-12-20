from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, File, Header, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field

from pytestgen_ai.detector import analyze_file
from pytestgen_ai.extractor import extract_module_context
from pytestgen_ai.generator import generate_all_tests
from pytestgen_ai.providers import LLMProvider, create_provider
from pytestgen_ai.verifier import verify_and_heal

SKIP_TYPES = {"selenium"}
_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9_]")

app = FastAPI(
    title="pytestgen-ai API",
    description="Auto-generate, verify, and self-heal pytest suites with branch coverage",
    version="0.2.0",
)

# TODO(load-testing): Add a locustfile.py suite to load-test /generate and the upcoming
# Web Playground SSE streaming endpoint (50-100 concurrent users, p50/p95 latency & RPS).


class CaughtBugItem(BaseModel):
    test_name: str
    error_type: str
    message: str


class GenerateResponse(BaseModel):
    filename: str
    test_content: str
    file_type: str
    function_count: int
    passed: int | None = None
    failed: int | None = None
    line_coverage: float | None = None
    branch_coverage: float | None = None
    retries_used: int = 0
    caught_bugs: list[CaughtBugItem] = Field(default_factory=list)


def _sanitize_python_filename(raw_filename: str) -> str:
    """Return a safe Python module filename preserving the uploaded module name."""
    base = Path(raw_filename).name
    stem = _SAFE_STEM_RE.sub("_", Path(base).stem).strip("_")
    if not stem or stem[0].isdigit():
        stem = f"module_{stem}" if stem else "uploaded_module"
    return f"{stem}.py"


def get_llm_provider(
    provider_name: str,
    model: str | None,
    api_key: str | None,
) -> LLMProvider:
    return create_provider(provider_name=provider_name, model=model, api_key=api_key)


@app.post("/generate", response_model=GenerateResponse)
async def generate(
    file: Annotated[UploadFile, File(...)],
    verify: Annotated[bool, Query(description="Run pytest + branch coverage + self-healing")] = False,
    branch_cov: Annotated[bool, Query(description="Enable branch coverage during verification")] = True,
    provider: Annotated[str, Query(description="LLM provider: groq, claude, gemini, openai, ollama")] = "groq",
    model: Annotated[str | None, Query(description="Optional model override")] = None,
    x_llm_api_key: Annotated[str | None, Header(alias="X-LLM-API-Key")] = None,
) -> GenerateResponse:
    if not file.filename or not file.filename.endswith(".py"):
        raise HTTPException(status_code=400, detail="Only .py files are supported")

    safe_filename = _sanitize_python_filename(file.filename)
    content_bytes = await file.read()
    try:
        source_text = content_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="Uploaded file must be UTF-8 encoded Python")

    try:
        llm = get_llm_provider(provider_name=provider, model=model, api_key=x_llm_api_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    with tempfile.TemporaryDirectory(prefix="pytestgen_api_") as tmpdir:
        src_path = Path(tmpdir) / safe_filename
        src_path.write_text(source_text, encoding="utf-8")

        try:
            profile = analyze_file(str(src_path))
        except SyntaxError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid Python syntax: {exc.msg}")

        if profile.primary_type in SKIP_TYPES:
            raise HTTPException(
                status_code=400,
                detail=f"{profile.primary_type} files are not supported",
            )

        context = extract_module_context(str(src_path))
        if not context.functions:
            raise HTTPException(
                status_code=400,
                detail="No public functions found in the file",
            )

        test_content = await generate_all_tests(
            functions=context.functions,
            filepath=str(src_path),
            file_type=profile.primary_type,
            provider=llm,
            profile=profile,
            context=context,
        )

        passed = failed = None
        line_cov = branch_pct = None
        retries_used = 0
        caught_bugs: list[CaughtBugItem] = []

        if verify:
            test_path = Path(tmpdir) / f"test_{safe_filename}"
            suite = await verify_and_heal(
                test_content=test_content,
                source_filepath=str(src_path),
                output_test_path=str(test_path),
                provider=llm,
                context=context,
                profile=profile,
                enable_branch_pass=branch_cov,
            )
            test_content = suite.test_content
            passed = suite.result.passed
            failed = suite.result.failed
            retries_used = suite.retries_used
            if suite.result.coverage:
                line_cov = suite.result.coverage.line_percent
                branch_pct = suite.result.coverage.branch_percent
            caught_bugs = [
                CaughtBugItem(
                    test_name=b.test_name,
                    error_type=b.error_type,
                    message=b.message,
                )
                for b in suite.caught_bugs
            ]

    return GenerateResponse(
        filename=f"test_{safe_filename}",
        test_content=test_content,
        file_type=profile.primary_type,
        function_count=len(context.functions),
        passed=passed,
        failed=failed,
        line_coverage=line_cov,
        branch_coverage=branch_pct,
        retries_used=retries_used,
        caught_bugs=caught_bugs,
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": "0.2.0"}
