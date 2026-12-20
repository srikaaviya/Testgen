"""Realistic production sample: order lifecycle state machine."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class OrderStatus(StrEnum):
    PENDING = "pending"
    PAID = "paid"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"
    REFUNDED = "refunded"


ALLOWED_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.PENDING: {OrderStatus.PAID, OrderStatus.CANCELLED},
    OrderStatus.PAID: {OrderStatus.SHIPPED, OrderStatus.CANCELLED, OrderStatus.REFUNDED},
    OrderStatus.SHIPPED: {OrderStatus.DELIVERED, OrderStatus.REFUNDED},
    OrderStatus.DELIVERED: {OrderStatus.REFUNDED},
    OrderStatus.CANCELLED: set(),
    OrderStatus.REFUNDED: set(),
}


class InvalidStateTransitionError(ValueError):
    """Raised when attempting an illegal order status transition."""


@dataclass
class OrderLifecycle:
    order_id: str
    status: OrderStatus = OrderStatus.PENDING
    history: list[str] = field(default_factory=list)

    def can_transition(self, target: OrderStatus) -> bool:
        return target in ALLOWED_TRANSITIONS.get(self.status, set())

    def transition(self, target: OrderStatus, reason: str = "") -> OrderStatus:
        if not self.can_transition(target):
            raise InvalidStateTransitionError(
                f"Cannot transition order {self.order_id} from {self.status} to {target}"
            )
        prev = self.status
        self.status = target
        entry = f"{prev}->{target}" + (f":{reason.strip()}" if reason.strip() else "")
        self.history.append(entry)
        return self.status

    def is_terminal(self) -> bool:
        return len(ALLOWED_TRANSITIONS.get(self.status, set())) == 0
