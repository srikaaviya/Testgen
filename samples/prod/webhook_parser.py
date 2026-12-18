"""Realistic production sample: webhook parser with HMAC, env var & datetime."""

from __future__ import annotations

import hashlib
import hmac
import os
from datetime import UTC, datetime


class WebhookSignatureError(PermissionError):
    """Raised when a webhook HMAC signature is invalid or missing."""


def verify_webhook_signature(payload: bytes, signature: str) -> bool:
    secret = os.getenv("WEBHOOK_SECRET")
    if not secret:
        raise WebhookSignatureError("WEBHOOK_SECRET is not configured")
    if not signature:
        raise WebhookSignatureError("Missing signature header")

    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise WebhookSignatureError("Invalid webhook signature")
    return True


def normalize_event(raw_event: dict) -> dict:
    event_type = raw_event.get("type")
    if not event_type or not isinstance(event_type, str):
        raise ValueError("Event must contain a non-empty string 'type'")

    return {
        "type": event_type.strip().lower(),
        "id": str(raw_event.get("id", "")),
        "received_at": datetime.now(UTC).isoformat(),
    }
