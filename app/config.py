"""Runtime configuration. Environment variables are read lazily so tests can override them."""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def db_path() -> Path:
    return Path(os.environ.get("CNC_DB_PATH", str(BASE_DIR / "cnc_monitor.db")))


def overload_sustain_seconds() -> int:
    return int(os.environ.get("OVERLOAD_SUSTAIN_SECONDS", "60"))


def idle_alert_minutes() -> float:
    return float(os.environ.get("IDLE_ALERT_MINUTES", "15"))


def ingest_api_key() -> str:
    return os.environ.get("INGEST_API_KEY", "").strip()


def session_hours() -> int:
    return int(os.environ.get("SESSION_HOURS", "12"))


SAMPLE_FEED_PATH = BASE_DIR / "data" / "sample_feed.json"
STATIC_DIR = Path(__file__).resolve().parent / "static"
