from __future__ import annotations

import ast
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar


@dataclass
class FunctionInfo:
    name: str
    args: list[str]
    source: str
    lineno: int
    class_name: str | None = None
    external_calls: list[str] = field(default_factory=list)
    end_lineno: int = 0
    is_async: bool = False
    decorators: list[str] = field(default_factory=list)
    arg_types: dict[str, str] = field(default_factory=dict)
    return_type: str | None = None
    docstring: str | None = None
    internal_calls: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.external_calls is None:
            self.external_calls = []
        if self.end_lineno == 0:
            self.end_lineno = self.lineno


@dataclass
class ClassContext:
    name: str
    bases: list[str] = field(default_factory=list)
    decorators: list[str] = field(default_factory=list)
    init_source: str | None = None
    fields: list[str] = field(default_factory=list)
    is_dataclass: bool = False
    is_pydantic: bool = False
    is_exception: bool = False


@dataclass
class ModuleContext:
    filepath: str
    module_name: str
    sys_path_root: str
    source_imports: list[str] = field(default_factory=list)
    classes: dict[str, ClassContext] = field(default_factory=dict)
    constants: list[str] = field(default_factory=list)
    exceptions: list[str] = field(default_factory=list)
    functions: list[FunctionInfo] = field(default_factory=list)
    app_variable: str | None = None


def resolve_module_path(filepath: str) -> tuple[str, str]:
    """Resolve (dotted_module_name, sys_path_root) for flat scripts or nested packages.

    Walks upward from the file's directory while ``__init__.py`` exists so
    ``src/app/services/billing.py`` resolves to ``("app.services.billing", ".../src")``
    and a flat ``samples/auth.py`` resolves to ``("auth", ".../samples")``.
    """
    path = Path(filepath).resolve()
    parts = [path.stem]
    current_dir = path.parent

    while (current_dir / "__init__.py").exists():
        parts.append(current_dir.name)
        current_dir = current_dir.parent

    parts.reverse()
    return ".".join(parts), str(current_dir)


def _unparse_safe(node: ast.AST | None) -> str:
    if node is None:
        return ""
    try:
        return ast.unparse(node)
    except (TypeError, ValueError, AttributeError):
        return ""


def _resolve_attr_chain(node: ast.AST) -> list[str] | None:
    """Resolve ``a.b.c`` into ``['a', 'b', 'c']``; returns None if not a pure chain."""
    parts: list[str] = []
    curr: ast.AST = node
    while isinstance(curr, ast.Attribute):
        parts.append(curr.attr)
        curr = curr.value
    if isinstance(curr, ast.Name):
        parts.append(curr.id)
        parts.reverse()
        return parts
    return None


def _is_exception_class(node: ast.ClassDef) -> bool:
    for base in node.bases:
        base_str = _unparse_safe(base)
        if base_str.endswith(("Error", "Exception")) or base_str in {"Exception", "BaseException"}:
            return True
    return False


