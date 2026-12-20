"""Realistic production sample: sqlite3 repository with commits, rollbacks & lookups."""

from __future__ import annotations

import sqlite3


class DuplicateUserError(ValueError):
    """Raised when attempting to insert a user whose email already exists."""


def get_connection(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def create_user(db_path: str, email: str, role: str = "viewer") -> int:
    normalized_email = email.strip().lower()
    if "@" not in normalized_email:
        raise ValueError("Invalid email address")

    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO users (email, role, active) VALUES (?, ?, 1)",
            (normalized_email, role),
        )
        conn.commit()
        return int(cursor.lastrowid)
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise DuplicateUserError(f"User already exists: {normalized_email}") from exc
    finally:
        conn.close()


def get_user_by_email(db_path: str, email: str) -> dict | None:
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, email, role, active FROM users WHERE email = ?",
            (email.strip().lower(),),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        return dict(row)
    finally:
        conn.close()


def deactivate_user(db_path: str, user_id: int) -> bool:
    if user_id <= 0:
        raise ValueError("user_id must be positive")
    conn = get_connection(db_path)
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET active = 0 WHERE id = ?", (user_id,))
        conn.commit()
        return cursor.rowcount > 0
    finally:
        conn.close()
