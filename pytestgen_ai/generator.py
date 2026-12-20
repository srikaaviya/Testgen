from __future__ import annotations

import asyncio
from pathlib import Path

from pytestgen_ai.detector import FileProfile, analyze_file
from pytestgen_ai.extractor import (
    ClassContext,
    FunctionInfo,
    ModuleContext,
    extract_module_context,
)
from pytestgen_ai.providers import LLMProvider, create_provider
from pytestgen_ai.sanitizer import assemble_test_file, strip_code_fences

DEFAULT_BATCH_TOKENS = 1200
DEFAULT_MAX_FUNCTIONS_PER_BATCH = 5
# TODO(max token for claude): Increase AnthropicProvider.max_tokens (currently 4096) and/or handle
# stop_reason == "max_tokens" truncation for 5-function batches during Claude usage / web deploy.

# 100% static universal rules placed at the very start of every system prompt so
# OpenAI, Groq, Gemini, and Anthropic/Claude maximize automatic & explicit prefix caching.
SYSTEM_PROMPT = """You are a senior Python QA and backend engineer writing clean, idiomatic, deterministic pytest suites for production codebases.

Universal Testing Rules (always follow):
- Return ONLY raw valid Python code — no markdown fences, no commentary or explanations.
- Use pytest only (no unittest.TestCase).
- Use Python 3.12+ syntax only.
- Cover: happy path, boundary/edge cases, both True and False branches of conditionals, and explicitly raised exceptions.
- Name tests `test_<scenario>_<function_name>`.
- Do NOT repeat imports of the module under test (they are already provided in the file header).
- Call imported functions and classes directly by name (e.g. `func(...)`, `MyClass(...)`), NOT `<module>.func(...)`, unless the module itself is imported.
- Use `@pytest.mark.parametrize` when testing 3+ similar input variations instead of copy-pasting identical tests.
- Extract shared setup into `@pytest.fixture` when reused across multiple tests.
- Always use `with pytest.raises(SpecificException, match=...):` for exception tests — NEVER use `try: ... assert False except:`.
- Only assert exceptions that the function (or a called validator like Pydantic) genuinely raises.
- Never use `repr()` to compare objects — assert concrete attributes or values.
- Keep tests 100% deterministic — never hit real networks, real databases, or real files outside `tmp_path`.
- Do NOT redefine classes from the source module inside tests.
- For `async def` functions, write `@pytest.mark.asyncio` and `async def test_...` using `await` (unless testing a FastAPI route via synchronous `TestClient`).
- For mocking builtins (`open`, `print`), use `'builtins.open'` — never patch `range`, `len`, or `isinstance`.
- Never chain `.return_value` onto `monkeypatch.setattr(...)` (it returns None).
- When raising an exception from a mock, use `MagicMock(side_effect=SomeError('msg'))` or a helper `def _raise(*a, **kw): raise SomeError('msg')` — NEVER return an Exception instance from a lambda."""


