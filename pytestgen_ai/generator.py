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

SYSTEM_PROMPT = (
    "You are a senior Python QA and backend engineer writing clean, idiomatic, "
    "deterministic pytest suites for production codebases. "
    "Return ONLY raw valid Python code — no markdown fences, no commentary."
)


def _format_class_hints(classes: dict[str, ClassContext]) -> str:
    if not classes:
        return ""

    parts = ["\nClasses defined in this module and their exact structure:"]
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
            parts.append("  __init__:\n" + "\n".join(f"    {ln}" for ln in cls.init_source.splitlines()))
    parts.append("\nUse ONLY these exact attribute and field names — never guess.")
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
                f"required arguments/dependencies shown in the class structure below (use MagicMock for injected dependencies)."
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


def build_prompt(
    fn: FunctionInfo,
    module_name: str,
    file_type: str = "pure",
    class_inits: dict[str, str] | None = None,
    profile: FileProfile | None = None,
    module_context: ModuleContext | None = None,
) -> str:
    """Build a structured, production-grade pytest generation prompt for one function."""
    base_rules = [
        "Use pytest only (no unittest.TestCase).",
        "Use Python 3.12+ syntax only.",
        "Cover: happy path, boundary/edge cases, both True and False branches of conditionals, and explicitly raised exceptions.",
        f"Name tests `test_<scenario>_{fn.name}`.",
        "Return ONLY raw Python code — no markdown fences, no explanations.",
        "Do NOT add module-under-test imports (they are already provided in the header).",
        "Use `@pytest.mark.parametrize` when testing 3+ similar input variations instead of copy-pasting identical tests.",
        "Always use `with pytest.raises(SpecificException, match=...):` for exception tests — NEVER use `try: ... assert False except:`.",
        "Only assert exceptions that the function (or a called validator like Pydantic) genuinely raises.",
        "Never use `repr()` to compare objects — assert concrete attributes or values.",
        "Keep tests 100% deterministic — never hit real networks, real databases, or real files outside `tmp_path`.",
        "Do NOT redefine classes from the source module inside tests.",
    ]

    if fn.is_async:
        base_rules.append(
            "This function is `async def` — write `@pytest.mark.asyncio` and `async def test_...` using `await` "
            "(unless testing a FastAPI route via synchronous `TestClient`)."
        )

    if profile:
        if profile.primary_type == "fastapi":
            app_var = (module_context.app_variable if module_context else None) or "app"
            base_rules.append(
                f"FastAPI detected: use `TestClient({app_var})` from `fastapi.testclient` and "
                f"`{app_var}.dependency_overrides` for injected dependencies (remember to clear overrides after test)."
            )
        elif profile.primary_type == "flask":
            app_var = (module_context.app_variable if module_context else None) or "app"
            base_rules.append(f"Flask detected: use `{app_var}.test_client()` to test routes.")
        if "httpx" in profile.frameworks:
            base_rules.append(
                "HTTP client (`httpx`) detected: mock HTTP calls cleanly with `respx` (if available) or `monkeypatch`, "
                "covering 200 OK, 4xx/5xx errors, and timeouts without making real network calls."
            )
        elif "requests" in profile.frameworks:
            base_rules.append(
                "HTTP client (`requests`) detected: mock `requests.*` with `monkeypatch` covering 200 OK, HTTP errors, and timeouts."
            )
        if profile.uses_time:
            base_rules.append(
                "Time/date usage detected: make assertions deterministic using `monkeypatch` or `freezegun.freeze_time`."
            )
        if profile.uses_env:
            base_rules.append(
                "Environment variables detected: use `monkeypatch.setenv` / `monkeypatch.delenv` instead of patching `os.getenv`."
            )
        if profile.uses_filesystem:
            base_rules.append("Filesystem access detected: use pytest's built-in `tmp_path` fixture.")

    if fn.external_calls or fn.internal_calls:
        base_rules.extend(
            [
                f"For mocking attributes defined in the source module, use `monkeypatch.setattr('{module_name}.<name>', ...)` (2-arg form).",
                "For mocking builtins (`open`, `print`), use `'builtins.open'` — never patch `range`, `len`, or `isinstance`.",
                "Never chain `.return_value` onto `monkeypatch.setattr(...)` (it returns None).",
                "When raising an exception from a mock, use `MagicMock(side_effect=SomeError('msg'))` or a helper `def _raise(*a, **kw): raise SomeError('msg')` — NEVER return an Exception instance from a lambda.",
            ]
        )

    class_context = _format_function_context(fn, module_context)

    call_hints = []
    if fn.external_calls:
        call_hints.append(f"External/dependency calls: {', '.join(fn.external_calls)}")
    if fn.internal_calls:
        call_hints.append(f"Same-module helper calls: {', '.join(fn.internal_calls)}")
    mock_context = "; ".join(call_hints) if call_hints else "No external calls — no mocking needed."

    if module_context and module_context.classes:
        shape_hint = _format_class_hints(module_context.classes)
    elif class_inits:
        shape_hint = "\nClasses available in this file and their `__init__`:\n" + "\n".join(
            f"\nClass `{name}`:\n{src}" for name, src in class_inits.items()
        )
    else:
        shape_hint = ""

    extra_context = ""
    if module_context:
        if module_context.constants:
            extra_context += "\nModule constants:\n" + "\n".join(
                f"  {c}" for c in module_context.constants
            )
        if module_context.exceptions:
            extra_context += f"\nCustom exceptions defined in module: {', '.join(module_context.exceptions)}"

    rules_block = "\n".join(f"- {r}" for r in base_rules)

    return f"""Generate pytest unit tests for the following Python function from module `{module_name}`.

Context: {class_context}
Dependencies: {mock_context}{shape_hint}{extra_context}

Rules:
{rules_block}

Function to test:
{fn.source}
"""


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
        ", ".join(f"line {src} -> {'exit' if dst < 0 else f'line {dst}'}" for src, dst in missing_branches)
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

    # Include safe top-level imports from source file
    imports.extend(context.source_imports)

    # Import standalone functions, non-private classes, exceptions, and app variable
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
    prompt = build_prompt(
        fn=fn,
        module_name=module_name,
        file_type=file_type,
        class_inits=class_inits,
        profile=profile,
        module_context=module_context,
    )
    raw = await llm.complete(prompt, system=SYSTEM_PROMPT)
    return strip_code_fences(raw)


async def generate_all_tests(
    functions: list[FunctionInfo],
    filepath: str,
    file_type: str = "pure",
    provider: LLMProvider | None = None,
    module_name_override: str | None = None,
    profile: FileProfile | None = None,
    context: ModuleContext | None = None,
) -> str:
    """Generate and sanitize a complete pytest test file for ``functions``."""
    llm = provider or create_provider("groq")
    resolved_profile = profile or analyze_file(filepath)
    resolved_context = context or extract_module_context(
        filepath, module_name_override=module_name_override
    )

    # Override functions list if caller filtered them (e.g. --diff mode)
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

    test_blocks = await asyncio.gather(
        *[
            generate_test(
                fn=fn,
                module_name=target_context.module_name,
                file_type=resolved_profile.primary_type,
                provider=llm,
                profile=resolved_profile,
                module_context=target_context,
            )
            for fn in functions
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
