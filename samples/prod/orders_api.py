"""Realistic production sample: FastAPI router with Pydantic schemas & DI."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="Orders Demo API")

_ORDERS_DB: dict[int, dict] = {}


class OrderCreate(BaseModel):
    customer_email: str
    amount_cents: int = Field(..., gt=0)


class OrderResponse(BaseModel):
    id: int
    customer_email: str
    amount_cents: int
    status: str = "created"


def get_store() -> dict[int, dict]:
    return _ORDERS_DB


@app.post("/orders", response_model=OrderResponse, status_code=201)
async def create_order(
    payload: OrderCreate,
    store: Annotated[dict[int, dict], Depends(get_store)],
) -> OrderResponse:
    order_id = len(store) + 1
    record = {
        "id": order_id,
        "customer_email": payload.customer_email,
        "amount_cents": payload.amount_cents,
        "status": "created",
    }
    store[order_id] = record
    return OrderResponse(**record)


@app.get("/orders/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: int,
    store: Annotated[dict[int, dict], Depends(get_store)],
) -> OrderResponse:
    record = store.get(order_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return OrderResponse(**record)
