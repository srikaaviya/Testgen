"""Realistic production sample: business-logic pricing service with DI & edge cases."""

from __future__ import annotations

from dataclasses import dataclass

MAX_DISCOUNT_PERCENT = 50.0


class InvalidOrderError(ValueError):
    """Raised when an order fails business validation."""


@dataclass
class LineItem:
    sku: str
    unit_price: float
    quantity: int


class PricingService:
    """Calculates order totals with coupon lookup via dependency injection."""

    def __init__(self, coupon_repo, tax_rate: float = 0.0825) -> None:
        self.coupon_repo = coupon_repo
        self.tax_rate = tax_rate

    def calculate_subtotal(self, items: list[LineItem]) -> float:
        if not items:
            raise InvalidOrderError("Order must contain at least one item")
        total = 0.0
        for item in items:
            if item.unit_price < 0 or item.quantity <= 0:
                raise InvalidOrderError(f"Invalid item pricing for {item.sku}")
            total += item.unit_price * item.quantity
        return round(total, 2)

    def calculate_total(self, items: list[LineItem], coupon_code: str | None = None) -> float:
        subtotal = self.calculate_subtotal(items)
        discount_pct = 0.0

        if coupon_code:
            discount_pct = float(self.coupon_repo.get_discount(coupon_code) or 0.0)
            if discount_pct > MAX_DISCOUNT_PERCENT:
                discount_pct = MAX_DISCOUNT_PERCENT
            elif discount_pct < 0:
                raise InvalidOrderError("Discount percentage cannot be negative")

        discounted = subtotal * (1.0 - discount_pct / 100.0)
        taxed = discounted * (1.0 + self.tax_rate)
        return round(taxed, 2)

    @staticmethod
    def average_item_price(total: float, item_count: int) -> float:
        # Intentional edge-case bug when item_count == 0 (raises ZeroDivisionError)
        return round(total / item_count, 2)
