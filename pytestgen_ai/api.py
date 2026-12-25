from __future__ import annotations

import asyncio
import json
import logging
import re
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from pytestgen_ai.detector import analyze_file
from pytestgen_ai.extractor import extract_module_context
from pytestgen_ai.generator import generate_all_tests
from pytestgen_ai.providers import LLMProvider, create_provider
from pytestgen_ai.ratelimit import RateLimitStatus, build_default_quota, get_client_ip
from pytestgen_ai.samples_registry import list_samples
from pytestgen_ai.sandbox import SandboxViolationError, assert_code_safe
from pytestgen_ai.sandbox_client import SandboxRunnerError
from pytestgen_ai.verifier import verify_and_heal

logger = logging.getLogger(__name__)

SKIP_TYPES = {"selenium"}
_SAFE_STEM_RE = re.compile(r"[^A-Za-z0-9_]")
WEB_DIR = Path(__file__).resolve().parent / "web"
MAX_PLAYGROUND_CODE_BYTES = 50_000
playground_quota = build_default_quota()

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


class PlaygroundRequest(BaseModel):
    code: str
    filename: str = "module.py"
    provider: str = "groq"
    model: str | None = None
    verify: bool = True
    branch_cov: bool = True


def _sse_frame(event: str, payload: dict[str, Any]) -> str:
    """Format one Server-Sent Events (SSE) message frame."""
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"


def _sanitize_python_filename(raw_filename: str) -> str:
    """Return a safe Python module filename preserving the uploaded module name."""
    base = Path(raw_filename).name
    stem = _SAFE_STEM_RE.sub("_", Path(base).stem).strip("_")
    if not stem or stem[0].isdigit():
        stem = f"module_{stem}" if stem else "uploaded_module"
    return f"{stem}.py"


def _safe_error_message(exc: Exception) -> str:
    """Convert internal/provider exceptions into safe, user-facing messages."""
    if isinstance(exc, SandboxRunnerError):
        return "Test verification sandbox is temporarily unavailable. Please try again shortly."

    status = getattr(exc, "status_code", None)
    if status is None and isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code

    if status in (401, 403):
        return "Authentication failed — please check your API key."
    if status == 429:
        return "LLM provider rate limit reached. Please wait a moment or try another provider."
    if status == 400:
        return "LLM provider rejected the request (check provider/model settings)."
    if status is not None and status >= 500:
        return "LLM provider is temporarily unavailable. Please try again shortly."

    if isinstance(exc, (httpx.TimeoutException, asyncio.TimeoutError)):
        return "Request to the LLM provider timed out. Please try again."
    if isinstance(exc, httpx.RequestError):
        return "Could not reach the LLM provider. Please try again."
    if isinstance(exc, RuntimeError) and "API_KEY is not set" in str(exc):
        return "No server API key is configured for this provider. Paste your own API key (BYOK) above."

    return "An unexpected error occurred during generation. Please try again."


def get_llm_provider(
    provider_name: str,
    model: str | None,
    api_key: str | None,
) -> LLMProvider:
    return create_provider(provider_name=provider_name, model=model, api_key=api_key)


def _enforce_quota(request: Request, x_llm_api_key: str | None) -> RateLimitStatus:
    """Check and consume per-IP free quota (bypassed when visitor provides BYOK key)."""
    has_byok = bool(x_llm_api_key and x_llm_api_key.strip())
    client_ip = get_client_ip(request)
    status = playground_quota.check_and_consume(client_ip=client_ip, has_byok=has_byok)
    if not status.allowed:
        raise HTTPException(
            status_code=429,
            detail=(
                "You have reached the free rate limit. Need further testing? "
                "Install locally with 'pip install pytestgen-ai' "
                "(https://pypi.org/project/pytestgen-ai/) or paste your own API key "
                "(BYOK) for unlimited runs."
            ),
            headers={"Retry-After": str(status.retry_after_seconds)},
        )
    return status


