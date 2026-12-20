"""Live end-to-end verification harness for all 11 pytestgen-ai v2 test categories.

Runs real LLM calls (Groq by default) against realistic production samples plus
a real temporary git repository for `--diff` + `--append`, then writes a summary
table and JSON report.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from pytestgen_ai.cli import run_for_file
from pytestgen_ai.diff_utils import filter_functions_by_changed_lines, get_git_changed_lines
from pytestgen_ai.providers import create_provider
from pytestgen_ai.writer import resolve_test_output_path

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLES_PROD = REPO_ROOT / "samples" / "prod"


@dataclass
class CategoryRunResult:
    category_id: int
    category_name: str
    target_file: str
    status: str  # "PASS" | "PARTIAL" | "FAIL" | "ERROR"
    passed: int = 0
    failed: int = 0
    errors: int = 0
    retries_used: int = 0
    line_coverage: float = 0.0
    branch_coverage: float = 0.0
    caught_bugs: int = 0
    elapsed_sec: float = 0.0
    output_test_file: str = ""
    notes: str = ""


# Unique sample files that cover categories 1..10
FILE_CASES: list[tuple[str, Path, list[tuple[int, str]]]] = [
    (
        "pricing_service",
        SAMPLES_PROD / "pricing_service.py",
        [
            (1, "Unit & Business Logic (@dataclass, DI, exceptions)"),
            (2, "Branch & Path Coverage (--cov-branch)"),
        ],
    ),
    (
        "orders_api",
        SAMPLES_PROD / "orders_api.py",
        [
            (3, "REST API Endpoints (FastAPI TestClient + Depends)"),
            (4, "Schema & Input Validation (Pydantic 422)"),
        ],
    ),
    (
        "webhook_parser",
        SAMPLES_PROD / "webhook_parser.py",
        [
            (5, "Authentication & Crypto Security (HMAC + env + UTC)"),
        ],
    ),
    (
        "rbac_api",
        SAMPLES_PROD / "rbac_api.py",
        [
            (6, "RBAC & Auth Guards (401/403/200 role matrix)"),
        ],
    ),
    (
        "weather_client",
        SAMPLES_PROD / "weather_client.py",
        [
            (7, "Outgoing HTTP Client (httpx / respx / timeouts)"),
        ],
    ),
    (
        "user_repository",
        SAMPLES_PROD / "user_repository.py",
        [
            (8, "Database / SQL Repository Layer (sqlite3 mocking)"),
        ],
    ),
    (
        "async_notifier",
        SAMPLES_PROD / "async_notifier.py",
        [
            (9, "Standalone Async Coroutines (@pytest.mark.asyncio)"),
        ],
    ),
    (
        "config_loader",
        SAMPLES_PROD / "config_loader.py",
        [
            (10, "Time, Env Vars & Filesystem (tmp_path, setenv, UTC)"),
        ],
    ),
    (
        "payment_worker",
        SAMPLES_PROD / "payment_worker.py",
        [
            (12, "Idempotency & Retry Backoff Worker"),
        ],
    ),
    (
        "order_state_machine",
        SAMPLES_PROD / "order_state_machine.py",
        [
            (13, "State Machine / Order Lifecycle Transitions"),
        ],
    ),
    (
        "etl_pipeline",
        SAMPLES_PROD / "etl_pipeline.py",
        [
            (14, "Data / ETL CSV Parser & Record Cleaner"),
        ],
    ),
    (
        "rate_limiter",
        SAMPLES_PROD / "rate_limiter.py",
        [
            (15, "Rate Limiter, Feature Flags & Cache Fallback"),
        ],
    ),
]


def _run_git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def run_diff_and_append_live_case(
    provider_name: str,
    model: str | None,
    output_root: Path,
) -> CategoryRunResult:
    """Category 11: Real git repo `--diff` + `--append` preserving hand-written tests."""
    start = time.perf_counter()
    try:
        with tempfile.TemporaryDirectory(prefix="pytestgen_live_diff_") as tmp:
            repo = Path(tmp)
            _run_git(repo, "init")
            _run_git(repo, "config", "user.email", "live-test@example.com")
            _run_git(repo, "config", "user.name", "Live Tester")

            src = repo / "discounts.py"
            src.write_text(
                "def flat_discount(amount: float, off: float) -> float:\n"
                "    if off < 0:\n"
                "        raise ValueError('off must be non-negative')\n"
                "    return max(0.0, round(amount - off, 2))\n",
                encoding="utf-8",
            )
            test_file = repo / "test_discounts.py"
            handwritten_marker = "def test_handwritten_flat_discount_preserved():"
            test_file.write_text(
                "from discounts import flat_discount\n\n\n"
                f"{handwritten_marker}\n"
                "    assert flat_discount(100.0, 15.0) == 85.0\n",
                encoding="utf-8",
            )
            _run_git(repo, "add", ".")
            _run_git(repo, "commit", "-m", "initial commit")

            # Add a new function (creating a real unstaged git diff)
            src.write_text(
                src.read_text(encoding="utf-8")
                + "\n\ndef tiered_discount(amount: float, tier: str) -> float:\n"
                "    if amount < 0:\n"
                "        raise ValueError('amount must be non-negative')\n"
                "    rates = {'gold': 0.20, 'silver': 0.10, 'bronze': 0.05}\n"
                "    rate = rates.get(tier.lower(), 0.0)\n"
                "    return round(amount * (1.0 - rate), 2)\n",
                encoding="utf-8",
            )

            changed = get_git_changed_lines(repo_dir=str(repo), staged=False)
            resolved_src = src.resolve()
            changed_lines = changed.get(resolved_src)
            if not changed_lines:
                return CategoryRunResult(
                    category_id=11,
                    category_name="PR Diff (--diff) & Incremental Merge (--append)",
                    target_file="tmp_repo/discounts.py",
                    status="FAIL",
                    elapsed_sec=round(time.perf_counter() - start, 2),
                    notes="git diff did not detect changed lines",
                )

            provider = create_provider(provider_name, model=model)
            suite = run_for_file(
                filepath=str(resolved_src),
                output_dir=str(repo),
                verify=True,
                branch_cov=True,
                append=True,
                provider=provider,
                max_retries=2,
                changed_lines=changed_lines,
            )

            merged_text = test_file.read_text(encoding="utf-8")
            # Copy merged artifact to output_root so user can inspect it after tmpdir cleanup
            saved_copy = output_root / "test_discounts_diff_append.py"
            saved_copy.write_text(merged_text, encoding="utf-8")

            preserved = handwritten_marker in merged_text
            has_new_tests = "tiered_discount" in merged_text
            # Double-check changed-line filtering isolated only tiered_discount
            from pytestgen_ai.extractor import extract_functions

            filtered_names = [
                f.name
                for f in filter_functions_by_changed_lines(
                    extract_functions(str(resolved_src)), changed_lines
                )
            ]

            elapsed = round(time.perf_counter() - start, 2)
            v = suite.result if suite is not None else None
            ok = (
                suite is not None
                and v is not None
                and v.all_passed
                and preserved
                and has_new_tests
                and filtered_names == ["tiered_discount"]
            )
            cov = v.coverage if v else None
            return CategoryRunResult(
                category_id=11,
                category_name="PR Diff (--diff) & Incremental Merge (--append)",
                target_file="tmp_repo/discounts.py",
                status="PASS" if ok else "FAIL",
                passed=v.passed if v else 0,
                failed=v.failed if v else 0,
                errors=v.errors if v else 0,
                retries_used=suite.retries_used if suite else 0,
                line_coverage=cov.line_percent if cov else 0.0,
                branch_coverage=cov.branch_percent if cov else 0.0,
                caught_bugs=len(suite.caught_bugs) if suite else 0,
                elapsed_sec=elapsed,
                output_test_file=str(saved_copy),
                notes=(
                    f"diff_filtered={filtered_names}, "
                    f"handwritten_preserved={preserved}, new_tests={has_new_tests}"
                ),
            )
    except Exception as exc:  # noqa: BLE001
        return CategoryRunResult(
            category_id=11,
            category_name="PR Diff (--diff) & Incremental Merge (--append)",
            target_file="tmp_repo/discounts.py",
            status="ERROR",
            elapsed_sec=round(time.perf_counter() - start, 2),
            notes=f"{type(exc).__name__}: {exc}",
        )


def run_all(
    provider_name: str,
    model: str | None,
    output_root: Path,
    only_slugs: set[str] | None = None,
) -> list[CategoryRunResult]:
    output_root.mkdir(parents=True, exist_ok=True)
    results: list[CategoryRunResult] = []

    for slug, sample_path, categories in FILE_CASES:
        if only_slugs and slug not in only_slugs:
            continue
        print(f"\n{'=' * 72}")
        print(f"LIVE TEST [{slug}] -> {sample_path.relative_to(REPO_ROOT)}")
        print(f"{'=' * 72}")
        start = time.perf_counter()
        try:
            provider = create_provider(provider_name, model=model)
            suite = run_for_file(
                filepath=str(sample_path),
                output_dir=str(output_root),
                verify=True,
                branch_cov=True,
                append=False,
                provider=provider,
                max_retries=2,
            )
            elapsed = round(time.perf_counter() - start, 2)
            if suite is None:
                status = "FAIL"
                notes = "run_for_file returned None"
                passed = failed = errors = retries = caught = 0
                line_cov = branch_cov = 0.0
                out_file = ""
            else:
                v = suite.result
                passed = v.passed
                failed = v.failed
                errors = v.errors
                retries = suite.retries_used
                line_cov = v.coverage.line_percent if v.coverage else 0.0
                branch_cov = v.coverage.branch_percent if v.coverage else 0.0
                caught = len(suite.caught_bugs)
                out_file = str(resolve_test_output_path(str(sample_path), str(output_root)))

                # Special check for async_notifier: verify real @pytest.mark.asyncio / async def
                extra_note = ""
                if slug == "async_notifier" and Path(out_file).exists():
                    txt = Path(out_file).read_text(encoding="utf-8")
                    has_async_test = "async def test_" in txt
                    extra_note = f"async_def_tests={has_async_test}"
                elif slug == "rbac_api" and Path(out_file).exists():
                    txt = Path(out_file).read_text(encoding="utf-8")
                    has_401 = "401" in txt
                    has_403 = "403" in txt
                    extra_note = f"checks_401={has_401}, checks_403={has_403}"
                elif slug == "config_loader" and Path(out_file).exists():
                    txt = Path(out_file).read_text(encoding="utf-8")
                    has_tmp_path = "tmp_path" in txt
                    has_setenv = "setenv" in txt or "delenv" in txt
                    extra_note = f"uses_tmp_path={has_tmp_path}, uses_env_patch={has_setenv}"

                if v.all_passed:
                    status = "PASS"
                elif caught > 0 and failed == caught and errors == 0:
                    status = "PASS"
                    extra_note = (extra_note + "; " if extra_note else "") + (
                        f"caught {caught} genuine source bug(s)"
                    )
                else:
                    status = "FAIL"
                notes = extra_note

            for cat_id, cat_name in categories:
                results.append(
                    CategoryRunResult(
                        category_id=cat_id,
                        category_name=cat_name,
                        target_file=str(sample_path.relative_to(REPO_ROOT)),
                        status=status,
                        passed=passed,
                        failed=failed,
                        errors=errors,
                        retries_used=retries,
                        line_coverage=line_cov,
                        branch_coverage=branch_cov,
                        caught_bugs=caught,
                        elapsed_sec=elapsed,
                        output_test_file=out_file,
                        notes=notes,
                    )
                )
        except Exception as exc:  # noqa: BLE001
            elapsed = round(time.perf_counter() - start, 2)
            for cat_id, cat_name in categories:
                results.append(
                    CategoryRunResult(
                        category_id=cat_id,
                        category_name=cat_name,
                        target_file=str(sample_path.relative_to(REPO_ROOT)),
                        status="ERROR",
                        elapsed_sec=elapsed,
                        notes=f"{type(exc).__name__}: {exc}",
                    )
                )

    if not only_slugs or "diff_and_append" in only_slugs:
        print(f"\n{'=' * 72}")
        print("LIVE TEST [diff_and_append] -> temporary git repo")
        print(f"{'=' * 72}")
        results.append(run_diff_and_append_live_case(provider_name, model, output_root))

    results.sort(key=lambda r: r.category_id)
    report_path = output_root / "report.json"
    report_path.write_text(
        json.dumps([asdict(r) for r in results], indent=2),
        encoding="utf-8",
    )
    return results


def print_summary(results: list[CategoryRunResult]) -> None:
    print("\n" + "=" * 110)
    print(f"LIVE {len(results)}-CATEGORY VERIFICATION SUMMARY")
    print("=" * 110)
    header = (
        f"{'#':>2} | {'Status':<6} | {'Pass/Fail':<9} | {'Heal':>4} | "
        f"{'Line%':>6} | {'Brch%':>6} | {'Time':>6} | Category"
    )
    print(header)
    print("-" * 110)
    for r in results:
        pf = f"{r.passed}/{r.failed + r.errors}"
        print(
            f"{r.category_id:>2} | {r.status:<6} | {pf:<9} | {r.retries_used:>4} | "
            f"{r.line_coverage:>5.1f}% | {r.branch_coverage:>5.1f}% | "
            f"{r.elapsed_sec:>5.1f}s | {r.category_name}"
        )
        if r.notes:
            print(f"     notes: {r.notes}")
    print("=" * 110)


def main() -> int:
    parser = argparse.ArgumentParser(description="Live-test all 11 pytestgen-ai v2 categories.")
    parser.add_argument("--provider", default="groq", help="LLM provider (default: groq)")
    parser.add_argument("--model", default=None, help="Optional model override")
    parser.add_argument(
        "--output",
        default="/tmp/v2_live_11",
        help="Directory for generated test files and report.json",
    )
    parser.add_argument(
        "--only",
        default=None,
        help="Optional comma-separated list of sample slugs to run (e.g. payment_worker,etl_pipeline)",
    )
    args = parser.parse_args()

    only_slugs = (
        {s.strip() for s in args.only.split(",") if s.strip()} if args.only else None
    )
    results = run_all(args.provider, args.model, Path(args.output), only_slugs=only_slugs)
    print_summary(results)
    return 0 if all(r.status == "PASS" for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
