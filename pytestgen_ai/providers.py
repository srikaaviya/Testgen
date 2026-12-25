from __future__ import annotations

import asyncio
import os
from typing import Protocol, runtime_checkable

import httpx
from dotenv import load_dotenv

DEFAULT_MODELS = {
    "groq": "openai/gpt-oss-120b",
    "gemini": "gemini-2.5-flash",
    "openai": "gpt-4o-mini",
    "claude": "claude-sonnet-4-5",
    "anthropic": "claude-sonnet-4-5",
    "ollama": "qwen2.5-coder:7b",
}


@runtime_checkable
class LLMProvider(Protocol):
    """Minimal async interface for any LLM backend."""

    async def complete(self, prompt: str, system: str = "") -> str: ...


class BaseLLMProvider:
    """Shared concurrency limiting (Semaphore) and exponential retry backoff."""

    def __init__(self, max_concurrency: int = 5, max_retries: int = 3) -> None:
        self._max_concurrency = max(1, max_concurrency)
        self._max_retries = max(1, max_retries)
        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_loop: asyncio.AbstractEventLoop | None = None

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._semaphore_loop is not loop:
            self._semaphore = asyncio.Semaphore(self._max_concurrency)
            self._semaphore_loop = loop
        return self._semaphore

    async def _call_with_retry(self, coro_factory) -> str:
        delay = 1.0
        last_exc: Exception | None = None
        sem = self._get_semaphore()

        for attempt in range(self._max_retries):
            try:
                async with sem:
                    return await coro_factory()
            except Exception as exc:
                last_exc = exc
                status = getattr(exc, "status_code", None)
                if status is None and isinstance(exc, httpx.HTTPStatusError):
                    status = exc.response.status_code
                retryable = status in {429, 500, 502, 503, 504} or "rate" in str(exc).lower()
                if not retryable or attempt == self._max_retries - 1:
                    raise
                await asyncio.sleep(delay)
                delay *= 2

        assert last_exc is not None
        raise last_exc


class GroqProvider(BaseLLMProvider):
    """Lazy-initialized Groq async client."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str = DEFAULT_MODELS["groq"],
        temperature: float = 0.2,
        max_concurrency: int = 5,
    ) -> None:
        super().__init__(max_concurrency=max_concurrency)
        self._api_key = api_key
        self.model = model
        self.temperature = temperature
        self._client = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    def _get_client(self):
        loop = asyncio.get_running_loop()
        if self._client is None or self._client_loop is not loop:
            load_dotenv()
            key = self._api_key or os.getenv("GROQ_API_KEY")
            if not key:
                raise RuntimeError(
                    "GROQ_API_KEY is not set. Export GROQ_API_KEY or pass --provider claude/gemini/openai/ollama."
                )
            from groq import AsyncGroq

            self._client = AsyncGroq(api_key=key)
            self._client_loop = loop
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            client = self._client
            self._client = None
            self._client_loop = None
            await client.close()

    async def complete(self, prompt: str, system: str = "") -> str:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        async def _run() -> str:
            client = self._get_client()
            response = await client.chat.completions.create(
                model=self.model,
                messages=messages,
                temperature=self.temperature,
            )
            return (response.choices[0].message.content or "").strip()

        return await self._call_with_retry(_run)


class GeminiProvider(BaseLLMProvider):
    """Gemini provider using the standard REST endpoint via httpx (no extra SDK required)."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str = DEFAULT_MODELS["gemini"],
        temperature: float = 0.2,
        max_concurrency: int = 5,
    ) -> None:
        super().__init__(max_concurrency=max_concurrency)
        self._api_key = api_key
        self.model = model
        self.temperature = temperature

    def _resolve_key(self) -> str:
        load_dotenv()
        key = self._api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY is not set. Export GEMINI_API_KEY to use Gemini.")
        return key

    async def complete(self, prompt: str, system: str = "") -> str:
        api_key = self._resolve_key()
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.model}:generateContent"
        )
        payload: dict = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": self.temperature},
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}

        async def _run() -> str:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    url,
                    headers={"x-goog-api-key": api_key},
                    json=payload,
                )
                resp.raise_for_status()
                data = resp.json()
                candidates = data.get("candidates") or []
                if not candidates:
                    return ""
                parts = candidates[0].get("content", {}).get("parts") or []
                return "".join(p.get("text", "") for p in parts).strip()

        return await self._call_with_retry(_run)


