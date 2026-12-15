"""SQLite schema, append-only triggers and startup seed data."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
from datetime import timedelta

from . import config
from .timeutil import fmt_utc, now_utc

PBKDF2_ITERATIONS = 100_000


# --------------------------------------------------------------------------- passwords
def hash_pin(pin: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_pin(pin: str, stored: str) -> bool:
    try:
        algo, iterations, salt_hex, digest_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", pin.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except Exception:
        return False


# --------------------------------------------------------------------------- seed definitions
SEED_USERS = [
    # (username, display_name, pin, role)
    ("ramesh", "Ramesh", "1111", "supervisor"),
    ("anitha", "Anitha", "2222", "supervisor"),
    ("meenakshi", "Meenakshi", "3333", "maintenance"),
    ("kavitha", "Kavitha", "4444", "manager"),
    ("prakash", "Prakash", "5555", "it_admin"),
]

# (cell, machine_id, machine_type, rated_max, off_below, idle_min, idle_max, cutting_min, cutting_max)
SEED_MACHINES = [
    ("C1", "M01", "VMC-850", 15.0, 0.15, 0.15, 1.80, 1.81, 15.0),
    ("C1", "M02", "VMC-850", 15.0, 0.15, 0.15, 1.80, 1.81, 15.0),
    ("C1", "M03", "CNC Lathe", 11.0, 0.10, 0.10, 1.20, 1.21, 11.0),
    ("C1", "M04", "CNC Lathe", 11.0, 0.10, 0.10, 1.20, 1.21, 11.0),
    ("C2", "M05", "5-Axis Mill", 22.0, 0.20, 0.20, 2.50, 2.51, 22.0),
    ("C2", "M06", "5-Axis Mill", 22.0, 0.20, 0.20, 2.50, 2.51, 22.0),
    ("C2", "M07", "Surface Grinder", 7.5, 0.10, 0.10, 0.90, 0.91, 7.5),
    ("C2", "M08", "Surface Grinder", 7.5, 0.10, 0.10, 0.90, 0.91, 7.5),
    ("C3", "M09", "Boring Mill", 18.5, 0.20, 0.20, 2.20, 2.21, 18.5),
    ("C3", "M10", "Boring Mill", 18.5, 0.20, 0.20, 2.20, 2.21, 18.5),
    ("C3", "M11", "HMC-500", 18.5, 0.20, 0.20, 2.20, 2.21, 18.5),
    ("C3", "M12", "HMC-500", 18.5, 0.20, 0.20, 2.20, 2.21, 18.5),
]

# 2026-01-01 00:00 IST == 2025-12-31 18:30 UTC (mapping inception used by the seed)
_INCEPTION_UTC = "2025-12-31T18:30:00.000000Z"
# 2026-11-10 10:00 IST == 2026-11-10 04:30 UTC (M05 meter swap)
_SWAP_AT_UTC = "2026-11-10T04:30:00.000000Z"


def seed_assignments() -> list[dict]:
    rows: list[dict] = []
    for _, machine_id, *_rest in SEED_MACHINES:
        if machine_id == "M05":
            rows.append(
                {
                    "meter_id": "EM-05A",
                    "machine_id": "M05",
                    "valid_from_utc": _INCEPTION_UTC,
                    "valid_to_utc": _SWAP_AT_UTC,
                    "ct_multiplier": 1.0,
                    "note": "Original meter on M05; closed at 10:00 IST on 2026-11-10 when swapped.",
                }
            )
            rows.append(
                {
                    "meter_id": "EM-05B",
                    "machine_id": "M05",
                    "valid_from_utc": _SWAP_AT_UTC,
                    "valid_to_utc": None,
                    "ct_multiplier": 1.0,
                    "note": "Replacement meter + CT ratio change (ct_multiplier 1.0 = packets already primary-scaled).",
                }
            )
        else:
            num = machine_id[1:]
            rows.append(
                {
                    "meter_id": f"EM-{num}A",
                    "machine_id": machine_id,
                    "valid_from_utc": _INCEPTION_UTC,
                    "valid_to_utc": None,
                    "ct_multiplier": 1.0,
                    "note": "Seed mapping",
                }
            )
    return rows


# --------------------------------------------------------------------------- schema
# Manual corrections ledger: append-only, tied to a raw packet, folded over the raw reading at
# query time. Raw packets are never modified. Each row overrides the fields it provides
# (adjusted_kw and/or adjusted_kwh); when several rows target the same packet, the latest
# non-null value per field wins.
MANUAL_ADJUSTMENTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS manual_adjustments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    packet_id TEXT NOT NULL REFERENCES raw_packets(packet_id),
    adjusted_kw REAL CHECK (adjusted_kw IS NULL OR adjusted_kw >= 0),
    adjusted_kwh REAL CHECK (adjusted_kwh IS NULL OR adjusted_kwh >= 0),
    user_id INTEGER NOT NULL REFERENCES users(id),
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    CHECK (adjusted_kw IS NOT NULL OR adjusted_kwh IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_adjust_packet ON manual_adjustments (packet_id);
"""

