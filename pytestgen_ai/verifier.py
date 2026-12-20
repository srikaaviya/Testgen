from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from pytestgen_ai.coverage_run import TestFailure, VerificationResult, run_pytest_with_coverage
from pytestgen_ai.detector import FileProfile, analyze_file
from pytestgen_ai.extractor import ModuleContext, extract_module_context
from pytestgen_ai.generator import (
    build_branch_coverage_prompt,
    build_cacheable_system_prompt,
    build_repair_prompt,
    number_source_lines,
)
from pytestgen_ai.providers import LLMProvider
from pytestgen_ai.sanitizer import (
    replace_functions_in_test_file,
    strip_code_fences,
    validate_syntax,
)
from pytestgen_ai.writer import merge_tests


@dataclass
class VerifiedSuite:
    test_content: str
    result: VerificationResult
    retries_used: int = 0
    branch_pass_used: bool = False
    caught_bugs: list[TestFailure] = field(default_factory=list)


def _format_failures_for_prompt(failures: list[TestFailure]) -> str:
    blocks = []
    for fail in failures:
        blocks.append(
            f"- Test `{fail.test_name}` failed with `{fail.error_type}`: {fail.message}\n"
            f"  Traceback:\n{fail.traceback[-800:]}"
        )
    return "\n\n".join(blocks)


async def verify_and_heal(
    test_content: str,
    source_filepath: str,
    output_test_path: str,
    provider: LLMProvider,
    context: ModuleContext | None = None,
    profile: FileProfile | None = None,
    max_retries: int = 2,
    enable_branch_pass: bool = True,
    branch_target: float = 90.0,
    timeout: int = 30,
) -> VerifiedSuite:
    """Execute generated tests, self-heal test bugs (up to max_retries), and target missed branches."""
    ctx = context or extract_module_context(source_filepath)
    resolved_profile = profile or analyze_file(source_filepath)
    # Reuse the exact same cacheable system prompt prefix from generation so repairs & branch
    # passes hit the provider's prompt cache!
    system_prompt = build_cacheable_system_prompt(
        module_name=ctx.module_name,
        profile=resolved_profile,
        module_context=ctx,
    )
    source_code = Path(source_filepath).read_text(encoding="utf-8")
    test_path = Path(output_test_path)

    current_content = test_content
    retries_used = 0
    branch_pass_used = False

    # Pre-flight AST syntax validation before hitting pytest
    is_valid, syntax_err = validate_syntax(current_content)
    while not is_valid and retries_used < max_retries:
        retries_used += 1
        repair_prompt = build_repair_prompt(
            module_name=ctx.module_name,
            source_code=source_code,
            current_tests=current_content,
            failure_summaries=f"- Syntax validation failed: {syntax_err}",
        )
        repaired_raw = await provider.complete(repair_prompt, system=system_prompt)
        candidate = strip_code_fences(repaired_raw)
        if candidate:
            # If the full replacement parses cleanly, adopt it
            cand_valid, _ = validate_syntax(candidate)
            if cand_valid:
                current_content = candidate.rstrip() + "\n"
        is_valid, syntax_err = validate_syntax(current_content)

    test_path.write_text(current_content, encoding="utf-8")
    result = run_pytest_with_coverage(
        test_filepath=str(test_path),
        source_filepath=source_filepath,
        branch=enable_branch_pass,
        timeout=timeout,
        module_name_override=ctx.module_name,
        sys_path_root=ctx.sys_path_root,
    )

    # Self-healing retry loop: repair ONLY test_bug failures, never silence possible_source_bug
    while retries_used < max_retries:
        test_bugs = [f for f in result.failures if f.classification == "test_bug"]
        if not test_bugs:
            break

        retries_used += 1
        repair_prompt = build_repair_prompt(
            module_name=ctx.module_name,
            source_code=source_code,
            current_tests=current_content,
            failure_summaries=_format_failures_for_prompt(test_bugs),
        )
        repaired_raw = await provider.complete(repair_prompt, system=system_prompt)
        candidate = replace_functions_in_test_file(current_content, repaired_raw)

        cand_valid, _ = validate_syntax(candidate)
        if not cand_valid or candidate == current_content:
            break

        test_path.write_text(candidate, encoding="utf-8")
        new_result = run_pytest_with_coverage(
            test_filepath=str(test_path),
            source_filepath=source_filepath,
            branch=enable_branch_pass,
            timeout=timeout,
            module_name_override=ctx.module_name,
            sys_path_root=ctx.sys_path_root,
        )

        old_bug_count = len(test_bugs)
        new_bug_count = len([f for f in new_result.failures if f.classification == "test_bug"])
        if new_bug_count <= old_bug_count and (
            new_result.passed >= result.passed or new_bug_count < old_bug_count
        ):
            current_content = candidate
            result = new_result
        else:
            # Roll back if repair regressed the suite, but allow remaining retries to try again
            test_path.write_text(current_content, encoding="utf-8")

    # Coverage-guided branch pass (max 1 extra pass)
    if (
        enable_branch_pass
        and result.coverage is not None
        and (
            result.coverage.branch_percent < branch_target
            or bool(result.coverage.missing_lines)
        )
        and (result.coverage.missing_lines or result.coverage.missing_branches)
    ):
        branch_pass_used = True
        cov_prompt = build_branch_coverage_prompt(
            module_name=ctx.module_name,
            source_code_numbered=number_source_lines(source_filepath),
            current_tests=current_content,
            missing_lines=result.coverage.missing_lines,
            missing_branches=result.coverage.missing_branches,
        )
        extra_raw = await provider.complete(cov_prompt, system=system_prompt)
        expanded = merge_tests(current_content, extra_raw)

        exp_valid, _ = validate_syntax(expanded)
        if exp_valid and expanded != current_content:
            test_path.write_text(expanded, encoding="utf-8")
            exp_result = run_pytest_with_coverage(
                test_filepath=str(test_path),
                source_filepath=source_filepath,
                branch=True,
                timeout=timeout,
                module_name_override=ctx.module_name,
                sys_path_root=ctx.sys_path_root,
            )

            old_test_bugs = len([f for f in result.failures if f.classification == "test_bug"])
            new_test_bugs = len([f for f in exp_result.failures if f.classification == "test_bug"])
            old_branch = result.coverage.branch_percent if result.coverage else 0.0
            new_branch = exp_result.coverage.branch_percent if exp_result.coverage else 0.0
            old_line = result.coverage.line_percent if result.coverage else 0.0
            new_line = exp_result.coverage.line_percent if exp_result.coverage else 0.0

            improved = (new_branch > old_branch) or (new_line > old_line) or (exp_result.passed > result.passed)
            if new_test_bugs <= old_test_bugs and improved:
                current_content = expanded
                result = exp_result
            else:
                test_path.write_text(current_content, encoding="utf-8")

    caught_bugs = [f for f in result.failures if f.classification == "possible_source_bug"]
    return VerifiedSuite(
        test_content=current_content,
        result=result,
        retries_used=retries_used,
        branch_pass_used=branch_pass_used,
        caught_bugs=caught_bugs,
    )
