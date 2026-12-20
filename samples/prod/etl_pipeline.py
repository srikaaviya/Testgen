"""Realistic production sample: fault-tolerant CSV/JSON ETL record cleaner."""

from __future__ import annotations

import csv
import io


def clean_customer_records(csv_text: str) -> dict[str, list[dict] | dict[str, int]]:
    """Parse dirty CSV rows, coerce types, deduplicate by email, and collect bad rows."""
    if not csv_text or not csv_text.strip():
        return {"records": [], "errors": [], "stats": {"total": 0, "valid": 0, "skipped": 0}}

    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    seen_emails: set[str] = set()
    records: list[dict] = []
    errors: list[dict] = []
    total = 0

    for row_num, row in enumerate(reader, start=2):
        total += 1
        email = (row.get("email") or "").strip().lower()
        name = (row.get("name") or "").strip()
        raw_spend = (row.get("spend") or "").strip().replace("$", "").replace(",", "")

        if not email or "@" not in email:
            errors.append({"row": row_num, "reason": "invalid email"})
            continue
        if email in seen_emails:
            errors.append({"row": row_num, "reason": f"duplicate email: {email}"})
            continue

        try:
            spend = round(float(raw_spend), 2)
        except ValueError:
            errors.append({"row": row_num, "reason": "invalid spend amount"})
            continue

        if spend < 0:
            errors.append({"row": row_num, "reason": "negative spend amount"})
            continue

        seen_emails.add(email)
        records.append({"email": email, "name": name or "Unknown", "spend": spend})

    return {
        "records": records,
        "errors": errors,
        "stats": {"total": total, "valid": len(records), "skipped": len(errors)},
    }
