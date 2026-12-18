from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

SELENIUM_IMPORTS = {"selenium", "playwright"}
FASTAPI_IMPORTS = {"fastapi"}
FLASK_IMPORTS = {"flask"}
HTTP_IMPORTS = {"requests", "httpx", "aiohttp", "urllib3"}
DB_IMPORTS = {"psycopg2", "sqlite3", "sqlalchemy", "pymysql", "asyncpg", "pymongo", "redis"}
PYDANTIC_IMPORTS = {"pydantic"}
TIME_IMPORTS = {"datetime", "time", "zoneinfo"}

# Backwards-compatible alias
REQUESTS_IMPORTS = HTTP_IMPORTS


@dataclass
class FileProfile:
    """Rich static profile of a Python source file."""

    primary_type: str  # "selenium" | "fastapi" | "flask" | "requests" | "db" | "pure"
    frameworks: set[str] = field(default_factory=set)
    uses_async: bool = False
    uses_time: bool = False
    uses_env: bool = False
    uses_filesystem: bool = False


def analyze_file(filepath: str) -> FileProfile:
    """Inspect imports and AST nodes to build a FileProfile."""
    source = Path(filepath).read_text(encoding="utf-8")
    return analyze_source(source)


def analyze_source(source: str) -> FileProfile:
    """Analyze Python source code string directly."""
    tree = ast.parse(source)

    imports: set[str] = set()
    uses_async = False
    uses_time = False
    uses_env = False
    uses_filesystem = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imports.add(node.module.split(".")[0])
        elif isinstance(node, ast.AsyncFunctionDef):
            uses_async = True
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                if node.func.id in {"open", "Path"}:
                    uses_filesystem = True
            elif isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                if attr in {"now", "utcnow", "today", "monotonic", "perf_counter"}:
                    uses_time = True
                elif attr in {"getenv"}:
                    uses_env = True
                elif attr in {"read_text", "write_text", "read_bytes", "write_bytes", "open"}:
                    uses_filesystem = True
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "environ"
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
        ):
            uses_env = True

    if imports & {"asyncio", "anyio"}:
        uses_async = True
    if imports & TIME_IMPORTS:
        uses_time = True
    if imports & {"pathlib", "shutil"}:
        uses_filesystem = True

    frameworks = imports & (
        SELENIUM_IMPORTS
        | FASTAPI_IMPORTS
        | FLASK_IMPORTS
        | HTTP_IMPORTS
        | DB_IMPORTS
        | PYDANTIC_IMPORTS
    )

    if imports & SELENIUM_IMPORTS:
        primary_type = "selenium"
    elif imports & FASTAPI_IMPORTS:
        primary_type = "fastapi"
    elif imports & FLASK_IMPORTS:
        primary_type = "flask"
    elif imports & HTTP_IMPORTS:
        primary_type = "requests"
    elif imports & DB_IMPORTS:
        primary_type = "db"
    else:
        primary_type = "pure"

    return FileProfile(
        primary_type=primary_type,
        frameworks=frameworks,
        uses_async=uses_async,
        uses_time=uses_time,
        uses_env=uses_env,
        uses_filesystem=uses_filesystem,
    )


def detect_file_type(filepath: str) -> str:
    """Backwards-compatible helper returning the primary file type string."""
    return analyze_file(filepath).primary_type
