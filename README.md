# pytestgen-ai

Auto-generate, verify, and self-heal `pytest` suites with **branch coverage** for Python codebases.

```
your code → AST & framework analysis → LLM (parallel) → AST sanitize → pytest + branch cov → self-heal → verified tests
```

## What's New in v0.2 / v2 Core Engine

- **Closed-loop verification & self-healing (`--verify`)** — runs `pytest` automatically, classifies failures into **test bugs** (repaired up to 2x) vs. **potential source bugs** (flagged to you instead of silenced).
- **Branch coverage + coverage-guided pass (`--branch-cov`)** — runs `pytest --cov-branch`, parses missing lines and branches, and generates targeted tests for uncovered branches.
- **Production Python support** — understands `async def`, `@staticmethod`, `@classmethod`, `@property`, `@dataclass`, Pydantic `BaseModel`, FastAPI (`TestClient`), Flask, `httpx`/`requests`, `datetime`, env vars, and nested packages (`src/app/service.py`).
- **Incremental & diff-aware (`--append`, `--diff`)** — appends new tests without overwriting hand-written tests, and targets only functions changed in `git diff`.
- **Multi-provider LLMs (`--provider`)** — supports **Groq** (default), **Claude (Anthropic)**, **Gemini**, **OpenAI**, and local **Ollama** (100% private, zero cost) with concurrency limiting and retry backoff.
- **Token-budget batching & prompt caching** — packs small functions into token-budgeted batches (`--batch-tokens 1200`) to cut LLM calls, and orders static rules + shared module context at the prompt prefix (with explicit `cache_control` on Claude) for 50–90% cached-token savings.

## Installation

```bash
pip install pytestgen-ai
```

Set an API key (or use local Ollama with no key):

```bash
export GROQ_API_KEY=your_key_here        # default provider
# export ANTHROPIC_API_KEY=your_key_here # --provider claude
# export GEMINI_API_KEY=your_key_here    # --provider gemini
# export OPENAI_API_KEY=your_key_here    # --provider openai
```

## Usage

Both `pytestgen-ai` and `testgen` CLI commands are available:

```bash
# Single file (generates, verifies, self-heals, and reports branch coverage)
pytestgen-ai src/app/pricing.py

# Entire folder (automatically skips test_*.py, conftest.py, __init__.py, .venv/)
pytestgen-ai --folder src/ --output tests/

# Only test functions changed in git diff and append to existing test files
pytestgen-ai --diff --append

# Use Claude, Gemini, OpenAI, or local Ollama
pytestgen-ai auth.py --provider claude
pytestgen-ai auth.py --provider gemini
pytestgen-ai auth.py --provider ollama --model qwen2.5-coder:7b

# Tune or disable token-budget batching (0 = 1 LLM call per function)
pytestgen-ai src/app/pricing.py --batch-tokens 1200 --max-batch-size 5
pytestgen-ai src/app/pricing.py --batch-tokens 0

# Generate without running pytest verification
pytestgen-ai auth.py --no-verify
```

## Supported File Types

| File type | Support |
|---|---|
| Pure functions & business logic classes (DI, `@dataclass`) | Full support |
| Pydantic models, parsers & validators | Full support |
| Async functions (`async def` / `pytest-asyncio`) | Full support |
| FastAPI & Flask routes (`TestClient`) | Full support |
| HTTP wrappers (`httpx`, `requests`) | Supported (`respx` / `monkeypatch`) |
| Database modules (`psycopg2`, SQLAlchemy, `sqlite3`) | Supported (mocked boundaries / SQLite) |
| Selenium / Playwright browser automation | Skipped |

## REST API

Install optional API dependencies:

```bash
pip install "pytestgen-ai[api]"
uvicorn pytestgen_ai.api:app --reload
```

Upload a `.py` file to `POST /generate` (optionally with `?verify=true&branch_cov=true` and `X-LLM-API-Key` header). Interactive docs at `http://127.0.0.1:8000/docs`.

## Development & Tests

```bash
pip install -e ".[api,dev]"
ruff check pytestgen_ai tests
pytest tests/ -v --cov=pytestgen_ai --cov-branch --cov-report=term-missing
```

## License

MIT
