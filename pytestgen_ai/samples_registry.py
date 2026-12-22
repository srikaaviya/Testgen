"""Built-in showcase samples for the pytestgen-ai Web Playground."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path

_SAMPLES_PROD_DIR = Path(__file__).resolve().parent.parent / "samples" / "prod"


@dataclass(frozen=True)
class SamplePreset:
    id: str
    title: str
    badge: str
    description: str
    filename: str
    code: str


_SAMPLE_SPECS: list[tuple[str, str, str, str, str]] = [
    (
        "pricing_service",
        "Pricing Service",
        "Business Logic",
        "Order pricing with dependency injection, coupon caps, and validation errors.",
        "pricing_service.py",
    ),
    (
        "rbac_api",
        "FastAPI RBAC",
        "FastAPI",
        "Bearer-token auth & role-based routes testing 401, 403, and 200 responses.",
        "rbac_api.py",
    ),
    (
        "async_notifier",
        "Async Alerts",
        "Async + HTTPX",
        "Async webhook alerting with httpx, retries, and severity validation.",
        "async_notifier.py",
    ),
    (
        "webhook_parser",
        "Webhook HMAC",
        "Security",
        "HMAC-SHA256 signature verification, env vars, and UTC event normalization.",
        "webhook_parser.py",
    ),
    (
        "order_state_machine",
        "Order State Machine",
        "State Machine",
        "Order lifecycle transitions with guardrails against illegal state jumps.",
        "order_state_machine.py",
    ),
]


def _load_sample_code(filename: str) -> str:
    path = _SAMPLES_PROD_DIR / filename
    if path.exists():
        return path.read_text(encoding="utf-8")
    return (
        f'"""Fallback sample for {filename}."""\n\n'
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n"
    )


def list_samples() -> list[dict[str, str]]:
    """Return the built-in Web Playground sample presets as JSON-serializable dicts."""
    presets: list[SamplePreset] = []
    for sample_id, title, badge, description, filename in _SAMPLE_SPECS:
        presets.append(
            SamplePreset(
                id=sample_id,
                title=title,
                badge=badge,
                description=description,
                filename=filename,
                code=_load_sample_code(filename),
            )
        )
    return [asdict(item) for item in presets]
