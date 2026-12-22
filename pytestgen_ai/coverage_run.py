from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from pytestgen_ai.extractor import resolve_module_path
from pytestgen_ai.sandbox import (
    SANDBOX_MAX_TIMEOUT,
    build_sandbox_env,
    make_resource_limiter,
)

TEST_BUG_ERRORS = {
    "SyntaxError",
    "IndentationError",
    "TabError",
    "ImportError",
    "ModuleNotFoundError",
    "NameError",
    "FixtureLookupError",
    "CollectionError",
}

RUNTIME_BUG_ERRORS = {
    "ZeroDivisionError",
    "IndexError",
    "KeyError",
    "TypeError",
    "ValueError",
    "AttributeError",
    "RuntimeError",
    "OverflowError",
    "RecursionError",
    "UnboundLocalError",
}

_FRAME_RE = re.compile(r'([A-Za-z0-9_./\\-]+\.py):(\d+):')
_PY_FILE_RE = re.compile(r'File "([^"]+\.py)", line (\d+)')


@dataclass
class TestFailure:
    test_name: str
    error_type: str
    message: str
    traceback: str
    classification: str  # "test_bug" | "possible_source_bug"


@dataclass
class CoverageReport:
    line_percent: float
    branch_percent: float
    missing_lines: list[int] = field(default_factory=list)
    missing_branches: list[tuple[int, int]] = field(default_factory=list)
    covered_lines: int = 0
    total_lines: int = 0
    covered_branches: int = 0
    total_branches: int = 0


@dataclass
class VerificationResult:
    passed: int = 0
    failed: int = 0
    errors: int = 0
    skipped: int = 0
    failures: list[TestFailure] = field(default_factory=list)
    coverage: CoverageReport | None = None
    returncode: int = 0
    raw_output: str = ""

    @property
    def all_passed(self) -> bool:
        return self.returncode == 0 and self.failed == 0 and self.errors == 0 and self.passed > 0


def classify_failure(
    error_type: str,
    message: str,
    traceback_text: str,
    source_filepath: str,
) -> str:
    """Classify a pytest failure as either a ``test_bug`` or ``possible_source_bug``."""
    if error_type in TEST_BUG_ERRORS:
        return "test_bug"

    lower_msg = f"{error_type} {message} {traceback_text}".lower()
    if any(
        hint in lower_msg
        for hint in (
            "fixture",
            "monkeypatch",
            "magicmock",
            "mock object",
            "takes ",
            "missing 1 required positional",
            "unexpected keyword argument",
            "cannot import name",
            "no module named",
        )
    ):
        return "test_bug"

    if error_type == "AssertionError":
        return "test_bug"

    source_name = Path(source_filepath).name
    frames: list[str] = []
    for match in _PY_FILE_RE.finditer(traceback_text):
        frames.append(Path(match.group(1)).name)
    if not frames:
        for match in _FRAME_RE.finditer(traceback_text):
            frames.append(Path(match.group(1)).name)

    # If the innermost traceback frame is inside the user's source file and it's a runtime crash,
    # surface it as a potential bug in the source code rather than silently rewriting the test.
    if frames and frames[-1] == source_name and error_type in RUNTIME_BUG_ERRORS:
        return "possible_source_bug"

    return "test_bug"


def _extract_error_type(message: str, body: str) -> str:
    combined = f"{message}\n{body}"
    for line in reversed(combined.splitlines()):
        stripped = line.strip()
        if stripped.startswith("E   "):
            stripped = stripped[4:].strip()
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception))(?::|\s|$)", stripped)
        if match:
            return match.group(1).split(".")[-1]
    if "AssertionError" in combined or "assert " in combined:
        return "AssertionError"
    return "TestError"


