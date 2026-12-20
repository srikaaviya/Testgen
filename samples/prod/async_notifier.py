"""Realistic production sample: standalone async httpx notification service."""

from __future__ import annotations

import asyncio

import httpx

ALLOWED_SEVERITIES = {"info", "warning", "critical"}
DEFAULT_ALERT_TIMEOUT = 3.0


class NotificationError(RuntimeError):
    """Raised when an alert webhook delivery fails."""


async def send_alert(
    webhook_url: str,
    message: str,
    severity: str = "info",
) -> dict[str, str | int]:
    if not webhook_url.startswith(("http://", "https://")):
        raise ValueError("webhook_url must start with http:// or https://")
    if not message or not message.strip():
        raise ValueError("Alert message cannot be empty")
    if severity not in ALLOWED_SEVERITIES:
        raise ValueError(f"Unsupported severity: {severity}")

    payload = {"message": message.strip(), "severity": severity}
    try:
        async with httpx.AsyncClient(timeout=DEFAULT_ALERT_TIMEOUT) as client:
            response = await client.post(webhook_url, json=payload)
    except httpx.TimeoutException as exc:
        raise NotificationError(f"Timed out sending alert to {webhook_url}") from exc

    if response.status_code >= 400:
        raise NotificationError(f"Webhook returned HTTP {response.status_code}")

    return {"url": webhook_url, "status_code": response.status_code, "severity": severity}


async def broadcast_alerts(
    webhook_urls: list[str],
    message: str,
    severity: str = "info",
) -> list[dict[str, str | int]]:
    if not webhook_urls:
        return []
    tasks = [send_alert(url, message, severity=severity) for url in webhook_urls]
    return list(await asyncio.gather(*tasks))
