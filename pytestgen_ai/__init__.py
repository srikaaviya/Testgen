"""pytestgen-ai: Auto-generate, verify, and self-heal pytest suites with branch coverage."""

__version__ = "0.2.0"

from pytestgen_ai.detector import FileProfile, analyze_file, detect_file_type
from pytestgen_ai.extractor import (
    ClassContext,
    FunctionInfo,
    ModuleContext,
    extract_functions,
    extract_module_context,
    resolve_module_path,
)
from pytestgen_ai.providers import LLMProvider, create_provider

__all__ = [
    "ClassContext",
    "FileProfile",
    "FunctionInfo",
    "LLMProvider",
    "ModuleContext",
    "__version__",
    "analyze_file",
    "create_provider",
    "detect_file_type",
    "extract_functions",
    "extract_module_context",
    "resolve_module_path",
]
