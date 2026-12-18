from __future__ import annotations

import re
import subprocess
from pathlib import Path

from pytestgen_ai.extractor import FunctionInfo

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def parse_unified_diff(diff_text: str, repo_root: Path) -> dict[Path, set[int]]:
    """Parse ``git diff -U0`` output into ``{resolved_py_file: {changed_line_numbers}}``."""
    changed: dict[Path, set[int]] = {}
    current_file: Path | None = None

    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            rel_path = line[6:].strip()
            if rel_path.endswith(".py"):
                current_file = (repo_root / rel_path).resolve()
                changed.setdefault(current_file, set())
            else:
                current_file = None
        elif line.startswith("+++ /dev/null"):
            current_file = None
        elif current_file is not None and line.startswith("@@ "):
            match = _HUNK_RE.match(line)
            if not match:
                continue
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            if count == 0:
                # Pure deletion at line `start` — still mark the surrounding line
                changed[current_file].add(max(1, start))
            else:
                for ln in range(start, start + count):
                    changed[current_file].add(ln)

    return changed


def get_git_changed_lines(
    repo_dir: str = ".",
    staged: bool = False,
    base_ref: str = "HEAD",
) -> dict[Path, set[int]]:
    """Run ``git diff -U0`` in ``repo_dir`` and return changed Python file line numbers."""
    repo_root_proc = subprocess.run(
        ["git", "-C", repo_dir, "rev-parse", "--show-toplevel"],
        check=False,
        capture_output=True,
        text=True,
    )
    if repo_root_proc.returncode != 0:
        raise RuntimeError(f"Not inside a git repository: {repo_dir}")

    repo_root = Path(repo_root_proc.stdout.strip()).resolve()
    cmd = ["git", "-C", str(repo_root), "diff", "-U0"]
    if staged:
        cmd.append("--cached")
    else:
        cmd.append(base_ref)

    diff_proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if diff_proc.returncode != 0:
        raise RuntimeError(f"git diff failed: {diff_proc.stderr.strip()}")

    return parse_unified_diff(diff_proc.stdout, repo_root)


def filter_functions_by_changed_lines(
    functions: list[FunctionInfo],
    changed_lines: set[int],
) -> list[FunctionInfo]:
    """Keep only functions whose source line range intersects ``changed_lines``."""
    if not changed_lines:
        return []
    return [
        fn
        for fn in functions
        if any(fn.lineno <= ln <= max(fn.end_lineno, fn.lineno) for ln in changed_lines)
    ]
