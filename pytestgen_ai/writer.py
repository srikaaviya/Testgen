from __future__ import annotations

import ast
from pathlib import Path

from pytestgen_ai.sanitizer import deduplicate_test_names, split_imports_and_body


def merge_tests(existing_content: str, new_content: str) -> str:
    """Merge new generated tests into an existing test file without clobbering hand-written tests.

    - Preserves all existing imports, fixtures, helpers, and tests verbatim.
    - Adds only new unique imports from ``new_content``.
    - Appends only top-level functions/classes whose names do not already exist.
    """
    existing_imports, existing_body = split_imports_and_body(existing_content)
    new_imports, new_body = split_imports_and_body(new_content)

    existing_names: set[str] = set()
    try:
        existing_tree = ast.parse(existing_content)
        for node in existing_tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                existing_names.add(node.name)
    except SyntaxError:
        pass

    appended_segments: list[str] = []
    try:
        new_tree = ast.parse(new_body)
        new_lines = new_body.splitlines()
        for node in new_tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name in existing_names:
                    continue
                existing_names.add(node.name)
                start = (node.decorator_list[0].lineno if node.decorator_list else node.lineno) - 1
                end = node.end_lineno or node.lineno
                appended_segments.append("\n".join(new_lines[start:end]))
            else:
                start = node.lineno - 1
                end = node.end_lineno or node.lineno
                appended_segments.append("\n".join(new_lines[start:end]))
    except SyntaxError:
        if new_body.strip():
            appended_segments.append(new_body.strip())

    merged_imports: list[str] = []
    seen_imports: set[str] = set()
    for imp in [*existing_imports, *new_imports]:
        norm = imp.strip()
        if norm and norm not in seen_imports:
            seen_imports.add(norm)
            merged_imports.append(norm)

    parts = []
    if merged_imports:
        parts.append("\n".join(merged_imports))
    if existing_body.strip():
        parts.append(existing_body.strip())
    if appended_segments:
        parts.append("\n\n\n".join(appended_segments))

    merged = "\n\n\n".join(parts)
    return deduplicate_test_names(merged).rstrip() + "\n"


def resolve_test_output_path(source_filepath: str, output_dir: str | None = None) -> Path:
    source_path = Path(source_filepath)
    output_filename = f"test_{source_path.stem}.py"

    if output_dir:
        output_folder = Path(output_dir)
        output_folder.mkdir(parents=True, exist_ok=True)
        return output_folder / output_filename
    return source_path.parent / output_filename


def write_tests(
    source_filepath: str,
    test_content: str,
    output_dir: str | None = None,
    append: bool = False,
) -> str:
    """Write generated tests to disk, optionally merging into an existing test file."""
    output_path = resolve_test_output_path(source_filepath, output_dir)

    final_content = test_content
    if append and output_path.exists():
        existing = output_path.read_text(encoding="utf-8")
        final_content = merge_tests(existing, test_content)

    output_path.write_text(final_content, encoding="utf-8")
    return str(output_path)