class FunctionVisitor(ast.NodeVisitor):
    """AST visitor that extracts public module functions and class methods."""

    BUILTIN_NAMES: ClassVar[frozenset[str]] = frozenset({
        "print", "range", "len", "int", "str", "float", "bool", "list", "dict",
        "set", "tuple", "type", "isinstance", "issubclass", "hasattr", "getattr",
        "setattr", "delattr", "enumerate", "zip", "map", "filter", "sorted",
        "reversed", "sum", "min", "max", "abs", "round", "input",
        "repr", "format", "hash", "id", "iter", "next", "super", "vars",
        "dir", "callable", "any", "all", "hex", "oct", "bin", "chr", "ord",
        "ValueError", "TypeError", "KeyError", "IndexError", "RuntimeError",
        "ZeroDivisionError", "NotImplementedError", "AttributeError", "Exception",
    })

    STDLIB_PURE_NAMES: ClassVar[frozenset[str]] = frozenset({
        "defaultdict", "deque", "Counter", "OrderedDict", "namedtuple",
        "chain", "product", "combinations", "permutations", "groupby",
        "timedelta", "date", "Decimal",
        "json", "csv", "re", "math", "copy", "deepcopy",
        "partial", "wraps", "reduce", "heappush", "heappop", "bisect",
        "StringIO", "BytesIO", "dataclass", "field",
        "Enum", "IntEnum", "StrEnum", "Literal", "Optional", "Union",
    })

    NON_DETERMINISTIC_CALLS: ClassVar[frozenset[str]] = frozenset({
        "open", "os.getenv", "os.environ.get", "datetime.now", "datetime.utcnow",
        "date.today", "time.time", "time.sleep", "random.random", "random.randint",
        "random.choice", "uuid.uuid4",
    })

    def __init__(
        self,
        source_lines: list[str],
        imported_names: set[str],
        same_file_functions: set[str] | None = None,
    ) -> None:
        self.source_lines = source_lines
        self.functions: list[FunctionInfo] = []
        self.current_class: str | None = None
        self.imported_names = imported_names
        self.same_file_functions = same_file_functions or set()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if _is_exception_class(node):
            return

        previous_class = self.current_class
        self.current_class = node.name
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.visit(item)
        self.current_class = previous_class

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._process_function(node, is_async=False)
        # Intentionally do NOT call generic_visit: nested inner functions cannot be imported.

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._process_function(node, is_async=True)

    def _detect_calls(self, node: ast.AST, func_name: str) -> tuple[list[str], list[str]]:
        external: list[str] = []
        internal: list[str] = []
        skip = self.BUILTIN_NAMES | self.STDLIB_PURE_NAMES

        for child in ast.walk(node):
            if not isinstance(child, ast.Call):
                continue

            if isinstance(child.func, ast.Attribute):
                chain = _resolve_attr_chain(child.func)
                if not chain:
                    continue
                full_call = ".".join(chain)
                root = chain[0]

                if full_call in self.NON_DETERMINISTIC_CALLS:
                    external.append(full_call)
                elif root == "self" and len(chain) >= 3:
                    # Injected dependency call like self.repo.get(...) or self.client.post(...)
                    external.append(full_call)
                elif root in self.imported_names and root not in skip:
                    external.append(full_call)
            elif isinstance(child.func, ast.Name):
                name = child.func.id
                if name in self.NON_DETERMINISTIC_CALLS:
                    external.append(name)
                elif name in self.same_file_functions and name != func_name:
                    internal.append(name)
                elif name not in skip and name in self.imported_names:
                    external.append(name)

        return _dedupe(external), _dedupe(internal)

    def _process_function(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        is_async: bool,
    ) -> None:
        if node.name.startswith("_"):
            return

        all_args = [
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ]
        args: list[str] = []
        arg_types: dict[str, str] = {}
        for arg in all_args:
            if arg.arg in {"self", "cls"}:
                continue
            args.append(arg.arg)
            if arg.annotation is not None:
                arg_types[arg.arg] = _unparse_safe(arg.annotation)

        if node.args.vararg:
            args.append(f"*{node.args.vararg.arg}")
        if node.args.kwarg:
            args.append(f"**{node.args.kwarg.arg}")

        decorators = [_unparse_safe(d) for d in node.decorator_list]
        return_type = _unparse_safe(node.returns) or None
        docstring = ast.get_docstring(node)

        start = (node.decorator_list[0].lineno if node.decorator_list else node.lineno) - 1
        end = node.end_lineno or node.lineno
        raw_source = "\n".join(self.source_lines[start:end])
        source = textwrap.dedent(raw_source)

        external_calls, internal_calls = self._detect_calls(node, node.name)

        self.functions.append(
            FunctionInfo(
                name=node.name,
                args=args,
                source=source,
                lineno=node.lineno,
                end_lineno=end,
                class_name=self.current_class,
                external_calls=external_calls,
                is_async=is_async,
                decorators=decorators,
                arg_types=arg_types,
                return_type=return_type,
                docstring=docstring,
                internal_calls=internal_calls,
            )
        )


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _extract_source_imports(tree: ast.Module, module_name: str) -> list[str]:
    """Collect module-level imports, rewriting relative imports into absolute ones."""
    import_lines: list[str] = []
    package_parts = module_name.split(".")[:-1]

    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                suffix = f" as {alias.asname}" if alias.asname else ""
                import_lines.append(f"import {alias.name}{suffix}")
        elif isinstance(node, ast.ImportFrom):
            names = ", ".join(
                (f"{a.name} as {a.asname}" if a.asname else a.name) for a in node.names
            )
            if node.level > 0:
                if node.level - 1 <= len(package_parts):
                    base_parts = package_parts[: len(package_parts) - (node.level - 1)]
                    if node.module:
                        base_parts.append(node.module)
                    resolved = ".".join(base_parts)
                    if resolved:
                        import_lines.append(f"from {resolved} import {names}")
                continue
            module = node.module or ""
            if module == "__future__":
                continue
            import_lines.append(f"from {module} import {names}")

    return _dedupe(import_lines)