class OpenAIProvider(BaseLLMProvider):
    """OpenAI (or OpenAI-compatible) provider via httpx."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str = DEFAULT_MODELS["openai"],
        base_url: str = "https://api.openai.com/v1",
        temperature: float = 0.2,
        max_concurrency: int = 5,
    ) -> None:
        super().__init__(max_concurrency=max_concurrency)
        self._api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.temperature = temperature

    def _resolve_key(self) -> str:
        load_dotenv()
        key = self._api_key or os.getenv("OPENAI_API_KEY")
        if not key:
            raise RuntimeError("OPENAI_API_KEY is not set. Export OPENAI_API_KEY to use OpenAI.")
        return key

    async def complete(self, prompt: str, system: str = "") -> str:
        api_key = self._resolve_key()
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        async def _run() -> str:
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": self.model,
                        "messages": messages,
                        "temperature": self.temperature,
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                return (data["choices"][0]["message"]["content"] or "").strip()

        return await self._call_with_retry(_run)


class AnthropicProvider(BaseLLMProvider):
    """Claude (Anthropic) provider via httpx with ephemeral prompt caching on system context."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str = DEFAULT_MODELS["claude"],
        temperature: float = 0.2,
        max_tokens: int = 4096,
        max_concurrency: int = 5,
    ) -> None:
        super().__init__(max_concurrency=max_concurrency)
        self._api_key = api_key
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens

    def _resolve_key(self) -> str:
        load_dotenv()
        key = self._api_key or os.getenv("ANTHROPIC_API_KEY")
        if not key:
            raise RuntimeError(
                "ANTHROPIC_API_KEY is not set. Export ANTHROPIC_API_KEY to use Claude."
            )
        return key

    async def complete(self, prompt: str, system: str = "") -> str:
        api_key = self._resolve_key()
        payload: dict = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            # Explicit Anthropic prompt caching on the static + file-context system prefix
            payload["system"] = [
                {
                    "type": "text",
                    "text": system,
                    "cache_control": {"type": "ephemeral"},
                }
            ]

        async def _run() -> str:
            async with httpx.AsyncClient(timeout=90.0) as client:
                resp = await client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={
                        "x-api-key": api_key,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    },
                    json=payload,
                )
                resp.raise_for_status()
                data = resp.json()
                blocks = data.get("content") or []
                return "".join(
                    b.get("text", "") for b in blocks if b.get("type") == "text"
                ).strip()

        return await self._call_with_retry(_run)


class OllamaProvider(BaseLLMProvider):
    """Local Ollama provider for private, zero-cost test generation."""

    def __init__(
        self,
        model: str = DEFAULT_MODELS["ollama"],
        base_url: str | None = None,
        temperature: float = 0.2,
        max_concurrency: int = 2,
    ) -> None:
        super().__init__(max_concurrency=max_concurrency)
        self.model = model
        self.base_url = (base_url or os.getenv("OLLAMA_HOST") or "http://localhost:11434").rstrip("/")
        self.temperature = temperature

    async def complete(self, prompt: str, system: str = "") -> str:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        async def _run() -> str:
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(
                    f"{self.base_url}/api/chat",
                    json={
                        "model": self.model,
                        "messages": messages,
                        "stream": False,
                        "options": {"temperature": self.temperature},
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                return (data.get("message", {}).get("content") or "").strip()

        return await self._call_with_retry(_run)


def create_provider(
    provider_name: str = "groq",
    model: str | None = None,
    api_key: str | None = None,
    max_concurrency: int = 5,
) -> LLMProvider:
    """Factory returning a configured LLMProvider by name."""
    name = provider_name.strip().lower()
    resolved_model = model or DEFAULT_MODELS.get(name)

    if name == "groq":
        return GroqProvider(
            api_key=api_key,
            model=resolved_model or DEFAULT_MODELS["groq"],
            max_concurrency=max_concurrency,
        )
    if name == "gemini":
        return GeminiProvider(
            api_key=api_key,
            model=resolved_model or DEFAULT_MODELS["gemini"],
            max_concurrency=max_concurrency,
        )
    if name == "openai":
        return OpenAIProvider(
            api_key=api_key,
            model=resolved_model or DEFAULT_MODELS["openai"],
            max_concurrency=max_concurrency,
        )
    if name in {"claude", "anthropic"}:
        return AnthropicProvider(
            api_key=api_key,
            model=resolved_model or DEFAULT_MODELS["claude"],
            max_concurrency=max_concurrency,
        )
    if name == "ollama":
        return OllamaProvider(
            model=resolved_model or DEFAULT_MODELS["ollama"],
            max_concurrency=min(max_concurrency, 2),
        )
    raise ValueError(
        f"Unknown provider '{provider_name}'. Supported: groq, claude, anthropic, gemini, openai, ollama."
    )