def estimate_tokens(text: str) -> int:
    """Fast deterministic token estimator (~4 chars per token, zero tokenizer dependency)."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def batch_functions(
    functions: list[FunctionInfo],
    max_batch_tokens: int = DEFAULT_BATCH_TOKENS,
    max_functions_per_batch: int = DEFAULT_MAX_FUNCTIONS_PER_BATCH,
) -> list[list[FunctionInfo]]:
    """Group functions into token-budgeted batches to cut LLM calls and repeated context tokens.

    - Small functions are packed together up to ``max_batch_tokens`` and ``max_functions_per_batch``.
    - Large functions exceeding ``max_batch_tokens`` automatically get their own dedicated batch.
    - Pass ``max_functions_per_batch=1`` or ``max_batch_tokens<=0`` to disable batching (1 per call).
    """
    if not functions:
        return []
    if max_batch_tokens <= 0 or max_functions_per_batch <= 1:
        return [[fn] for fn in functions]

    batches: list[list[FunctionInfo]] = []
    current_batch: list[FunctionInfo] = []
    current_tokens = 0

    for fn in functions:
        # Source tokens + small overhead for function metadata header
        fn_tokens = estimate_tokens(fn.source) + 40
        exceeds_budget = current_batch and (
            current_tokens + fn_tokens > max_batch_tokens
            or len(current_batch) >= max_functions_per_batch
        )
        if exceeds_budget:
            batches.append(current_batch)
            current_batch = []
            current_tokens = 0

        current_batch.append(fn)
        current_tokens += fn_tokens

    if current_batch:
        batches.append(current_batch)

    return batches


def _format_class_hints(classes: dict[str, ClassContext]) -> str:
    if not classes:
        return ""

    parts = ["Classes defined in this module and their exact structure:"]
    for cls in classes.values():
        tags = []
        if cls.is_dataclass:
            tags.append("@dataclass")
        if cls.is_pydantic:
            tags.append("Pydantic BaseModel")
        if cls.is_exception:
            tags.append("Custom Exception")
        tag_str = f" ({', '.join(tags)})" if tags else ""
        bases_str = f"({', '.join(cls.bases)})" if cls.bases else ""
        parts.append(f"\nClass `{cls.name}{bases_str}`{tag_str}:")
        if cls.fields:
            parts.append("  Fields:\n" + "\n".join(f"    {f}" for f in cls.fields))
        if cls.init_source:
            parts.append(
                "  __init__:\n" + "\n".join(f"    {ln}" for ln in cls.init_source.splitlines())
            )
    parts.append("Use ONLY these exact attribute and field names — never guess.")
    return "\n".join(parts)


def _format_function_context(fn: FunctionInfo, module_context: ModuleContext | None) -> str:
    if fn.class_name:
        cls = module_context.classes.get(fn.class_name) if module_context else None
        if any("staticmethod" in d for d in fn.decorators):
            return f"Static method on `{fn.class_name}` — call `{fn.class_name}.{fn.name}(...)` directly."
        if any("classmethod" in d for d in fn.decorators):
            return f"Class method on `{fn.class_name}` — call `{fn.class_name}.{fn.name}(...)` directly."
        if any(d == "property" for d in fn.decorators):
            return f"Property on `{fn.class_name}` — instantiate `{fn.class_name}` and access `instance.{fn.name}`."
        if cls and (cls.init_source or cls.fields):
            return (
                f"Method on `{fn.class_name}`. Instantiate `{fn.class_name}(...)` with the exact "
                f"required arguments/dependencies shown in the module context (use MagicMock for injected dependencies)."
            )
        return f"Method on `{fn.class_name}`. Instantiate `{fn.class_name}()` before calling `{fn.name}`."

    if any(
        any(tok in d for tok in (".get(", ".post(", ".put(", ".delete(", ".patch(", ".route("))
        for d in fn.decorators
    ):
        app_var = module_context.app_variable if module_context else "app"
        return (
            f"HTTP route handler decorated with {fn.decorators}. "
            f"Test it through the app client (e.g. `TestClient({app_var})` for FastAPI or `{app_var}.test_client()` for Flask) "
            f"checking status codes, JSON responses, and validation errors."
        )

    return "Standalone function — call it directly without instantiating any class."


def build_cacheable_system_prompt(
    module_name: str,
    profile: FileProfile | None = None,
    module_context: ModuleContext | None = None,
    class_inits: dict[str, str] | None = None,
) -> str:
    """Build a cache-ordered system prompt: [1. Universal Rules] -> [2. Static File Context].

    Keeping this prefix identical across every batch, self-heal retry, and branch-coverage
    pass enables 50-90% input token savings via provider prompt caching.
    """
    sections = [SYSTEM_PROMPT]

    file_rules: list[str] = [
        f"Target module under test: `{module_name}`.",
        f"For mocking attributes defined in this module, use `monkeypatch.setattr('{module_name}.<name>', ...)` (2-arg form).",
    ]

    if profile:
        if profile.primary_type == "fastapi":
            app_var = (module_context.app_variable if module_context else None) or "app"
            file_rules.append(
                f"FastAPI detected: use `TestClient({app_var})` from `fastapi.testclient` and "
                f"`{app_var}.dependency_overrides` for injected dependencies (clear overrides after each test)."
            )
        elif profile.primary_type == "flask":
            app_var = (module_context.app_variable if module_context else None) or "app"
            file_rules.append(f"Flask detected: use `{app_var}.test_client()` to test routes.")
        if "httpx" in profile.frameworks:
            file_rules.append(
                "HTTP client (`httpx`) detected: mock HTTP calls cleanly with `respx` (if available) or `monkeypatch`, "
                "covering 200 OK, 4xx/5xx errors, and timeouts without making real network calls."
            )
        elif "requests" in profile.frameworks:
            file_rules.append(
                "HTTP client (`requests`) detected: mock `requests.*` with `monkeypatch` covering 200 OK, HTTP errors, and timeouts."
            )
        if profile.uses_time:
            file_rules.append(
                "Time/date usage detected: make assertions deterministic using `monkeypatch` or `freezegun.freeze_time`."
            )
        if profile.uses_env:
            file_rules.append(
                "Environment variables detected: use `monkeypatch.setenv` / `monkeypatch.delenv` instead of patching `os.getenv`."
            )
        if profile.uses_filesystem:
            file_rules.append("Filesystem access detected: use pytest's built-in `tmp_path` fixture.")

    context_parts = [
        f"Module Context for `{module_name}`:",
        "\n".join(f"- {rule}" for rule in file_rules),
    ]

    if module_context and module_context.classes:
        context_parts.append(_format_class_hints(module_context.classes))
    elif class_inits:
        inits_text = "\n".join(f"\nClass `{name}`:\n{src}" for name, src in class_inits.items())
        context_parts.append(f"Classes available in this file and their `__init__`:{inits_text}")

    if module_context:
        if module_context.constants:
            context_parts.append(
                "Module constants:\n" + "\n".join(f"  {c}" for c in module_context.constants)
            )
        if module_context.exceptions:
            context_parts.append(
                f"Custom exceptions defined in module: {', '.join(module_context.exceptions)}"
            )

    sections.append("\n\n".join(context_parts))
    return "\n\n---\n\n".join(sections)


def _format_function_block(fn: FunctionInfo, module_context: ModuleContext | None) -> str:
    class_context = _format_function_context(fn, module_context)
    call_hints = []
    if fn.external_calls:
        call_hints.append(f"External/dependency calls: {', '.join(fn.external_calls)}")
    if fn.internal_calls:
        call_hints.append(f"Same-module helper calls: {', '.join(fn.internal_calls)}")
    mock_context = "; ".join(call_hints) if call_hints else "No external calls — no mocking needed."
    async_hint = "Yes (`async def` — use `@pytest.mark.asyncio` + `await` unless calling via synchronous `TestClient`)" if fn.is_async else "No"

    return (
        f"### Function `{fn.name}`\n"
        f"Context: {class_context}\n"
        f"Async: {async_hint}\n"
        f"Dependencies: {mock_context}\n"
        f"Source:\n{fn.source}"
    )


def build_batch_prompt(
    functions: list[FunctionInfo],
    module_name: str,
    module_context: ModuleContext | None = None,
) -> str:
    """Build the variable user-prompt suffix for a token-budgeted batch of 1+ functions."""
    fn_names = ", ".join(f"`{fn.name}`" for fn in functions)
    blocks = "\n\n".join(_format_function_block(fn, module_context) for fn in functions)

    if len(functions) == 1:
        lead = f"Generate comprehensive pytest unit tests for `{functions[0].name}` from `{module_name}`."
    else:
        lead = (
            f"Generate comprehensive pytest unit tests for ALL {len(functions)} functions below "
            f"from `{module_name}` ({fn_names}). Share fixtures where helpful and make sure every "
            f"function has thorough normal, edge-case, branch, and exception tests."
        )

    return f"{lead}\n\n{blocks}\n"


def build_prompt(
    fn: FunctionInfo,
    module_name: str,
    file_type: str = "pure",
    class_inits: dict[str, str] | None = None,
    profile: FileProfile | None = None,
    module_context: ModuleContext | None = None,
) -> str:
    """Backwards-compatible single-function prompt combining the cacheable prefix and function suffix."""
    prefix = build_cacheable_system_prompt(
        module_name=module_name,
        profile=profile,
        module_context=module_context,
        class_inits=class_inits,
    )
    suffix = build_batch_prompt([fn], module_name=module_name, module_context=module_context)
    return f"{prefix}\n\n---\n\n{suffix}"


def build_repair_prompt(
    module_name: str,
    source_code: str,
    current_tests: str,
    failure_summaries: str,
) -> str:
    """Prompt asking the LLM to repair ONLY the failing test functions."""
    return f"""Some generated pytest tests for module `{module_name}` failed due to test bugs.

