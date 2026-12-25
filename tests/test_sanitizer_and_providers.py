import pytest

from pytestgen_ai.providers import (
    AnthropicProvider,
    GeminiProvider,
    GroqProvider,
    OllamaProvider,
    OpenAIProvider,
    create_provider,
)
from pytestgen_ai.sanitizer import (
    assemble_test_file,
    deduplicate_test_names,
    replace_functions_in_test_file,
    strip_code_fences,
    validate_syntax,
)


def test_strip_code_fences_handles_markdown_and_prose():
    raw = "Here are your tests:\n```python\ndef test_ok():\n    assert 1 == 1\n```\nHope this helps!"
    assert strip_code_fences(raw) == "def test_ok():\n    assert 1 == 1"


def test_validate_syntax_detects_bad_python():
    ok, err = validate_syntax("def test_good():\n    assert True\n")
    assert ok is True
    assert err is None

    ok2, err2 = validate_syntax("def test_bad(\n    assert True\n")
    assert ok2 is False
    assert err2 is not None and "SyntaxError" in err2


def test_deduplicate_test_names_renames_collisions():
    code = (
        "def test_case():\n    assert 1 == 1\n\n"
        "def test_case():\n    assert 2 == 2\n"
    )
    deduped = deduplicate_test_names(code)
    assert "def test_case():" in deduped
    assert "def test_case_2():" in deduped
    ok, _ = validate_syntax(deduped)
    assert ok is True


def test_assemble_test_file_hoists_and_dedupes_imports():
    assembled = assemble_test_file(
        header_imports=["import pytest", "from math_mod import add"],
        blocks=[
            "```python\nimport pytest\nfrom decimal import Decimal\n\ndef test_add():\n    assert add(1, 2) == 3\n```"
        ],
    )
    assert assembled.count("import pytest") == 1
    assert "from decimal import Decimal" in assembled
    assert "```" not in assembled


def test_replace_functions_in_test_file_updates_only_target():
    existing = (
        "import pytest\n\n"
        "def test_keep():\n    assert True\n\n"
        "def test_broken():\n    assert 1 == 2\n"
    )
    repaired = "def test_broken():\n    assert 1 == 1\n"
    updated = replace_functions_in_test_file(existing, repaired)
    assert "def test_keep():" in updated
    assert "assert 1 == 1" in updated
    assert "assert 1 == 2" not in updated


def test_providers_are_lazy_and_factory_validates(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    # Instantiation must NOT raise even with no API key set
    assert isinstance(create_provider("groq"), GroqProvider)
    assert isinstance(create_provider("gemini"), GeminiProvider)
    assert isinstance(create_provider("openai"), OpenAIProvider)
    assert isinstance(create_provider("ollama"), OllamaProvider)

    with pytest.raises(ValueError, match="Unknown provider"):
        create_provider("nonexistent")


@pytest.mark.asyncio
async def test_groq_provider_raises_clear_error_only_when_called(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setattr("pytestgen_ai.providers.load_dotenv", lambda *a, **kw: False)
    provider = GroqProvider(api_key=None)
    with pytest.raises(RuntimeError, match="GROQ_API_KEY"):
        await provider.complete("hello")


@pytest.mark.asyncio
async def test_gemini_openai_ollama_providers_and_429_retry(respx_mock):
    import httpx

    # Gemini with 1 transient 429 then 200 OK — API key must be sent in header, never URL query
    gemini_calls = 0

    def _gemini_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gemini_calls
        gemini_calls += 1
        assert request.headers["x-goog-api-key"] == "test-key"
        assert "key" not in request.url.params
        if gemini_calls == 1:
            return httpx.Response(429, json={"error": "rate limited"})
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "def test_g(): assert True"}]}}]},
        )

    gemini_route = respx_mock.post(
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    ).mock(side_effect=_gemini_handler)
    gemini = GeminiProvider(api_key="test-key")
    assert await gemini.complete("prompt", system="sys") == "def test_g(): assert True"
    assert gemini_route.call_count == 2

    # OpenAI
    respx_mock.post("https://api.openai.com/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={"choices": [{"message": {"content": "def test_o(): assert True"}}]},
        )
    )
    openai_p = OpenAIProvider(api_key="test-key")
    assert await openai_p.complete("prompt", system="sys") == "def test_o(): assert True"

    # Ollama
    respx_mock.post("http://localhost:11434/api/chat").mock(
        return_value=httpx.Response(
            200,
            json={"message": {"content": "def test_ol(): assert True"}},
        )
    )
    ollama = OllamaProvider()
    assert await ollama.complete("prompt", system="sys") == "def test_ol(): assert True"


@pytest.mark.asyncio
async def test_anthropic_claude_provider_sends_ephemeral_prompt_cache(respx_mock, monkeypatch, tmp_path):
    import json

    import httpx

    assert isinstance(create_provider("claude"), AnthropicProvider)
    assert isinstance(create_provider("anthropic"), AnthropicProvider)

    captured_payloads: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(request.content.decode("utf-8")))
        assert request.headers["x-api-key"] == "sk-ant-test"
        assert request.headers["anthropic-version"] == "2023-06-01"
        return httpx.Response(
            200,
            json={"content": [{"type": "text", "text": "def test_claude(): assert True"}]},
        )

    respx_mock.post("https://api.anthropic.com/v1/messages").mock(side_effect=_handler)

    claude = AnthropicProvider(api_key="sk-ant-test")
    result = await claude.complete("user prompt", system="shared static prefix")
    assert result == "def test_claude(): assert True"
    assert len(captured_payloads) == 1
    assert captured_payloads[0]["system"] == [
        {
            "type": "text",
            "text": "shared static prefix",
            "cache_control": {"type": "ephemeral"},
        }
    ]

    # Missing key raises lazily only on call
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr("pytestgen_ai.providers.load_dotenv", lambda *a, **kw: False)
    missing = AnthropicProvider(api_key=None)
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        await missing.complete("hi")


def test_replace_functions_applies_import_only_repair():
    from pytestgen_ai.sanitizer import replace_functions_in_test_file

    existing = (
        "import pytest\n"
        "from rate_limiter import allow\n\n\n"
        "def test_it():\n"
        "    assert rate_limiter.allow('c1') is True\n"
    )
    repaired = replace_functions_in_test_file(existing, "import rate_limiter\n")
    assert "import rate_limiter" in repaired
    assert "def test_it():" in repaired
