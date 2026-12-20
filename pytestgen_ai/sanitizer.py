from __future__ import annotations

import ast
import re

_FENCE_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_IMPORT_LINE_RE = re.compile(r"^\s*(?:from\s+\S+\s+import\s+.+|import\s+.+)$")


def strip_code_fences(raw: str) -> str:
    """Extract Python code if wrapped in markdown fences and trim surrounding prose."""
    text = raw.strip()
    if not text:
        return ""

    matches = _FENCE_RE.findall(text)
    if matches:
        return "\n\n".join(m.strip() for m in matches if m.strip()).strip()

    # Handle unclosed leading fence
    lines = text.splitlines()
    if lines and lines[0].strip().startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def validate_syntax(code: str) -> tuple[bool, str | None]:
    """Return (is_valid, error_message) using Python's AST parser."""
    try:
        ast.parse(code)
        return True, None
    except SyntaxError as exc:
        return False, f"SyntaxError at line {exc.lineno}: {exc.msg}"


def split_imports_and_body(code: str) -> tuple[list[str], str]:
    """Separate top-level import statements from test body code."""
    cleaned = strip_code_fences(code)
    if not cleaned:
        return [], ""

    try:
        tree = ast.parse(cleaned)
    except SyntaxError:
        imports: list[str] = []
        body_lines: list[str] = []
        for line in cleaned.splitlines():
            if _IMPORT_LINE_RE.match(line):
                imports.append(line.strip())
            else:
                body_lines.append(line)
        return imports, "\n".join(body_lines).strip()

    lines = cleaned.splitlines()
    imports = []
    body_segments: list[str] = []

    for node in tree.body:
        start = node.lineno - 1
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.decorator_list:
            start = node.decorator_list[0].lineno - 1
        end = node.end_lineno or node.lineno
        segment = "\n".join(lines[start:end])

        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(segment.strip())
        else:
            body_segments.append(segment)

    return imports, "\n\n".join(body_segments).strip()


def deduplicate_test_names(code: str) -> str:
    """Rename duplicate top-level test function names so pytest runs every test."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code

    seen: dict[str, int] = {}
    lines = code.splitlines()
    # Apply edits from bottom to top to preserve line numbers
    renames: list[tuple[int, str, str]] = []

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = node.name
            count = seen.get(name, 0) + 1
            seen[name] = count
            if count > 1:
                new_name = f"{name}_{count}"
                while new_name in seen:
                    count += 1
                    new_name = f"{name}_{count}"
                seen[new_name] = 1
                renames.append((node.lineno - 1, name, new_name))

    for line_idx, old_name, new_name in reversed(renames):
        lines[line_idx] = re.sub(
            rf"(\b(?:async\s+)?def\s+){re.escape(old_name)}(\s*\()",
            rf"\1{new_name}\2",
            lines[line_idx],
            count=1,
        )

    return "\n".join(lines)


def _dedupe_imports(imports: list[str], target_module: str | None = None) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for imp in imports:
        normalized = imp.strip()
        if not normalized or normalized in seen:
            continue
        # Avoid re-importing the module under test with a conflicting relative import
        if normalized.startswith("from ."):
            continue
        seen.add(normalized)
        result.append(normalized)
    return result


def assemble_test_file(
    header_imports: list[str],
    blocks: list[str],
    target_module: str | None = None,
) -> str:
    """Sanitize LLM blocks, hoist unique imports into header, and deduplicate test names."""
    all_imports = list(header_imports)
    bodies: list[str] = []

    for block in blocks:
        block_imports, body = split_imports_and_body(block)
        all_imports.extend(block_imports)
        if body:
            bodies.append(body)

    unique_imports = _dedupe_imports(all_imports, target_module=target_module)
    combined = "\n".join(unique_imports)
    if bodies:
        combined = f"{combined}\n\n\n" + "\n\n\n".join(bodies)

    combined = deduplicate_test_names(combined)
    return combined.rstrip() + "\n"


def replace_functions_in_test_file(
    existing_code: str,
    replacement_code: str,
) -> str:
    """Replace failing test functions in ``existing_code`` with repaired versions by AST name."""
    rep_imports, rep_body = split_imports_and_body(replacement_code)
    try:
        rep_tree = ast.parse(rep_body)
        exist_tree = ast.parse(existing_code)
    except SyntaxError:
        return existing_code

    rep_lines = rep_body.splitlines()
    replacements: dict[str, str] = {}
    for node in rep_tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start = (node.decorator_list[0].lineno if node.decorator_list else node.lineno) - 1
            end = node.end_lineno or node.lineno
            replacements[node.name] = "\n".join(rep_lines[start:end])

    if not replacements and not rep_imports:
        return existing_code

    exist_lines = existing_code.splitlines()
    imports: list[str] = []
    segments: list[str] = []
    replaced_names: set[str] = set()

    for node in exist_tree.body:
        start = (
            node.decorator_list[0].lineno
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.decorator_list
            else node.lineno
        ) - 1
        end = node.end_lineno or node.lineno
        seg = "\n".join(exist_lines[start:end])

        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(seg.strip())
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in replacements:
            segments.append(replacements[node.name])
            replaced_names.add(node.name)
        else:
            segments.append(seg)

    # Append any newly introduced helper/test functions from the repair
    for name, src in replacements.items():
        if name not in replaced_names:
            segments.append(src)

    imports.extend(rep_imports)
    unique_imports = _dedupe_imports(imports)
    rebuilt = "\n".join(unique_imports) + "\n\n\n" + "\n\n\n".join(segments)
    return deduplicate_test_names(rebuilt).rstrip() + "\n"