Fix ONLY the failing test functions so they accurately test the source code and pass cleanly.
Rules:
- Return ONLY the repaired `def test_...` / `async def test_...` functions (plus any needed extra imports).
- Do NOT weaken assertions just to force a pass — verify the expected values by tracing the source code carefully.
- Do NOT include markdown fences or explanations.
- Keep exact test function names so they cleanly replace the broken ones.

Source module `{module_name}`:
{source_code}

Current test file:
{current_tests}

Pytest failures to repair:
{failure_summaries}
"""


def build_branch_coverage_prompt(
    module_name: str,
    source_code_numbered: str,
    current_tests: str,
    missing_lines: list[int],
    missing_branches: list[tuple[int, int]],
) -> str:
    """Prompt targeting specific uncovered lines and branches reported by pytest-cov."""
    branch_desc = (
        ", ".join(
            f"line {src} -> {'exit' if dst < 0 else f'line {dst}'}"
            for src, dst in missing_branches
        )
        if missing_branches
        else "none"
    )
    lines_desc = ", ".join(str(ln) for ln in missing_lines) if missing_lines else "none"

    return f"""The existing pytest suite for module `{module_name}` still has uncovered lines or branches.

Uncovered lines: {lines_desc}
Uncovered branches: {branch_desc}

Write ONLY NEW pytest test functions (with unique names not already in the test file) that specifically execute those uncovered lines and branches.
Rules:
- Return ONLY raw Python code for the new test functions (no markdown fences, no explanations).
- Do NOT repeat existing tests.
- Use `pytest.raises(...)` for exception branches and concrete assertions for return values.