MANUAL_ADJUSTMENTS_TRIGGERS_SQL = """
CREATE TRIGGER IF NOT EXISTS manual_adjustments_no_update
BEFORE UPDATE ON manual_adjustments
BEGIN
    SELECT RAISE(ABORT, 'manual_adjustments is append-only: UPDATE is forbidden');
END;

CREATE TRIGGER IF NOT EXISTS manual_adjustments_no_delete
BEFORE DELETE ON manual_adjustments
BEGIN
    SELECT RAISE(ABORT, 'manual_adjustments is append-only: DELETE is forbidden');
END;
"""

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('supervisor','maintenance','manager','it_admin')),
    pin_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS machines (
    machine_id TEXT PRIMARY KEY,
    cell TEXT NOT NULL,
    machine_type TEXT NOT NULL,
    rated_max_kw REAL NOT NULL,
    off_below_kw REAL NOT NULL,
    idle_min_kw REAL NOT NULL,
    idle_max_kw REAL NOT NULL,
    cutting_min_kw REAL NOT NULL,
    cutting_max_kw REAL NOT NULL,
    sort_order INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meter_assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meter_id TEXT NOT NULL,
    machine_id TEXT NOT NULL REFERENCES machines(machine_id),
    valid_from_utc TEXT NOT NULL,
    valid_to_utc TEXT,
    ct_multiplier REAL NOT NULL DEFAULT 1.0 CHECK (ct_multiplier > 0),
    note TEXT,
    created_at TEXT NOT NULL,
    created_by INTEGER REFERENCES users(id)
);
CREATE INDEX IF NOT EXISTS idx_assign_meter ON meter_assignments (meter_id, valid_from_utc, valid_to_utc);
CREATE INDEX IF NOT EXISTS idx_assign_machine ON meter_assignments (machine_id, valid_from_utc, valid_to_utc);

-- Raw telemetry: append-only (unique packet_id). Triggers make UPDATE/DELETE impossible.
CREATE TABLE IF NOT EXISTS raw_packets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    packet_id TEXT NOT NULL UNIQUE,
    meter_id TEXT NOT NULL,
    ts_utc TEXT NOT NULL,
    ts_raw TEXT NOT NULL,
    kw_raw REAL,
    kwh_total_raw REAL,
    status TEXT NOT NULL CHECK (status IN ('ok','fault')),
    is_fault INTEGER NOT NULL DEFAULT 0 CHECK (is_fault IN (0,1)),
    fault_reason TEXT,
    received_at TEXT NOT NULL,
    raw_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_raw_meter_ts ON raw_packets (meter_id, ts_utc);
CREATE INDEX IF NOT EXISTS idx_raw_ts ON raw_packets (ts_utc);

CREATE TRIGGER IF NOT EXISTS raw_packets_no_update
BEFORE UPDATE ON raw_packets
BEGIN
    SELECT RAISE(ABORT, 'raw_packets is append-only: UPDATE is forbidden');
END;

CREATE TRIGGER IF NOT EXISTS raw_packets_no_delete
BEFORE DELETE ON raw_packets
BEGIN
    SELECT RAISE(ABORT, 'raw_packets is append-only: DELETE is forbidden');
END;

-- Audit of every receipt attempt, including duplicates and invalid payloads. Append-only.
CREATE TABLE IF NOT EXISTS ingest_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    packet_id TEXT,
    meter_id TEXT,
    outcome TEXT NOT NULL CHECK (outcome IN ('accepted','fault','duplicate','invalid')),
    detail TEXT,
    out_of_order INTEGER NOT NULL DEFAULT 0,
    received_at TEXT NOT NULL,
    raw_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_ingest_packet ON ingest_log (packet_id);

CREATE TRIGGER IF NOT EXISTS ingest_log_no_update
BEFORE UPDATE ON ingest_log
BEGIN
    SELECT RAISE(ABORT, 'ingest_log is append-only: UPDATE is forbidden');
END;

CREATE TRIGGER IF NOT EXISTS ingest_log_no_delete
BEFORE DELETE ON ingest_log
BEGIN
    SELECT RAISE(ABORT, 'ingest_log is append-only: DELETE is forbidden');
END;

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_key TEXT NOT NULL UNIQUE,
    machine_id TEXT NOT NULL REFERENCES machines(machine_id),
    type TEXT NOT NULL CHECK (type IN ('OVERLOAD','IDLE_LONG','TRIP','METER_FAULT')),
    severity TEXT NOT NULL,
    started_at_utc TEXT NOT NULL,
    ended_at_utc TEXT,
    message TEXT NOT NULL,
    details_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','acknowledged')),
    acknowledged_by INTEGER REFERENCES users(id),
    acknowledged_at TEXT,
    rca_note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alerts_machine ON alerts (machine_id, status);

