"""Realistic production sample: FastAPI Auth & RBAC (401/403/200) routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="RBAC Reports API")

VALID_TOKENS: dict[str, dict[str, str]] = {
    "token-admin": {"username": "alice", "role": "admin"},
    "token-editor": {"username": "bob", "role": "editor"},
    "token-viewer": {"username": "carol", "role": "viewer"},
}

_REPORTS_STORE: dict[int, dict[str, str | int]] = {
    1: {"id": 1, "title": "Q1 Revenue", "owner": "alice"},
}


class ReportCreate(BaseModel):
    title: str = Field(..., min_length=3, max_length=100)


def get_current_user(
    authorization: Annotated[str | None, Header()] = None,
) -> dict[str, str]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or malformed Bearer token")
    token = authorization.removeprefix("Bearer ").strip()
    user = VALID_TOKENS.get(token)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid authentication token")
    return user


def get_reports_store() -> dict[int, dict[str, str | int]]:
    return _REPORTS_STORE


@app.get("/reports")
async def list_reports(
    user: Annotated[dict[str, str], Depends(get_current_user)],
    store: Annotated[dict[int, dict[str, str | int]], Depends(get_reports_store)],
) -> dict:
    return {"requested_by": user["username"], "reports": list(store.values())}


@app.post("/reports", status_code=201)
async def create_report(
    payload: ReportCreate,
    user: Annotated[dict[str, str], Depends(get_current_user)],
    store: Annotated[dict[int, dict[str, str | int]], Depends(get_reports_store)],
) -> dict:
    if user["role"] not in {"admin", "editor"}:
        raise HTTPException(status_code=403, detail="Editor or admin role required")
    report_id = max(store.keys(), default=0) + 1
    record: dict[str, str | int] = {
        "id": report_id,
        "title": payload.title.strip(),
        "owner": user["username"],
    }
    store[report_id] = record
    return record


@app.delete("/reports/{report_id}")
async def delete_report(
    report_id: int,
    user: Annotated[dict[str, str], Depends(get_current_user)],
    store: Annotated[dict[int, dict[str, str | int]], Depends(get_reports_store)],
) -> dict:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin role required")
    if report_id not in store:
        raise HTTPException(status_code=404, detail="Report not found")
    deleted = store.pop(report_id)
    return {"deleted_id": deleted["id"], "deleted_by": user["username"]}
