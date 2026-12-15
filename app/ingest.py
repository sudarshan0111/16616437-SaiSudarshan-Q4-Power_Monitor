"""Telemetry ingestion: validation, fault classification, dedup, out-of-order detection, alert sync."""
from __future__ import annotations

import json
import math
import sqlite3

from .analytics import load_assignments, resolve_assignment, sync_alerts
from .timeutil import fmt_utc, now_utc, parse_dt

MAX_BATCH = 5000


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def classify_reading(kw, kwh) -> tuple[str, str | None]:
    """Return ('ok', None) or ('fault', reason). Fault packets are stored but excluded from analytics."""
    if kw is None:
        return "fault", "kw missing/null"
    if not _is_number(kw):
        return "fault", "kw not numeric"
    if kw <= -999:
        return "fault", "kw fault sentinel (-999)"
    if kw < 0:
        return "fault", "kw negative"
    if kwh is None:
        return "fault", "kwh_total missing/null"
    if not _is_number(kwh):
        return "fault", "kwh_total not numeric"
    if kwh < 0:
        return "fault", "kwh_total negative"
    return "ok", None


def _safe_json(item) -> str:
    try:
        return json.dumps(item, ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        return json.dumps(repr(item))


def ingest_payloads(conn: sqlite3.Connection, items: list) -> dict:
    """Ingest a batch of raw JSON values (each normally a dict). Idempotent by packet_id."""
    now_dt = now_utc()
    assignments = load_assignments(conn)
    results: list[dict] = []
    affected: set[str] = set()
    summary = {"received": len(items), "accepted": 0, "fault": 0, "duplicate": 0, "invalid": 0}

    max_ts: dict[str, str] = {}
    for row in conn.execute(
        "SELECT meter_id, MAX(ts_utc) AS max_ts FROM raw_packets GROUP BY meter_id"
    ).fetchall():
        if row["max_ts"]:
            max_ts[row["meter_id"]] = row["max_ts"]

    with conn:
        for idx, item in enumerate(items):
            received_at = fmt_utc(now_dt)
            raw_json = _safe_json(item)

            def invalid(packet_id, meter_id, reason):
                conn.execute(
                    """INSERT INTO ingest_log (packet_id, meter_id, outcome, detail, out_of_order, received_at, raw_json)
                       VALUES (?,?, 'invalid', ?, 0, ?, ?)""",
                    (packet_id, meter_id, reason, received_at, raw_json),
                )
                summary["invalid"] += 1
                results.append(
                    {
                        "index": idx,
                        "packet_id": packet_id,
                        "meter_id": meter_id,
                        "outcome": "invalid",
                        "detail": reason,
                        "out_of_order": False,
                    }
                )

            if not isinstance(item, dict):
                invalid(None, None, "packet is not a JSON object")
                continue

            raw_pid = item.get("packet_id")
            packet_id = None
            if isinstance(raw_pid, str) and raw_pid.strip():
                packet_id = raw_pid.strip()
            elif isinstance(raw_pid, int) and not isinstance(raw_pid, bool):
                packet_id = str(raw_pid)
            if not packet_id or len(packet_id) > 128:
                invalid(None, None, "packet_id missing or invalid")
                continue

            raw_mid = item.get("meter_id")
            meter_id = raw_mid.strip() if isinstance(raw_mid, str) and raw_mid.strip() else None
            if not meter_id or len(meter_id) > 64:
                invalid(packet_id, None, "meter_id missing or invalid")
                continue

            raw_ts = item.get("ts")
            try:
                ts_dt = parse_dt(raw_ts)
            except ValueError as exc:
                invalid(packet_id, meter_id, f"ts invalid: {exc}")
                continue
            ts_utc = fmt_utc(ts_dt)

            kw = item.get("kw")
            kwh = item.get("kwh_total")
            status, reason = classify_reading(kw, kwh)

            existing = conn.execute(
                "SELECT raw_json FROM raw_packets WHERE packet_id = ?", (packet_id,)
            ).fetchone()
            if existing is not None:
                detail = (
                    "identical payload"
                    if existing["raw_json"] == raw_json
                    else "payload mismatch - first accepted copy kept"
                )
                conn.execute(
                    """INSERT INTO ingest_log (packet_id, meter_id, outcome, detail, out_of_order, received_at, raw_json)
                       VALUES (?,?, 'duplicate', ?, 0, ?, ?)""",
                    (packet_id, meter_id, detail, received_at, raw_json),
                )
                summary["duplicate"] += 1
                results.append(
                    {
                        "index": idx,
                        "packet_id": packet_id,
                        "meter_id": meter_id,
                        "outcome": "duplicate",
                        "detail": detail,
                        "out_of_order": False,
                    }
                )
                continue

            out_of_order = meter_id in max_ts and max_ts[meter_id] > ts_utc
            try:
                conn.execute(
                    """INSERT INTO raw_packets (packet_id, meter_id, ts_utc, ts_raw, kw_raw, kwh_total_raw,
                       status, is_fault, fault_reason, received_at, raw_json)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        packet_id,
                        meter_id,
                        ts_utc,
                        str(raw_ts),
                        float(kw) if _is_number(kw) else None,
                        float(kwh) if _is_number(kwh) else None,
                        status,
                        1 if status == "fault" else 0,
                        reason,
                        received_at,
                        raw_json,
                    ),
                )
            except sqlite3.IntegrityError:
                # concurrent duplicate insert: treat as duplicate receipt
                conn.execute(
                    """INSERT INTO ingest_log (packet_id, meter_id, outcome, detail, out_of_order, received_at, raw_json)
                       VALUES (?,?, 'duplicate', 'concurrent duplicate - first accepted copy kept', 0, ?, ?)""",
                    (packet_id, meter_id, received_at, raw_json),
                )
                summary["duplicate"] += 1
                results.append(
                    {
                        "index": idx,
                        "packet_id": packet_id,
                        "meter_id": meter_id,
                        "outcome": "duplicate",
                        "detail": "concurrent duplicate - first accepted copy kept",
                        "out_of_order": False,
                    }
                )
                continue

            # kw/kwh stored as NULL when non-numeric; preserve raw reason
            outcome = "accepted" if status == "ok" else "fault"
            conn.execute(
                """INSERT INTO ingest_log (packet_id, meter_id, outcome, detail, out_of_order, received_at, raw_json)
                   VALUES (?,?,?,?,?,?,?)""",
                (packet_id, meter_id, outcome, reason, int(out_of_order), received_at, raw_json),
            )
            if meter_id not in max_ts or ts_utc > max_ts[meter_id]:
                max_ts[meter_id] = ts_utc
            summary[outcome] += 1
            results.append(
                {
                    "index": idx,
                    "packet_id": packet_id,
                    "meter_id": meter_id,
                    "outcome": outcome,
                    "detail": reason,
                    "out_of_order": bool(out_of_order),
                }
            )
            a = resolve_assignment(assignments, meter_id, ts_dt)
            if a is not None:
                affected.add(a["machine_id"])

        alerts_sync = sync_alerts(conn, affected, commit=False) if affected else {
            "inserted": 0,
            "updated": 0,
            "removed": 0,
            "candidates": 0,
        }

    return {"summary": summary, "alerts_sync": alerts_sync, "results": results}
