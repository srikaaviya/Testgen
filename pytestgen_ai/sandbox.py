"""Hardened execution sandbox for untrusted Python code in the Web Playground.

Provides three independent layers of defense:
1. AST safety pre-check — blocks dangerous imports/calls before any code runs.
2. Environment scrubbing — builds a minimal allowlisted env so host secrets
   (e.g., GROQ_API_KEY, ANTHROPIC_API_KEY) never enter the pytest subprocess.
3. OS resource limits — caps CPU time, file output size, and open files via
   ``resource.setrlimit`` alongside a strict wall-clock timeout.
"""

from __future__ import annotations

import ast
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

try:
    import resource
except ImportError:  # pragma: no cover - Windows fallback
    resource = None  # type: ignore[assignment]

SANDBOX_MAX_TIMEOUT = 25
SANDBOX_DEFAULT_CPU_SECONDS = 20
SANDBOX_MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MB
SANDBOX_MAX_OPEN_FILES = 256

# Modules that allow arbitrary shell execution, raw networking, or low-level OS escape.
# Safe showcase modules (fastapi, pydantic, httpx, sqlite3, os.getenv, pathlib, datetime,
# asyncio, hashlib, hmac, json, csv, etc.) remain allowed.
BLOCKED_MODULES: frozenset[str] = frozenset(
    {
        "subprocess",
        "socket",
        "ctypes",
        "multiprocessing",
        "shutil",
        "pty",
        "fcntl",
        "signal",
        "ftplib",
        "smtplib",
        "telnetlib",
        "webbrowser",
        "importlib",
        "resource",
        "ssl",
        "urllib",
        "http",
    }
)

BLOCKED_BUILTINS: frozenset[str] = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "__import__",
        "breakpoint",
    }
)

BLOCKED_OS_ATTRS: frozenset[str] = frozenset(
    {
        "system",
        "popen",
        "fork",
        "forkpty",
        "kill",
        "killpg",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "spawnl",
        "spawnle",
        "spawnlp",
        "spawnlpe",
        "spawnv",
        "spawnve",
        "spawnvp",
        "spawnvpe",
        "remove",
        "unlink",
        "rmdir",
        "removedirs",
        "chmod",
        "chown",
        "chroot",
        "startfile",
    }
)

BLOCKED_ASYNCIO_ATTRS: frozenset[str] = frozenset(
    {
        "create_subprocess_exec",
        "create_subprocess_shell",
    }
)


@dataclass
class SafetyReport:
    """Result of an AST sandbox safety check."""

    is_safe: bool
    violations: list[str] = field(default_factory=list)


class SandboxViolationError(ValueError):
    """Raised when submitted code violates the sandbox AST security policy."""

    def __init__(self, violations: list[str]) -> None:
        self.violations = violations
        summary = "; ".join(violations[:5])
        super().__init__(f"Blocked by sandbox security policy: {summary}")


