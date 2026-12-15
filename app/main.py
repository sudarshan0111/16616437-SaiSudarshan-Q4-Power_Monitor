"""FastAPI application: routes, RBAC, static SPA. Served on http://localhost:8080."""
from __future__ import annotations

import json
import math
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status as http_status
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config
from .analytics import (
    compute_machines_status,
    compute_quality,
    compute_report,
    list_alerts,
    list_packets,
    load_assignments,
    load_machines,
    resolve_assignment,
    sync_alerts,
)
from .auth import (
    ACK_ROLES,
    MAINT_ROLES,
    _token_from_request,
    check_ingest_key,
    get_current_user,
    require_roles,
    user_public,
)
from .db import create_session, get_conn, init_db, verify_pin
from .ingest import MAX_BATCH, ingest_payloads
from .timeutil import (
    IST,
    SHIFTS,
    SHIFT_WINDOWS,
    TARIFF_HOURS,
    TARIFF_RATES,
    fmt_utc,
    iso_ist,
    iso_week_label,
    now_utc,
    parse_dt,
    parse_local_date,
    parse_stored,
    week_range,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Unit-2 CNC Power & Energy Monitor",
    version="1.0.0",
    description="LAN-only telemetry → trusted alerts, shift/cell energy cost reports and an auditable correction ledger.",
    lifespan=lifespan,
)


# --------------------------------------------------------------------------- request models
class LoginBody(BaseModel):
    username: str
    pin: str | int


class AckBody(BaseModel):
    rca_note: str | None = None


class AdjustmentBody(BaseModel):
    packet_id: str
    adjusted_kw: float | None = None
    adjusted_kwh: float | None = None
    user_id: int | None = None  # optional; must match the authenticated maintenance user
    reason: str


class SwapMeterBody(BaseModel):
    new_meter_id: str
    effective_from: str
    ct_multiplier: float = 1.0
    note: str | None = None


# --------------------------------------------------------------------------- auth
@app.post("/api/login")
def login(body: LoginBody, response: Response):
    username = body.username.strip().lower()
    pin = str(body.pin).strip()
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM users WHERE lower(username) = ?", (username,)).fetchone()
        if row is None or not verify_pin(pin, row["pin_hash"]):
            raise HTTPException(
                status_code=http_status.HTTP_401_UNAUTHORIZED, detail="Invalid username or PIN"
            )
        token = create_session(conn, row["id"], config.session_hours())
        public = user_public(row)
    finally:
        conn.close()
    response.set_cookie(
        "session",
        token,
        httponly=True,
        samesite="lax",
        max_age=config.session_hours() * 3600,
        path="/",
    )
    return {"token": token, "user": public, "expires_in_hours": config.session_hours()}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    token = _token_from_request(request)
    if token:
        conn = get_conn()
        try:
            with conn:
                conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        finally:
            conn.close()
    response.delete_cookie("session", path="/")
    return {"ok": True}


@app.get("/api/me")
def me(user: dict = Depends(get_current_user)):
    return {"user": {k: v for k, v in user.items() if not k.startswith("_")}}


# --------------------------------------------------------------------------- ingest
@app.post("/ingest")
@app.post("/api/ingest", include_in_schema=False)
async def ingest(request: Request, _: None = Depends(check_ingest_key)):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON")
    if isinstance(body, dict):
        items = [body]
    elif isinstance(body, list):
        items = body
    else:
        raise HTTPException(
            status_code=400, detail="Body must be a JSON packet object or an array of packets"
        )
    if len(items) > MAX_BATCH:
        raise HTTPException(status_code=413, detail=f"Batch too large (max {MAX_BATCH} packets)")
    conn = get_conn()
    try:
        return ingest_payloads(conn, items)
    finally:
        conn.close()


@app.post("/api/sample/load")
def load_sample(_: None = Depends(check_ingest_key)):
    path = config.SAMPLE_FEED_PATH
    if not path.exists():
        raise HTTPException(status_code=500, detail="Bundled sample feed not found")
    try:
        items = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Bundled sample feed unreadable: {exc}")
    if not isinstance(items, list):
        raise HTTPException(status_code=500, detail="Bundled sample feed must be a JSON array")
    conn = get_conn()
    try:
        return ingest_payloads(conn, items)
    finally:
        conn.close()


@app.get("/api/health")
def health():
    return {"status": "ok", "time_utc": fmt_utc(now_utc()), "database": str(config.db_path())}


