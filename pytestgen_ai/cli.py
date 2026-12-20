from __future__ import annotations

import asyncio
from pathlib import Path

import typer

from pytestgen_ai.detector import analyze_file
from pytestgen_ai.diff_utils import filter_functions_by_changed_lines, get_git_changed_lines
from pytestgen_ai.extractor import FunctionInfo, extract_module_context
from pytestgen_ai.generator import (
    DEFAULT_BATCH_TOKENS,
    DEFAULT_MAX_FUNCTIONS_PER_BATCH,
    batch_functions,
    generate_all_tests,
)
from pytestgen_ai.providers import LLMProvider, create_provider
from pytestgen_ai.verifier import VerifiedSuite, verify_and_heal
from pytestgen_ai.writer import resolve_test_output_path, write_tests

SKIP_TYPES = {"selenium"}

EXCLUDED_DIRS = {
    ".venv",
    "venv",
    "env",
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".tox",
    "node_modules",
    "dist",
    "build",
    "migrations",
}

EXCLUDED_FILENAMES = {
    "__init__.py",
    "conftest.py",
    "setup.py",
}

app = typer.Typer(
    help="Auto-generate, verify, and self-heal pytest suites with branch coverage."
)

# TODO(locust-gen): Optional future `--mode locust` flag to auto-generate a locustfile.py
# load-test scaffold from extracted FastAPI/Flask routes and Pydantic payloads.


def is_candidate_source_file(path: Path) -> bool:
    """Return True if ``path`` is a source Python file that should receive generated tests."""
    if path.suffix != ".py":
        return False
    if path.name in EXCLUDED_FILENAMES:
        return False
    if path.name.startswith("test_") or path.name.endswith("_test.py"):
        return False
    return not any(part in EXCLUDED_DIRS or part.endswith(".egg-info") for part in path.parts)


def discover_python_files(folder_path: Path) -> list[Path]:
    """Recursively find source Python files in ``folder_path``, excluding tests and venvs."""
    return sorted(p for p in folder_path.rglob("*.py") if is_candidate_source_file(p))


@app.command()
def main(
    file: str | None = typer.Argument(None, help="Path to a single Python file"),
    folder: str | None = typer.Option(None, "--folder", "-d", help="Path to a folder of Python files"),
    output: str | None = typer.Option(None, "--output", "-o", help="Directory to save generated test files"),
    verify: bool = typer.Option(
        True,
        "--verify/--no-verify",
        help="Run pytest, measure coverage, and self-heal test bugs",
    ),
    branch_cov: bool = typer.Option(
        True,
        "--branch-cov/--no-branch-cov",
        help="Enable branch coverage and 1 targeted coverage-guided pass",
    ),
    append: bool = typer.Option(
        False,
        "--append",
        help="Append new tests to existing test file instead of overwriting",
    ),
    diff: bool = typer.Option(
        False,
        "--diff",
        help="Generate tests only for functions modified in git diff",
    ),
    staged: bool = typer.Option(
        False,
        "--staged",
        help="With --diff, inspect staged changes instead of HEAD",
    ),
    provider: str = typer.Option(
        "groq",
        "--provider",
        "-p",
        help="LLM provider: groq, claude, gemini, openai, ollama",
    ),
    model: str | None = typer.Option(
        None,
        "--model",
        "-m",
        help="Override default model for the chosen provider",
    ),
    max_retries: int = typer.Option(
        2,
        "--max-retries",
        min=0,
        max=5,
        help="Maximum self-healing retry attempts for failing tests",
    ),
    batch_tokens: int = typer.Option(
        DEFAULT_BATCH_TOKENS,
        "--batch-tokens",
        min=0,
        help="Token budget per LLM batch (0 disables batching, 1 call per function)",
    ),
    max_batch_size: int = typer.Option(
        DEFAULT_MAX_FUNCTIONS_PER_BATCH,
        "--max-batch-size",
        min=1,
        max=15,
        help="Maximum functions packed into a single LLM batch",
    ),
) -> None:
    if not file and not folder and not diff:
        typer.echo("Error: provide a file path, --folder, or --diff")
        raise typer.Exit(code=1)

    try:
        llm = create_provider(provider_name=provider, model=model)
    except ValueError as exc:
        typer.echo(f"Error: {exc}")
        raise typer.Exit(code=1)

    changed_map: dict[Path, set[int]] | None = None
    if diff:
        try:
            repo_dir = str(Path(file).parent) if file else (folder or ".")
            changed_map = get_git_changed_lines(repo_dir=repo_dir, staged=staged)
        except RuntimeError as exc:
            typer.echo(f"Error: {exc}")
            raise typer.Exit(code=1)

    targets: list[Path] = []
    if file:
        targets.append(Path(file))
    elif folder:
        folder_path = Path(folder)
        targets = discover_python_files(folder_path)
        if not targets:
            typer.echo(f"No source Python files found in {folder}")
            raise typer.Exit(code=1)
    elif changed_map is not None:
        targets = sorted(p for p in changed_map if p.exists() and is_candidate_source_file(p))
        if not targets:
            typer.echo("No modified source Python files found in git diff.")
            return

    for target in targets:
        changed_lines = changed_map.get(target.resolve()) if changed_map is not None else None
        run_for_file(
            filepath=str(target),
            output_dir=output,
            verify=verify,
            branch_cov=branch_cov,
            append=append,
            provider=llm,
            changed_lines=changed_lines,
            max_retries=max_retries,
            batch_tokens=batch_tokens,
            max_batch_size=max_batch_size,
        )