@app.post("/generate", response_model=GenerateResponse)
async def generate(
    request: Request,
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
        assert_code_safe(source_text)
    except SyntaxError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid Python syntax: {exc.msg}")
    except SandboxViolationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        llm = get_llm_provider(provider_name=provider, model=model, api_key=x_llm_api_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    _enforce_quota(request, x_llm_api_key)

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

        try:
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
                    sandboxed=True,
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
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 — never expose raw provider/internal errors
            logger.warning("Generate endpoint error (%s)", type(exc).__name__)
            status = getattr(exc, "status_code", None)
            if status is None and isinstance(exc, httpx.HTTPStatusError):
                status = exc.response.status_code
            http_status = status if status in {400, 401, 403, 429} else 502
            raise HTTPException(status_code=http_status, detail=_safe_error_message(exc)) from None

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


@app.get("/api/samples")
def get_samples() -> dict[str, list[dict[str, str]]]:
    """Return built-in sample modules for the Web Playground."""
    return {"samples": list_samples()}


@app.get("/api/quota")
def get_quota(
    request: Request,
    x_llm_api_key: Annotated[str | None, Header(alias="X-LLM-API-Key")] = None,
) -> dict[str, int | bool | None]:
    """Return remaining free runs for the caller's IP (or unlimited if BYOK header is set)."""
    has_byok = bool(x_llm_api_key and x_llm_api_key.strip())
    status = playground_quota.peek(client_ip=get_client_ip(request), has_byok=has_byok)
    return status.to_dict()


@app.post("/api/playground/stream")
async def playground_stream(
    request: Request,
    payload: PlaygroundRequest,
    x_llm_api_key: Annotated[str | None, Header(alias="X-LLM-API-Key")] = None,
) -> StreamingResponse:
    """Run generation + verification and stream live SSE progress updates to the browser."""
    if not payload.code.strip():
        raise HTTPException(status_code=400, detail="Please provide Python source code")

    if len(payload.code.encode("utf-8")) > MAX_PLAYGROUND_CODE_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Code exceeds maximum allowed size ({MAX_PLAYGROUND_CODE_BYTES // 1000} KB)",
        )

    try:
        assert_code_safe(payload.code)
    except SyntaxError:
        # Let syntax errors flow into the SSE stream so the UI receives a structured error event.
        pass
    except SandboxViolationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        llm = get_llm_provider(
            provider_name=payload.provider,
            model=payload.model,
            api_key=x_llm_api_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    quota_status = _enforce_quota(request, x_llm_api_key)
    safe_filename = _sanitize_python_filename(payload.filename)

    async def event_stream() -> AsyncIterator[str]:
        # Queue decouples the pipeline task from the HTTP stream so each update flushes immediately
        queue: asyncio.Queue[str | None] = asyncio.Queue()

        async def push(event: str, data: dict[str, Any]) -> None:
            await queue.put(_sse_frame(event, data))

        async def on_progress(stage: str, data: dict[str, Any]) -> None:
            await push("status", {"stage": stage, **data})

        async def run_pipeline() -> None:
            try:
                with tempfile.TemporaryDirectory(prefix="pytestgen_playground_") as tmpdir:
                    src_path = Path(tmpdir) / safe_filename
                    src_path.write_text(payload.code, encoding="utf-8")

                    try:
                        profile = analyze_file(str(src_path))
                    except SyntaxError as exc:
                        await push("error", {"message": f"Invalid Python syntax: {exc.msg}"})
                        return

                    if profile.primary_type in SKIP_TYPES:
                        await push(
                            "error",
                            {"message": f"{profile.primary_type} files are not supported"},
                        )
                        return

                    context = extract_module_context(str(src_path))
                    if not context.functions:
                        await push("error", {"message": "No public functions found in the file"})
                        return

                    await push(
                        "status",
                        {
                            "stage": "ast_parsed",
                            "file_type": profile.primary_type,
                            "functions": len(context.functions),
                            "message": (
                                f"Parsed AST: {len(context.functions)} target(s) "
                                f"({profile.primary_type})"
                            ),
                        },
                    )

                    await push(
                        "status",
                        {
                            "stage": "generating",
                            "functions": len(context.functions),
                            "message": f"Generating tests with {payload.provider}...",
                        },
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
                    branch_pass_used = False
                    caught_bugs: list[CaughtBugItem] = []

                    if payload.verify:
                        test_path = Path(tmpdir) / f"test_{safe_filename}"
                        suite = await verify_and_heal(
                            test_content=test_content,
                            source_filepath=str(src_path),
                            output_test_path=str(test_path),
                            provider=llm,
                            context=context,
                            profile=profile,
                            enable_branch_pass=payload.branch_cov,
                            on_progress=on_progress,
                            sandboxed=True,
                        )
                        test_content = suite.test_content
                        passed = suite.result.passed
                        failed = suite.result.failed
                        retries_used = suite.retries_used
                        branch_pass_used = suite.branch_pass_used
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

                    result_payload = GenerateResponse(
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
                    ).model_dump()
                    result_payload["branch_pass_used"] = branch_pass_used
                    result_payload["quota"] = quota_status.to_dict()
                    await push("complete", result_payload)
            except Exception as exc:  # noqa: BLE001 — surface sanitized stream errors cleanly over SSE
                logger.warning("Playground stream error (%s)", type(exc).__name__)
                await push("error", {"message": _safe_error_message(exc)})
            finally:
                # Sentinel value signals the reader loop that the stream is finished
                await queue.put(None)

        task = asyncio.create_task(run_pipeline())
        try:
            while True:
                frame = await queue.get()
                if frame is None:
                    break
                yield frame
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.get("/", include_in_schema=False)
def playground_index() -> FileResponse:
    """Serve the Web Playground HTML page."""
    index_path = WEB_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Web UI assets not found")
    return FileResponse(index_path)