def _extract_classes(tree: ast.Module, source_lines: list[str]) -> dict[str, ClassContext]:
    classes: dict[str, ClassContext] = {}

    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue

        bases = [_unparse_safe(b) for b in node.bases]
        decorators = [_unparse_safe(d) for d in node.decorator_list]
        is_dataclass = any("dataclass" in d for d in decorators)
        is_pydantic = any("BaseModel" in b for b in bases)
        is_exception = _is_exception_class(node)

        init_source: str | None = None
        fields: list[str] = []

        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == "__init__":
                start = item.lineno - 1
                end = item.end_lineno or item.lineno
                init_source = textwrap.dedent("\n".join(source_lines[start:end]))
            elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                line = f"{item.target.id}: {_unparse_safe(item.annotation)}"
                if item.value is not None:
                    line += f" = {_unparse_safe(item.value)}"
                fields.append(line)

        classes[node.name] = ClassContext(
            name=node.name,
            bases=bases,
            decorators=decorators,
            init_source=init_source,
            fields=fields,
            is_dataclass=is_dataclass,
            is_pydantic=is_pydantic,
            is_exception=is_exception,
        )

    return classes


def _extract_constants_and_app(tree: ast.Module) -> tuple[list[str], str | None]:
    constants: list[str] = []
    app_variable: str | None = None

    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if not isinstance(target, ast.Name):
                continue
            name = target.id
            if isinstance(node.value, ast.Call):
                call_name = _unparse_safe(node.value.func)
                if call_name in {"FastAPI", "fastapi.FastAPI", "Flask", "flask.Flask", "APIRouter"}:
                    if app_variable is None:
                        app_variable = name
                    continue
            if name.isupper() and not name.startswith("_"):
                rendered = _unparse_safe(node.value)
                if len(rendered) <= 120:
                    constants.append(f"{name} = {rendered}")
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            name = node.target.id
            if name.isupper() and not name.startswith("_") and node.value is not None:
                rendered = _unparse_safe(node.value)
                if len(rendered) <= 120:
                    constants.append(f"{name}: {_unparse_safe(node.annotation)} = {rendered}")

    return constants, app_variable


def extract_module_context(filepath: str, module_name_override: str | None = None) -> ModuleContext:
    """Extract full AST context for a Python source file."""
    path = Path(filepath)
    source_code = path.read_text(encoding="utf-8")
    tree = ast.parse(source_code)
    source_lines = source_code.splitlines()

    module_name, sys_path_root = resolve_module_path(filepath)
    if module_name_override:
        module_name = module_name_override

    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported_names.add(alias.asname or alias.name)

    same_file_functions = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    visitor = FunctionVisitor(source_lines, imported_names, same_file_functions)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            visitor.visit(node)

    classes = _extract_classes(tree, source_lines)
    exceptions = [name for name, cls in classes.items() if cls.is_exception]
    constants, app_variable = _extract_constants_and_app(tree)
    source_imports = _extract_source_imports(tree, module_name)

    return ModuleContext(
        filepath=str(path),
        module_name=module_name,
        sys_path_root=sys_path_root,
        source_imports=source_imports,
        classes=classes,
        constants=constants,
        exceptions=exceptions,
        functions=visitor.functions,
        app_variable=app_variable,
    )


def extract_functions(filepath: str) -> list[FunctionInfo]:
    """Backwards-compatible function extractor."""
    return extract_module_context(filepath).functions
