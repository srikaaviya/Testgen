"""Realistic production sample: filesystem (Path), env vars, and UTC timestamps."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path


class ConfigError(ValueError):
    """Raised when a configuration file is missing or invalid."""


def load_json_config(config_path: Path) -> dict:
    if not config_path.exists():
        raise ConfigError(f"Config file not found: {config_path}")
    try:
        raw = config_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in config file: {config_path}") from exc
    if not isinstance(data, dict):
        raise ConfigError("Config root must be a JSON object")
    return data


def resolve_app_env() -> dict[str, str | bool]:
    env_name = os.getenv("APP_ENV", "development").strip().lower()
    debug_flag = os.getenv("APP_DEBUG", "false").strip().lower() in {"1", "true", "yes"}
    return {"env": env_name, "debug": debug_flag}


def save_audit_snapshot(output_dir: Path, payload: dict) -> Path:
    if not payload:
        raise ValueError("Audit payload cannot be empty")
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    snapshot_path = output_dir / f"audit_{stamp}.json"
    record = {
        "saved_at": datetime.now(UTC).isoformat(),
        "env": resolve_app_env()["env"],
        "payload": payload,
    }
    snapshot_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return snapshot_path