def check_code_safety(source: str) -> SafetyReport:
    """Inspect Python source via AST and return any sandbox policy violations.

    Raises ``SyntaxError`` if ``source`` is not valid Python syntax.
    """
    tree = ast.parse(source)
    violations: list[str] = []

    os_aliases: set[str] = {"os"}
    builtins_aliases: set[str] = {"builtins"}
    asyncio_aliases: set[str] = {"asyncio"}

    # Pass 1: inspect imports and track module aliases (e.g. `import os as o`)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                if root_mod in BLOCKED_MODULES:
                    violations.append(f"Line {node.lineno}: import of '{alias.name}' is not allowed")
                if alias.name == "os" and alias.asname:
                    os_aliases.add(alias.asname)
                elif alias.name == "builtins" and alias.asname:
                    builtins_aliases.add(alias.asname)
                elif alias.name == "asyncio" and alias.asname:
                    asyncio_aliases.add(alias.asname)

        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            root_mod = mod.split(".")[0]
            if root_mod in BLOCKED_MODULES:
                violations.append(f"Line {node.lineno}: import from '{mod}' is not allowed")
            elif root_mod == "os":
                for alias in node.names:
                    if alias.name in BLOCKED_OS_ATTRS or alias.name == "*":
                        violations.append(
                            f"Line {node.lineno}: 'from os import {alias.name}' is not allowed"
                        )
            elif root_mod == "builtins":
                for alias in node.names:
                    if alias.name in BLOCKED_BUILTINS or alias.name == "*":
                        violations.append(
                            f"Line {node.lineno}: 'from builtins import {alias.name}' is not allowed"
                        )
            elif root_mod == "asyncio":
                for alias in node.names:
                    if alias.name in BLOCKED_ASYNCIO_ATTRS:
                        violations.append(
                            f"Line {node.lineno}: 'from asyncio import {alias.name}' is not allowed"
                        )

    # Pass 2: inspect calls and dangerous attribute accesses
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in BLOCKED_BUILTINS:
                violations.append(f"Line {node.lineno}: call to '{node.func.id}()' is not allowed")

        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            target = node.value.id
            attr = node.attr
            if target in os_aliases and attr in BLOCKED_OS_ATTRS:
                violations.append(f"Line {node.lineno}: access to 'os.{attr}' is not allowed")
            elif target in builtins_aliases and attr in BLOCKED_BUILTINS:
                violations.append(f"Line {node.lineno}: access to 'builtins.{attr}' is not allowed")
            elif target in asyncio_aliases and attr in BLOCKED_ASYNCIO_ATTRS:
                violations.append(f"Line {node.lineno}: access to 'asyncio.{attr}' is not allowed")

    return SafetyReport(is_safe=len(violations) == 0, violations=violations)


def assert_code_safe(source: str) -> None:
    """Validate Python source against the AST policy or raise ``SandboxViolationError``."""
    report = check_code_safety(source)
    if not report.is_safe:
        raise SandboxViolationError(report.violations)


def build_sandbox_env(
    py_paths: list[str],
    coverage_file: str | Path,
    temp_home: str | Path,
) -> dict[str, str]:
    """Return a minimal allowlisted environment with zero host secrets."""
    home_str = str(temp_home)
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": os.pathsep.join(py_paths),
        "COVERAGE_FILE": str(coverage_file),
        "HOME": home_str,
        "TMPDIR": home_str,
        "TEMP": home_str,
        "TMP": home_str,
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def _safe_setrlimit(limit_const: int, soft: int, hard: int) -> None:
    """Apply a POSIX rlimit clamped safely to the process's current hard limit."""
    if resource is None:
        return
    try:
        cur_soft, cur_hard = resource.getrlimit(limit_const)
        if cur_hard != resource.RLIM_INFINITY:
            hard = min(hard, cur_hard)
            soft = min(soft, hard)
        else:
            soft = min(soft, hard)
        # Never raise an existing finite soft limit above hard
        if cur_soft != resource.RLIM_INFINITY:
            soft = min(soft, max(cur_soft, hard))
        resource.setrlimit(limit_const, (soft, hard))
    except (OSError, ValueError):
        # Gracefully degrade if the host OS/container disallows a specific rlimit
        pass


def make_resource_limiter(
    cpu_seconds: int = SANDBOX_DEFAULT_CPU_SECONDS,
    max_file_bytes: int = SANDBOX_MAX_FILE_BYTES,
    max_open_files: int = SANDBOX_MAX_OPEN_FILES,
) -> Callable[[], None] | None:
    """Create a ``preexec_fn`` that enforces CPU, file-size, and FD caps in child processes."""
    if resource is None:
        return None

    def _apply_limits() -> None:
        _safe_setrlimit(resource.RLIMIT_CPU, cpu_seconds, cpu_seconds + 2)
        _safe_setrlimit(resource.RLIMIT_FSIZE, max_file_bytes, max_file_bytes)
        _safe_setrlimit(resource.RLIMIT_NOFILE, max_open_files, max_open_files)

    return _apply_limits
