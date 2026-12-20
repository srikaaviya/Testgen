"""Realistic production sample: idempotent payment worker with retry & backoff."""

from __future__ import annotations

import time
from collections.abc import Callable


class TransientPaymentError(RuntimeError):
    """Retryable upstream gateway timeout or 5xx error."""


class PermanentPaymentError(ValueError):
    """Non-retryable decline (e.g., invalid card or insufficient funds)."""


class PaymentWorker:
    """Processes charges safely with idempotency keys and retry backoff."""

    def __init__(
        self,
        gateway_charge: Callable[[str, int], dict],
        processed_store: dict[str, dict] | None = None,
        max_attempts: int = 3,
        base_delay_sec: float = 0.5,
    ) -> None:
        self.gateway_charge = gateway_charge
        self.processed_store: dict[str, dict] = (
            processed_store if processed_store is not None else {}
        )
        self.max_attempts = max_attempts
        self.base_delay_sec = base_delay_sec

    def process_payment(self, idempotency_key: str, customer_id: str, amount_cents: int) -> dict:
        if not idempotency_key or not idempotency_key.strip():
            raise ValueError("idempotency_key is required")
        if amount_cents <= 0:
            raise ValueError("amount_cents must be positive")

        key = idempotency_key.strip()
        if key in self.processed_store:
            return {**self.processed_store[key], "replayed": True}

        last_error: Exception | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                receipt = self.gateway_charge(customer_id, amount_cents)
                record = {
                    "idempotency_key": key,
                    "customer_id": customer_id,
                    "amount_cents": amount_cents,
                    "receipt": receipt,
                    "attempts": attempt,
                    "replayed": False,
                }
                self.processed_store[key] = record
                return record
            except PermanentPaymentError:
                raise
            except TransientPaymentError as exc:
                last_error = exc
                if attempt < self.max_attempts:
                    time.sleep(self.base_delay_sec * (2 ** (attempt - 1)))

        raise TransientPaymentError(
            f"Payment failed after {self.max_attempts} attempts"
        ) from last_error