def _parse_junit_xml(junit_path: Path, source_filepath: str) -> tuple[int, int, int, int, list[TestFailure]]:
    if not junit_path.exists():
        return 0, 0, 0, 0, []

    try:
        tree = ET.parse(junit_path)
    except ET.ParseError:
        return 0, 0, 0, 0, []

    root = tree.getroot()
    suites = [root] if root.tag == "testsuite" else list(root.findall("testsuite"))

    total_tests = 0
    failures_count = 0
    errors_count = 0
    skipped_count = 0
    failures: list[TestFailure] = []

    for suite in suites:
        total_tests += int(suite.attrib.get("tests", 0))
        failures_count += int(suite.attrib.get("failures", 0))
        errors_count += int(suite.attrib.get("errors", 0))
        skipped_count += int(suite.attrib.get("skipped", 0))

        for case in suite.findall("testcase"):
            test_name = case.attrib.get("name", "unknown")
            for tag in ("failure", "error"):
                elem = case.find(tag)
                if elem is None:
                    continue
                msg = elem.attrib.get("message", "")
                tb = (elem.text or "").strip()
                err_type = _extract_error_type(msg, tb)
                if tag == "error" and "collection" in test_name.lower():
                    err_type = "CollectionError"
                classification = classify_failure(err_type, msg, tb, source_filepath)
                failures.append(
                    TestFailure(
                        test_name=test_name,
                        error_type=err_type,
                        message=msg,
                        traceback=tb,
                        classification=classification,
                    )
                )

    passed_count = max(0, total_tests - failures_count - errors_count - skipped_count)
    return passed_count, failures_count, errors_count, skipped_count, failures