""" + MANUAL_ADJUSTMENTS_TABLE_SQL + MANUAL_ADJUSTMENTS_TRIGGERS_SQL


# --------------------------------------------------------------------------- connection
def get_conn() -> sqlite3.Connection:
    path = config.db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


RAW_PACKETS_UPDATE_TRIGGER_SQL = """
CREATE TRIGGER IF NOT EXISTS raw_packets_no_update
BEFORE UPDATE ON raw_packets
BEGIN
    SELECT RAISE(ABORT, 'raw_packets is append-only: UPDATE is forbidden');
END;
"""


def _migrate_raw_packets_is_fault(conn: sqlite3.Connection) -> None:
    """Add raw_packets.is_fault to databases created before the column existed and backfill it.

    The append-only UPDATE trigger is briefly dropped for this one schema migration and recreated
    immediately afterwards; no raw reading values are changed, only the derived is_fault flag.
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(raw_packets)").fetchall()}
    if "is_fault" in cols:
        return
    conn.executescript(
        """
        DROP TRIGGER IF EXISTS raw_packets_no_update;
        ALTER TABLE raw_packets ADD COLUMN is_fault INTEGER NOT NULL DEFAULT 0 CHECK (is_fault IN (0,1));
        UPDATE raw_packets SET is_fault = CASE WHEN status = 'fault' THEN 1 ELSE 0 END;
        """
        + RAW_PACKETS_UPDATE_TRIGGER_SQL
    )


def _migrate_manual_adjustments(conn: sqlite3.Connection) -> None:
    """Replace the legacy window-based ledger (machine_id/start/end/kwh_delta) with the
    packet-correction ledger. Any pre-existing legacy rows are preserved in an archive table
    (manual_adjustments_legacy[_N]); they are not deleted."""
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(manual_adjustments)").fetchall()}
    if not cols or "packet_id" in cols:
        return
    legacy = "manual_adjustments_legacy"
    n = 1
    while conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (legacy,)
    ).fetchone():
        n += 1
        legacy = f"manual_adjustments_legacy_{n}"
    conn.executescript(
        f"""
        ALTER TABLE manual_adjustments RENAME TO {legacy};
        DROP TRIGGER IF EXISTS manual_adjustments_no_update;
        DROP TRIGGER IF EXISTS manual_adjustments_no_delete;
        """
        + MANUAL_ADJUSTMENTS_TABLE_SQL
        + MANUAL_ADJUSTMENTS_TRIGGERS_SQL
    )


def init_db(conn: sqlite3.Connection | None = None) -> None:
    """Create schema (idempotent) and seed users, machines and meter assignments."""
    own = conn is None
    if own:
        conn = get_conn()
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        # Migrate the ledger before running the full schema script: on a legacy DB the old
        # manual_adjustments table lacks packet_id, which the new schema's index references.
        _migrate_manual_adjustments(conn)
        conn.executescript(SCHEMA_SQL)
        _migrate_raw_packets_is_fault(conn)
        now = fmt_utc(now_utc())
        with conn:
            existing_users = {
                r["username"] for r in conn.execute("SELECT username FROM users").fetchall()
            }
            for username, display_name, pin, role in SEED_USERS:
                if username not in existing_users:
                    conn.execute(
                        "INSERT INTO users (username, display_name, role, pin_hash, created_at) VALUES (?,?,?,?,?)",
                        (username, display_name, role, hash_pin(pin), now),
                    )

            existing_machines = {
                r["machine_id"] for r in conn.execute("SELECT machine_id FROM machines").fetchall()
            }
            for idx, (cell, mid, mtype, rated, off, imin, imax, cmin, cmax) in enumerate(SEED_MACHINES, 1):
                if mid not in existing_machines:
                    conn.execute(
                        """INSERT INTO machines
                           (machine_id, cell, machine_type, rated_max_kw, off_below_kw, idle_min_kw,
                            idle_max_kw, cutting_min_kw, cutting_max_kw, sort_order)
                           VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (mid, cell, mtype, rated, off, imin, imax, cmin, cmax, idx),
                    )

            count = conn.execute("SELECT COUNT(*) AS c FROM meter_assignments").fetchone()["c"]
            if count == 0:
                for row in seed_assignments():
                    conn.execute(
                        """INSERT INTO meter_assignments
                           (meter_id, machine_id, valid_from_utc, valid_to_utc, ct_multiplier, note, created_at, created_by)
                           VALUES (?,?,?,?,?,?,?,NULL)""",
                        (
                            row["meter_id"],
                            row["machine_id"],
                            row["valid_from_utc"],
                            row["valid_to_utc"],
                            row["ct_multiplier"],
                            row["note"],
                            now,
                        ),
                    )
    finally:
        if own:
            conn.close()


# --------------------------------------------------------------------------- sessions
def create_session(conn: sqlite3.Connection, user_id: int, hours: int) -> str:
    token = secrets.token_urlsafe(32)
    now = now_utc()
    with conn:
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?,?,?,?)",
            (token, user_id, fmt_utc(now), fmt_utc(now + timedelta(hours=hours))),
        )
    return token