# --------------------------------------------------------------------------- machines / dashboard
@app.get("/api/machines")
def machines(user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        return compute_machines_status(conn)
    finally:
        conn.close()


# --------------------------------------------------------------------------- alerts
@app.get("/api/alerts")
def alerts(
    status_f: str = Query("all", alias="status"),
    machine_id: str | None = None,
    type_f: str | None = Query(None, alias="type"),
    user: dict = Depends(get_current_user),
):
    if status_f not in ("all", "open", "acknowledged"):
        raise HTTPException(status_code=400, detail="status must be all | open | acknowledged")
    conn = get_conn()
    try:
        return {
            "alerts": list_alerts(
                conn,
                status_filter=None if status_f == "all" else status_f,
                machine_id=machine_id,
                type_filter=type_f,
            ),
            "can_ack": user["role"] in ACK_ROLES,
        }
    finally:
        conn.close()


@app.post("/alerts/{alert_id}/ack")
@app.post("/api/alerts/{alert_id}/ack", include_in_schema=False)
def ack_alert(alert_id: int, body: AckBody, user: dict = Depends(require_roles(*ACK_ROLES))):
    note = (body.rca_note or "").strip() or None
    if note and len(note) > 2000:
        raise HTTPException(status_code=400, detail="RCA note too long (max 2000 characters)")
    conn = get_conn()
    try:
        row = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Alert not found")
        if row["status"] == "acknowledged":
            raise HTTPException(status_code=409, detail="Alert already acknowledged; RCA record is final")
        now = fmt_utc(now_utc())
        with conn:
            conn.execute(
                """UPDATE alerts SET status='acknowledged', acknowledged_by=?, acknowledged_at=?,
                   rca_note=?, updated_at=? WHERE id=?""",
                (user["id"], now, note, now, alert_id),
            )
        for item in list_alerts(conn):
            if item["id"] == alert_id:
                return item
        raise HTTPException(status_code=404, detail="Alert not found")
    finally:
        conn.close()


# --------------------------------------------------------------------------- reports
def _report_payload(
    conn,
    date_from: str | None,
    date_to: str | None,
    shift: str | None,
    cell: str | None,
) -> dict:
    """Validate filters and build the full report payload (shared by /api/reports and /reports/shifts)."""
    status_payload = compute_machines_status(conn)
    machines_payload = status_payload["machines"]
    today_ist = now_utc().astimezone(IST).date()
    default_day = (
        date.fromisoformat(status_payload["latest_data_day"])
        if status_payload["latest_data_day"]
        else today_ist
    )
    if not date_from and not date_to:
        frm = to = default_day
    else:
        try:
            frm = parse_local_date(date_from) if date_from else parse_local_date(date_to)
            to = parse_local_date(date_to) if date_to else frm
        except ValueError:
            raise HTTPException(status_code=400, detail="from/to must be dates in YYYY-MM-DD format")
    if frm > to:
        raise HTTPException(status_code=400, detail="'from' must not be after 'to'")
    if (to - frm).days > 366:
        raise HTTPException(status_code=400, detail="Date range too large (max 366 days)")

    shift_f = None
    if shift and shift.strip().lower() not in ("", "all"):
        shift_f = shift.strip().upper()
        if shift_f not in SHIFTS:
            raise HTTPException(status_code=400, detail="shift must be A, B, C or all")

    cell_f = None
    if cell and cell.strip().lower() not in ("", "all"):
        cell_f = cell.strip().upper()
        valid_cells = {m["cell"] for m in machines_payload}
        if cell_f not in valid_cells:
            raise HTTPException(
                status_code=400, detail=f"cell must be one of {sorted(valid_cells)} or all"
            )

    report = compute_report(conn, frm, to, shift_f, cell_f)
    monday, sunday = week_range(frm)
    report["week"] = {
        "label": iso_week_label(frm),
        "monday": monday.isoformat(),
        "sunday": sunday.isoformat(),
        "is_full_week": frm == monday and to == sunday,
    }
    report["generated_at_ist"] = iso_ist(now_utc())
    report["default_day"] = default_day.isoformat()
    return report


@app.get("/api/reports")
def reports(
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
    shift: str | None = Query(None),
    cell: str | None = Query(None),
    user: dict = Depends(get_current_user),
):
    conn = get_conn()
    try:
        return _report_payload(conn, date_from, date_to, shift, cell)
    finally:
        conn.close()


def _shifts_payload(report: dict) -> dict:
    """Shape GET /reports/shifts: per-shift and per-cell total kWh, cost, idle waste (kWh and
    Rs), fault counts and the top 3 energy-wasting machines, with the ToD tariff breakdown.

    Energy and cost are pro-rated across IST shifts A (06:00–14:00), B (14:00–22:00),
    C (22:00–06:00, attributed to its start date) and tariffs Peak/Normal/Off-Peak.
    Corrections from manual_adjustments are already folded into these effective numbers.
    """

    def _row(item: dict, id_key: str) -> dict:
        out = {
            id_key: item[id_key],
            "kwh": item["kwh"],
            "raw_kwh": item["raw_kwh"],
            "adjustment_kwh": item["adjustment_kwh"],
            "cost": item["cost"],
            "raw_cost": item["raw_cost"],
            "adjustment_cost": item["adjustment_cost"],
            "idle_kwh": item["idle_kwh"],
            "idle_cost": item["idle_cost"],
            "idle_waste_kwh": item["idle_kwh"],
            "idle_waste_cost": item["idle_cost"],
            "faults": item["faults"],
            "by_tariff": item["by_tariff"],
            "top_wasters": item["top_wasters"],
        }
        if id_key == "shift":
            out["date"] = item["date"]
            out["label"] = item["label"]
        return out

    totals = dict(report["totals"])
    totals["idle_waste_kwh"] = totals["idle_kwh"]
    totals["idle_waste_cost"] = totals["idle_cost"]
    return {
        "filters": report["filters"],
        "rates": report["rates"],
        "tariffs": {
            "peak": {"label": "Peak", "hours": TARIFF_HOURS["peak"], "rate": TARIFF_RATES["peak"]},
            "normal": {"label": "Normal", "hours": TARIFF_HOURS["normal"], "rate": TARIFF_RATES["normal"]},
            "off_peak": {"label": "Off-Peak", "hours": TARIFF_HOURS["off_peak"], "rate": TARIFF_RATES["off_peak"]},
        },
        "shift_windows": {k: SHIFT_WINDOWS[k] for k in SHIFTS},
        "totals": totals,
        "by_shift": [_row(s, "shift") for s in report["by_shift"]],
        "by_cell": [_row(c, "cell") for c in report["by_cell"]],
        "top_wasters_period": report["top_wasters_period"],
        "week": report["week"],
        "generated_at_ist": report["generated_at_ist"],
        "default_day": report["default_day"],
    }


@app.get("/reports/shifts")
@app.get("/api/reports/shifts", include_in_schema=False)
def reports_shifts(
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
    shift: str | None = Query(None),
    cell: str | None = Query(None),
    user: dict = Depends(get_current_user),
):
    conn = get_conn()
    try:
        report = _report_payload(conn, date_from, date_to, shift, cell)
    finally:
        conn.close()
    return _shifts_payload(report)


# --------------------------------------------------------------------------- data quality / raw log
@app.get("/api/quality")
def quality(user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        return compute_quality(conn)
    finally:
        conn.close()


@app.get("/api/packets")
def packets(
    status_f: str | None = Query(None, alias="status"),
    limit: int = Query(200, ge=1, le=1000),
    user: dict = Depends(get_current_user),
):
    if status_f not in (None, "", "all", "ok", "fault"):
        raise HTTPException(status_code=400, detail="status must be ok | fault | all")
    conn = get_conn()
    try:
        return {
            "packets": list_packets(
                conn, status_filter=status_f if status_f in ("ok", "fault") else None, limit=limit
            )
        }
    finally:
        conn.close()


# --------------------------------------------------------------------------- adjustments ledger
def _adjustment_view(conn, r, assignments: list[dict] | None = None, machines: dict | None = None) -> dict:
    if assignments is None:
        assignments = load_assignments(conn)
    if machines is None:
        machines = load_machines(conn)
    ts = parse_stored(r["ts_utc"])
    a = resolve_assignment(assignments, r["meter_id"], ts)
    mid = a["machine_id"] if a else None
    m = machines.get(mid) if mid else None
    created = parse_stored(r["created_at"])
    return {
        "id": r["id"],
        "packet_id": r["packet_id"],
        "machine_id": mid,
        "cell": m["cell"] if m else None,
        "machine_type": m["machine_type"] if m else None,
        "meter_id": r["meter_id"],
        "ts_utc": r["ts_utc"],
        "ts_ist": iso_ist(ts),
        "raw_kw": r["kw_raw"],
        "raw_kwh_total": r["kwh_total_raw"],
        "raw_is_fault": bool(r["is_fault"]),
        "adjusted_kw": r["adjusted_kw"],
        "adjusted_kwh": r["adjusted_kwh"],
        "reason": r["reason"],
        "user": {
            "id": r["user_id"],
            "username": r["username"],
            "display_name": r["display_name"],
        },
        "created_at_utc": r["created_at"],
        "created_at_ist": iso_ist(created),
    }


_ADJ_SELECT = """SELECT a.*, u.username, u.display_name,
                        r.meter_id, r.ts_utc, r.ts_raw, r.kw_raw, r.kwh_total_raw, r.is_fault
                 FROM manual_adjustments a
                 JOIN users u ON u.id = a.user_id
                 JOIN raw_packets r ON r.packet_id = a.packet_id"""


@app.get("/adjustments")
@app.get("/api/adjustments", include_in_schema=False)
def list_adjustments(user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        assignments = load_assignments(conn)
        machines = load_machines(conn)
        rows = conn.execute(_ADJ_SELECT + " ORDER BY a.id DESC").fetchall()
        items = [_adjustment_view(conn, r, assignments, machines) for r in rows]
        return {"adjustments": items, "count": len(items), "can_adjust": user["role"] in MAINT_ROLES}
    finally:
        conn.close()


@app.post("/adjustments", status_code=201)
@app.post("/api/adjustments", status_code=201, include_in_schema=False)
def add_adjustment(body: AdjustmentBody, user: dict = Depends(require_roles(*MAINT_ROLES))):
    """Record a manual correction against a raw packet (maintenance / it_admin only).

    The raw packet is never modified: (packet_id, adjusted_kw, adjusted_kwh, user_id, reason) is
    appended to manual_adjustments and folded over the raw reading at calculation time in all
    reports, dashboards and alert detection.
    """
    packet_id = (body.packet_id or "").strip()
    reason = (body.reason or "").strip()
    if not packet_id:
        raise HTTPException(status_code=400, detail="packet_id is required")
    if not reason:
        raise HTTPException(status_code=400, detail="reason is required (why the correction was made)")
    if len(reason) > 1000:
        raise HTTPException(status_code=400, detail="reason too long (max 1000 characters)")
    if body.adjusted_kw is None and body.adjusted_kwh is None:
        raise HTTPException(status_code=400, detail="Provide adjusted_kw and/or adjusted_kwh")
    for name, val in (("adjusted_kw", body.adjusted_kw), ("adjusted_kwh", body.adjusted_kwh)):
        if val is not None and (not math.isfinite(val) or val < 0):
            raise HTTPException(status_code=400, detail=f"{name} must be a finite number >= 0")
    if body.user_id is not None and int(body.user_id) != int(user["id"]):
        raise HTTPException(
            status_code=403, detail="user_id must match the authenticated maintenance user"
        )
    conn = get_conn()
    try:
        raw = conn.execute("SELECT * FROM raw_packets WHERE packet_id = ?", (packet_id,)).fetchone()
        if raw is None:
            raise HTTPException(status_code=404, detail=f"Unknown packet_id '{packet_id}'")
        now = fmt_utc(now_utc())
        with conn:
            cur = conn.execute(
                """INSERT INTO manual_adjustments (packet_id, adjusted_kw, adjusted_kwh, user_id, reason, created_at)
                   VALUES (?,?,?,?,?,?)""",
                (
                    packet_id,
                    float(body.adjusted_kw) if body.adjusted_kw is not None else None,
                    float(body.adjusted_kwh) if body.adjusted_kwh is not None else None,
                    user["id"],
                    reason,
                    now,
                ),
            )
            new_id = cur.lastrowid
            assignments = load_assignments(conn)
            a = resolve_assignment(assignments, raw["meter_id"], parse_stored(raw["ts_utc"]))
            alerts_sync = (
                sync_alerts(conn, [a["machine_id"]], commit=False)
                if a is not None
                else {"inserted": 0, "updated": 0, "removed": 0, "candidates": 0}
            )
        row = conn.execute(_ADJ_SELECT + " WHERE a.id = ?", (new_id,)).fetchone()
        view = _adjustment_view(conn, row, assignments)
        view["alerts_sync"] = alerts_sync
        return view
    finally:
        conn.close()


# --------------------------------------------------------------------------- meter assignments
def _assignment_view(r) -> dict:
    vf = parse_stored(r["valid_from_utc"])
    vt = parse_stored(r["valid_to_utc"]) if r["valid_to_utc"] else None
    created = parse_stored(r["created_at"])
    return {
        "id": r["id"],
        "meter_id": r["meter_id"],
        "machine_id": r["machine_id"],
        "cell": r["cell"],
        "machine_type": r["machine_type"],
        "valid_from_utc": r["valid_from_utc"],
        "valid_from_ist": iso_ist(vf),
        "valid_to_utc": r["valid_to_utc"],
        "valid_to_ist": iso_ist(vt),
        "is_open_ended": r["valid_to_utc"] is None,
        "ct_multiplier": r["ct_multiplier"],
        "note": r["note"],
        "created_at_ist": iso_ist(created),
        "created_by": r["created_by_name"],
    }


_ASSIGN_SELECT = """SELECT a.*, m.cell, m.machine_type, u.display_name AS created_by_name
                    FROM meter_assignments a
                    JOIN machines m ON m.machine_id = a.machine_id
                    LEFT JOIN users u ON u.id = a.created_by"""


@app.get("/api/assignments")
def list_assignments(user: dict = Depends(get_current_user)):
    conn = get_conn()
    try:
        rows = conn.execute(
            _ASSIGN_SELECT + " ORDER BY m.sort_order, a.valid_from_utc, a.id"
        ).fetchall()
        return {
            "assignments": [_assignment_view(r) for r in rows],
            "can_edit": user["role"] in MAINT_ROLES,
            "ct_multiplier_note": (
                "Packets are expected to carry primary-side values. ct_multiplier (default 1.0) is stored per "
                "assignment and applied to kW and kWh deltas if a gateway reports secondary-side values. "
                "Odometer deltas are never chained across different assignments."
            ),
        }
    finally:
        conn.close()


@app.post("/api/machines/{machine_id}/swap-meter", status_code=201)
def swap_meter(machine_id: str, body: SwapMeterBody, user: dict = Depends(require_roles(*MAINT_ROLES))):
    conn = get_conn()
    try:
        m = conn.execute("SELECT * FROM machines WHERE machine_id = ?", (machine_id,)).fetchone()
        if m is None:
            raise HTTPException(status_code=404, detail=f"Unknown machine_id '{machine_id}'")
        new_meter = (body.new_meter_id or "").strip()
        if not new_meter or len(new_meter) > 64:
            raise HTTPException(status_code=400, detail="new_meter_id is required")
        try:
            eff = parse_dt(body.effective_from)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not math.isfinite(body.ct_multiplier) or body.ct_multiplier <= 0:
            raise HTTPException(status_code=400, detail="ct_multiplier must be a finite number > 0")
        note = (body.note or "").strip()[:1000] or None
        eff_s = fmt_utc(eff)
        now = fmt_utc(now_utc())

        with conn:
            # Conflict: the new meter already has an assignment for another machine overlapping [eff, inf)
            conflict = conn.execute(
                """SELECT a.*, a.machine_id AS other_machine FROM meter_assignments a
                   WHERE a.meter_id = ? AND a.machine_id != ?
                     AND (a.valid_to_utc IS NULL OR a.valid_to_utc > ?)
                   LIMIT 1""",
                (new_meter, machine_id, eff_s),
            ).fetchone()
            if conflict is not None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Meter {new_meter} is already mapped to {conflict['other_machine']} at/after "
                        f"{iso_ist(eff)} IST. Close that mapping first or choose another effective time."
                    ),
                )

            closed_ids: list[int] = []
            superseded_ids: list[int] = []
            for r in conn.execute(
                "SELECT * FROM meter_assignments WHERE machine_id = ? ORDER BY valid_from_utc, id",
                (machine_id,),
            ).fetchall():
                vf = r["valid_from_utc"]
                vt = r["valid_to_utc"]
                if vt is not None and vt <= eff_s:
                    continue  # ended before the effective time: untouched history
                if vf < eff_s:
                    conn.execute(
                        "UPDATE meter_assignments SET valid_to_utc = ? WHERE id = ?", (eff_s, r["id"])
                    )
                    closed_ids.append(r["id"])
                else:
                    # starts at/after the effective time: superseded by this swap
                    conn.execute("DELETE FROM meter_assignments WHERE id = ?", (r["id"],))
                    superseded_ids.append(r["id"])

            cur = conn.execute(
                """INSERT INTO meter_assignments (meter_id, machine_id, valid_from_utc, valid_to_utc,
                   ct_multiplier, note, created_at, created_by) VALUES (?,?,?,NULL,?,?,?,?)""",
                (new_meter, machine_id, eff_s, float(body.ct_multiplier), note, now, user["id"]),
            )
            new_id = cur.lastrowid
            alerts_sync = sync_alerts(conn, [machine_id], commit=False)
        row = conn.execute(_ASSIGN_SELECT + " WHERE a.id = ?", (new_id,)).fetchone()
        return {
            "assignment": _assignment_view(row),
            "closed_assignment_ids": closed_ids,
            "superseded_assignment_ids": superseded_ids,
            "alerts_sync": alerts_sync,
        }
    finally:
        conn.close()


# --------------------------------------------------------------------------- static SPA
if config.STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(config.STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
def index():
    index_path = config.STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=503, detail="Frontend not built")
    return FileResponse(str(index_path))


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)