Numbered source code of `{module_name}`:
{source_code_numbered}

Existing tests (do not duplicate):
{current_tests}
"""


def build_test_header(context: ModuleContext, profile: FileProfile) -> list[str]:
    """Construct clean, accurate imports for the generated test file."""
    imports = ["import pytest"]

    needs_mock = any(fn.external_calls or fn.internal_calls for fn in context.functions)
    if needs_mock:
        imports.append("from unittest.mock import MagicMock, call")

    if profile.primary_type == "fastapi":
        imports.append("from fastapi.testclient import TestClient")

    imports.extend(context.source_imports)

    export_names: list[str] = []
    for fn in context.functions:
        if fn.class_name is None and fn.name not in export_names:
            export_names.append(fn.name)
    for cls_name in context.classes:
        if not cls_name.startswith("_") and cls_name not in export_names:
            export_names.append(cls_name)
    if context.app_variable and context.app_variable not in export_names:
        export_names.append(context.app_variable)

    if export_names:
        if "." not in context.module_name:
            imports.append(f"import {context.module_name}")
        imports.append(f"from {context.module_name} import {', '.join(export_names)}")

    return imports


async def generate_test(
    fn: FunctionInfo,
    module_name: str,
    file_type: str = "pure",
    class_inits: dict[str, str] | None = None,
    provider: LLMProvider | None = None,
    profile: FileProfile | None = None,
    module_context: ModuleContext | None = None,
) -> str:
    llm = provider or create_provider("groq")
    system_prompt = build_cacheable_system_prompt(
        module_name=module_name,
        profile=profile,
        module_context=module_context,
        class_inits=class_inits,
    )
    user_prompt = build_batch_prompt([fn], module_name=module_name, module_context=module_context)
    raw = await llm.complete(user_prompt, system=system_prompt)
    return strip_code_fences(raw)


async def generate_batch_tests(
    batch: list[FunctionInfo],
    module_name: str,
    system_prompt: str,
    provider: LLMProvider,
    module_context: ModuleContext | None = None,
) -> str:
    user_prompt = build_batch_prompt(batch, module_name=module_name, module_context=module_context)
    raw = await provider.complete(user_prompt, system=system_prompt)
    return strip_code_fences(raw)


async def generate_all_tests(
    functions: list[FunctionInfo],
    filepath: str,
    file_type: str = "pure",
    provider: LLMProvider | None = None,
    module_name_override: str | None = None,
    profile: FileProfile | None = None,
    context: ModuleContext | None = None,
    max_batch_tokens: int = DEFAULT_BATCH_TOKENS,
    max_functions_per_batch: int = DEFAULT_MAX_FUNCTIONS_PER_BATCH,
) -> str:
    """Generate and sanitize a complete pytest test file using token-budget batching & prompt caching."""
    llm = provider or create_provider("groq")
    resolved_profile = profile or analyze_file(filepath)
    resolved_context = context or extract_module_context(
        filepath, module_name_override=module_name_override
    )

    target_context = ModuleContext(
        filepath=resolved_context.filepath,
        module_name=module_name_override or resolved_context.module_name,
        sys_path_root=resolved_context.sys_path_root,
        source_imports=resolved_context.source_imports,
        classes=resolved_context.classes,
        constants=resolved_context.constants,
        exceptions=resolved_context.exceptions,
        functions=functions,
        app_variable=resolved_context.app_variable,
    )

    header_imports = build_test_header(target_context, resolved_profile)
    # Cache-ordered system prompt shared across every batch for this file
    system_prompt = build_cacheable_system_prompt(
        module_name=target_context.module_name,
        profile=resolved_profile,
        module_context=target_context,
    )
    batches = batch_functions(
        functions,
        max_batch_tokens=max_batch_tokens,
        max_functions_per_batch=max_functions_per_batch,
    )

    # TODO(perf/cost): Consider "Warm-First" batching when len(batches) > 1:
    # await batches[0] first to populate the provider's KV prompt cache, then run
    # batches[1:] via asyncio.gather. Trades ~1-2s extra total wall-clock time for
    # guaranteed cache hits on batches 2..5 (especially valuable on Claude where
    # cache writes cost 1.25x and cache reads cost 0.10x).
    test_blocks = await asyncio.gather(
        *[
            generate_batch_tests(
                batch=batch,
                module_name=target_context.module_name,
                system_prompt=system_prompt,
                provider=llm,
                module_context=target_context,
            )
            for batch in batches
        ]
    )

    return assemble_test_file(
        header_imports=header_imports,
        blocks=list(test_blocks),
        target_module=target_context.module_name,
    )


def get_source_imports(filepath: str) -> str:
    """Backwards-compatible helper returning source import lines."""
    ctx = extract_module_context(filepath)
    return "\n".join(ctx.source_imports)


def get_class_names(filepath: str) -> list[str]:
    """Backwards-compatible helper returning class names in file."""
    ctx = extract_module_context(filepath)
    return list(ctx.classes.keys())


def get_class_inits(filepath: str) -> dict[str, str]:
    """Backwards-compatible helper returning {class_name: __init__ source}."""
    ctx = extract_module_context(filepath)
    return {
        name: cls.init_source
        for name, cls in ctx.classes.items()
        if cls.init_source is not None
    }


def number_source_lines(filepath: str) -> str:
    lines = Path(filepath).read_text(encoding="utf-8").splitlines()
    return "\n".join(f"{idx:4d} | {line}" for idx, line in enumerate(lines, start=1))
