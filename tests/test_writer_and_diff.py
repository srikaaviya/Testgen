import subprocess
from pathlib import Path

from pytestgen_ai.diff_utils import (
    filter_functions_by_changed_lines,
    get_git_changed_lines,
    parse_unified_diff,
)
from pytestgen_ai.extractor import extract_functions
from pytestgen_ai.writer import merge_tests, write_tests


def test_merge_tests_preserves_existing_handwritten_tests():
    existing = (
        "import pytest\n"
        "from auth import login\n\n"
        "def test_handwritten_custom():\n"
        "    assert login('admin', 'secret') is True\n"
    )
    new = (
        "import pytest\n"
        "from unittest.mock import MagicMock\n"
        "from auth import login\n\n"
        "def test_handwritten_custom():\n"
        "    assert False  # duplicate name must NOT overwrite existing\n\n"
        "def test_new_edge_case():\n"
        "    assert login('x', 'y') is False\n"
    )

    merged = merge_tests(existing, new)
    assert "from unittest.mock import MagicMock" in merged
    assert "assert login('admin', 'secret') is True" in merged
    assert "assert False" not in merged
    assert "def test_new_edge_case():" in merged


def test_write_tests_append_mode(tmp_path: Path):
    src = tmp_path / "calc.py"
    src.write_text("def add(a, b): return a + b\n", encoding="utf-8")

    first = write_tests(str(src), "from calc import add\n\ndef test_one():\n    assert add(1, 1) == 2\n")
    second = write_tests(
        str(src),
        "from calc import add\n\ndef test_two():\n    assert add(2, 3) == 5\n",
        append=True,
    )
    assert first == second
    text = Path(second).read_text(encoding="utf-8")
    assert "def test_one():" in text
    assert "def test_two():" in text


def test_parse_unified_diff_and_filter_functions(tmp_path: Path):
    src = tmp_path / "mod.py"
    src.write_text(
        "def untouched(x):\n"
        "    return x + 1\n\n"
        "def modified(x):\n"
        "    return x * 10\n",
        encoding="utf-8",
    )
    diff_text = (
        "diff --git a/mod.py b/mod.py\n"
        "--- a/mod.py\n"
        "+++ b/mod.py\n"
        "@@ -5,1 +5,1 @@\n"
        "-    return x * 2\n"
        "+    return x * 10\n"
    )
    changed_map = parse_unified_diff(diff_text, tmp_path)
    fns = extract_functions(str(src))
    filtered = filter_functions_by_changed_lines(fns, changed_map[src.resolve()])
    assert [f.name for f in filtered] == ["modified"]


def test_get_git_changed_lines_in_real_temp_repo(tmp_path: Path):
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    src = tmp_path / "service.py"
    src.write_text(
        "def alpha():\n    return 1\n\ndef beta():\n    return 2\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "service.py"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    # Modify only beta()
    src.write_text(
        "def alpha():\n    return 1\n\ndef beta():\n    return 99\n",
        encoding="utf-8",
    )
    changed = get_git_changed_lines(str(tmp_path))
    fns = extract_functions(str(src))
    selected = filter_functions_by_changed_lines(fns, changed[src.resolve()])
    assert [f.name for f in selected] == ["beta"]