def run_for_file(
    filepath: str,
    output_dir: str | None = None,
    verify: bool = True,
    branch_cov: bool = True,
    append: bool = False,
    provider: LLMProvider | None = None,
    changed_lines: set[int] | None = None,
    max_retries: int = 2,
    batch_tokens: int = DEFAULT_BATCH_TOKENS,
    max_batch_size: int = DEFAULT_MAX_FUNCTIONS_PER_BATCH,
) -> VerifiedSuite | None:
    typer.echo(f"Processing: {filepath}")

    profile = analyze_file(filepath)
    if profile.primary_type in SKIP_TYPES:
        typer.echo(f"  Skipping — {profile.primary_type} files are not supported.")
        return None

    if profile.primary_type in {"db", "requests", "fastapi", "flask"}:
        typer.echo(f"  Detected: {profile.primary_type} (frameworks: {sorted(profile.frameworks)})")

    context = extract_module_context(filepath)
    fns: list[FunctionInfo] = context.functions

    if changed_lines is not None:
        fns = filter_functions_by_changed_lines(fns, changed_lines)
        if not fns:
            typer.echo("  No public functions modified in git diff.")
            return None

    if not fns:
        typer.echo("  No public functions found.")
        return None

    planned_batches = batch_functions(
        fns,
        max_batch_tokens=batch_tokens,
        max_functions_per_batch=max_batch_size,
    )
    typer.echo(
        f"  Found {len(fns)} function(s): {[f.name for f in fns]} "
        f"({len(planned_batches)} LLM batch(es))"
    )

    llm = provider or create_provider("groq")

    async def _execute_pipeline() -> VerifiedSuite | None:
        try:
            test_content = await generate_all_tests(
                functions=fns,
                filepath=filepath,
                file_type=profile.primary_type,
                provider=llm,
                profile=profile,
                context=context,
                max_batch_tokens=batch_tokens,
                max_functions_per_batch=max_batch_size,
            )

            output_path = write_tests(filepath, test_content, output_dir, append=append)
            typer.echo(f"  Tests written to: {output_path}")

            if not verify:
                return None

            typer.echo("  Verifying with pytest & branch coverage...")
            final_path = resolve_test_output_path(filepath, output_dir)
            return await verify_and_heal(
                test_content=final_path.read_text(encoding="utf-8"),
                source_filepath=filepath,
                output_test_path=str(final_path),
                provider=llm,
                context=context,
                profile=profile,
                max_retries=max_retries,
                enable_branch_pass=branch_cov,
            )
        finally:
            aclose = getattr(llm, "aclose", None)
            if callable(aclose):
                await aclose()

    suite = asyncio.run(_execute_pipeline())
    if suite is None:
        return None

    res = suite.result
    typer.echo(
        f"  Results: {res.passed} passed, {res.failed} failed, {res.errors} error(s) "
        f"(self-heal retries: {suite.retries_used})"
    )
    if res.coverage:
        cov = res.coverage
        typer.echo(
            f"  Coverage: {cov.line_percent:.1f}% line ({cov.covered_lines}/{cov.total_lines}), "
            f"{cov.branch_percent:.1f}% branch ({cov.covered_branches}/{cov.total_branches})"
        )
        if cov.missing_lines:
            typer.echo(f"  Missing lines: {cov.missing_lines}")

    if suite.caught_bugs:
        typer.echo(f"  Potential source bug(s) caught ({len(suite.caught_bugs)}):")
        for bug in suite.caught_bugs:
            typer.echo(f"    - {bug.test_name}: {bug.error_type} — {bug.message}")

    return suite


if __name__ == "__main__":
    app()