def _parse_coverage_json(cov_path: Path, source_filepath: str) -> CoverageReport | None:
    if not cov_path.exists():
        return None

    try:
        data = json.loads(cov_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None

    files_map: dict = data.get("files") or {}
    if not files_map:
        return None

    resolved_target = str(Path(source_filepath).resolve())
    target_name = Path(source_filepath).name

    file_entry = None
    for key, entry in files_map.items():
        if str(Path(key).resolve()) == resolved_target:
            file_entry = entry
            break
    if file_entry is None:
        for key, entry in files_map.items():
            if Path(key).name == target_name:
                file_entry = entry
                break
    if file_entry is None:
        file_entry = next(iter(files_map.values()))

    summary = file_entry.get("summary") or {}
    covered_lines = int(summary.get("covered_lines", 0))
    total_lines = int(summary.get("num_statements", 0))
    covered_branches = int(summary.get("covered_branches", 0))
    total_branches = int(summary.get("num_branches", 0))

    line_pct = (covered_lines / total_lines * 100.0) if total_lines > 0 else 100.0
    if total_branches > 0:
        branch_pct = covered_branches / total_branches * 100.0
    else:
        branch_pct = line_pct

    missing_lines = [int(ln) for ln in file_entry.get("missing_lines", [])]
    raw_missing_branches = file_entry.get("missing_branches", [])
    missing_branches = [(int(pair[0]), int(pair[1])) for pair in raw_missing_branches if len(pair) == 2]

    return CoverageReport(
        line_percent=round(line_pct, 1),
        branch_percent=round(branch_pct, 1),
        missing_lines=missing_lines,
        missing_branches=missing_branches,
        covered_lines=covered_lines,
        total_lines=total_lines,
        covered_branches=covered_branches,
        total_branches=total_branches,
    )


def run_pytest_with_coverage(
    test_filepath: str,
    source_filepath: str,
    branch: bool = True,
    timeout: int = 30,
    module_name_override: str | None = None,
    sys_path_root: str | None = None,
    sandboxed: bool = False,
) -> VerificationResult:
    """Run pytest + pytest-cov (with branch coverage) and return structured metrics.

    When ``sandboxed=True``, runs pytest with a scrubbed allowlisted environment
    (no host API keys), POSIX CPU/file ``rlimit`` caps, isolated temp cwd, and a
    hard 25s timeout cap.
    """
    resolved_module, resolved_root = resolve_module_path(source_filepath)
    module_name = module_name_override or resolved_module
    root_dir = sys_path_root or resolved_root
    source_parent = str(Path(source_filepath).resolve().parent)

    effective_timeout = min(timeout, SANDBOX_MAX_TIMEOUT) if sandboxed else timeout

    py_paths = [root_dir]
    if source_parent not in py_paths:
        py_paths.append(source_parent)

    with tempfile.TemporaryDirectory(prefix="pytestgen_cov_") as tmpdir:
        tmp = Path(tmpdir)
        cov_json = tmp / "cov.json"
        junit_xml = tmp / "junit.xml"
        cov_data_file = tmp / ".coverage"

        if sandboxed:
            env = build_sandbox_env(
                py_paths=py_paths,
                coverage_file=cov_data_file,
                temp_home=tmp,
            )
            preexec_fn = make_resource_limiter(cpu_seconds=max(1, min(effective_timeout, 20)))
            run_cwd: str | None = str(tmp)
        else:
            env = os.environ.copy()
            existing_py_path = env.get("PYTHONPATH", "")
            full_py_paths = list(py_paths)
            if existing_py_path:
                full_py_paths.append(existing_py_path)
            env["PYTHONPATH"] = os.pathsep.join(full_py_paths)
            env["COVERAGE_FILE"] = str(cov_data_file)
            preexec_fn = None
            run_cwd = None

        cmd = [
            sys.executable,
            "-m",
            "pytest",
            str(Path(test_filepath).resolve()),
            f"--cov={module_name}",
            f"--cov-report=json:{cov_json}",
            "--cov-report=term-missing",
            f"--junitxml={junit_xml}",
            "--tb=short",
            "-q",
        ]
        if branch:
            cmd.append("--cov-branch")

        try:
            proc = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                text=True,
                env=env,
                timeout=effective_timeout,
                cwd=run_cwd,
                preexec_fn=preexec_fn,
            )
        except subprocess.TimeoutExpired as exc:
            stdout_str = (
                exc.stdout.decode("utf-8", errors="replace")
                if isinstance(exc.stdout, bytes)
                else (exc.stdout or "")
            )
            stderr_str = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else (exc.stderr or "")
            )
            out = stdout_str + stderr_str
            return VerificationResult(
                passed=0,
                failed=0,
                errors=1,
                failures=[
                    TestFailure(
                        test_name="pytest_execution",
                        error_type="TimeoutExpired",
                        message=f"Test run exceeded {effective_timeout}s timeout",
                        traceback=str(out)[-1000:],
                        classification="test_bug",
                    )
                ],
                returncode=124,
                raw_output=str(out),
            )

        raw_output = (proc.stdout or "") + (proc.stderr or "")
        passed, failed, errors, skipped, failures = _parse_junit_xml(junit_xml, source_filepath)
        coverage = _parse_coverage_json(cov_json, source_filepath)

        # Handle pytest collection/syntax error where junit has 0 failures but returncode != 0
        if proc.returncode != 0 and not failures:
            err_type = _extract_error_type("", raw_output)
            failures.append(
                TestFailure(
                    test_name="collection",
                    error_type=err_type,
                    message="Pytest exited with non-zero status during collection or execution",
                    traceback=raw_output[-2000:],
                    classification="test_bug",
                )
            )
            errors = max(errors, 1)

        return VerificationResult(
            passed=passed,
            failed=failed,
            errors=errors,
            skipped=skipped,
            failures=failures,
            coverage=coverage,
            returncode=proc.returncode,
            raw_output=raw_output,
        )


def run_coverage(test_filepath: str, source_filepath: str, branch: bool = True) -> VerificationResult:
    """Backwards-compatible entry point that runs pytest + branch coverage and prints output."""
    result = run_pytest_with_coverage(test_filepath, source_filepath, branch=branch)
    print(result.raw_output)
    if result.all_passed:
        print("  All tests passed.")
    else:
        print("  Some tests failed. Check output above.")
    return result
