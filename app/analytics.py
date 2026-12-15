"""Derived analytics: energy intervals, ToD/shift allocation, idle waste, alerts, quality.

This module is the single source of truth for every number the system reports. It reads only
the append-only raw packets, the time-bounded meter assignments and the adjustments ledger.
"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime

from . import config
from .timeutil import (
    IST,
    SHIFT_LABELS,
    TARIFFS,
    TARIFF_LABELS,
    TARIFF_RATES,
    fmt_utc,
    iso_ist,
    now_utc,
    parse_stored,
    shift_at,
    split_interval,
    _next_boundary_utc,
)

STATE_ORDER = ("cutting", "idle", "off", "unknown")


def r4(x: float) -> float:
    x = round(float(x), 4)
    return 0.0 if x == 0 else x


def _msg_ts(dt: datetime) -> str:
    """Human-friendly IST timestamp for alert messages, e.g. '2026-11-10 09:45 IST'."""
    return dt.astimezone(IST).strftime("%Y-%m-%d %H:%M IST")


# --------------------------------------------------------------------------- loading / mapping
@dataclass(frozen=True)
class Reading:
    """A raw packet with meter→machine mapping and (optionally) maintenance corrections folded in.

    ``kw_raw`` / ``kwh_raw`` / ``raw_is_fault`` are always the immutable values stored in
    ``raw_packets``. ``adj_kw`` / ``adj_kwh`` are the effective ledger overrides (None when no
    correction applies). ``kw`` / ``kwh`` are the effective values after overrides and
    ``ct_multiplier``; ``status`` is the effective validity used by all analytics.
    """

    packet_id: str
    meter_id: str
    machine_id: str | None
    assignment_id: int | None
    ts: datetime  # aware UTC
    kw_raw: float | None
    kwh_raw: float | None
    raw_is_fault: int
    status: str  # effective 'ok' | 'fault' (raw fault packets become ok only with both corrections)
    fault_reason: str | None
    ct_multiplier: float = 1.0
    ts_raw: str = ""
    raw_json: str = ""
    received_at: str = ""
    is_fault: int = 0  # mirrors raw_packets.is_fault (raw flag, kept for display/fault counts)
    adj_kw: float | None = None
    adj_kwh: float | None = None
    has_adjustment: bool = False

    @property
    def eff_kw_raw(self) -> float | None:
        return self.adj_kw if self.adj_kw is not None else self.kw_raw

    @property
    def eff_kwh_raw(self) -> float | None:
        return self.adj_kwh if self.adj_kwh is not None else self.kwh_raw

    @property
    def kw(self) -> float | None:
        v = self.eff_kw_raw
        return None if v is None else v * self.ct_multiplier

    @property
    def kwh(self) -> float | None:
        v = self.eff_kwh_raw
        return None if v is None else v * self.ct_multiplier


def load_machines(conn) -> dict[str, dict]:
    rows = conn.execute("SELECT * FROM machines ORDER BY sort_order, machine_id").fetchall()
    return {r["machine_id"]: dict(r) for r in rows}


def load_assignments(conn) -> list[dict]:
    rows = conn.execute("SELECT * FROM meter_assignments ORDER BY valid_from_utc, id").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["valid_from"] = parse_stored(r["valid_from_utc"])
        d["valid_to"] = parse_stored(r["valid_to_utc"]) if r["valid_to_utc"] else None
        out.append(d)
    return out


def resolve_assignment(assignments: list[dict], meter_id: str, ts: datetime) -> dict | None:
    """Half-open [valid_from, valid_to) lookup; boundary timestamps belong to the new mapping."""
    for a in assignments:
        if a["meter_id"] != meter_id:
            continue
        if a["valid_from"] <= ts and (a["valid_to"] is None or ts < a["valid_to"]):
            return a
    return None


def load_adjustment_overrides(conn) -> dict[str, dict]:
    """Effective packet-level corrections from the append-only ledger.

    Rows are folded in insertion order; for each packet the latest non-null ``adjusted_kw`` and
    the latest non-null ``adjusted_kwh`` are the effective overrides.
    """
    overrides: dict[str, dict] = {}
    try:
        rows = conn.execute(
            "SELECT packet_id, adjusted_kw, adjusted_kwh FROM manual_adjustments ORDER BY id"
        ).fetchall()
    except Exception:
        return overrides
    for row in rows:
        o = overrides.setdefault(row["packet_id"], {"kw": None, "kwh": None})
        if row["adjusted_kw"] is not None:
            o["kw"] = float(row["adjusted_kw"])
        if row["adjusted_kwh"] is not None:
            o["kwh"] = float(row["adjusted_kwh"])
    return overrides


def load_readings(
    conn, assignments: list[dict] | None = None, apply_adjustments: bool = True
) -> list[Reading]:
    if assignments is None:
        assignments = load_assignments(conn)
    overrides = load_adjustment_overrides(conn) if apply_adjustments else {}
    rows = conn.execute("SELECT * FROM raw_packets ORDER BY ts_utc, packet_id").fetchall()
    readings: list[Reading] = []
    for r in rows:
        ts = parse_stored(r["ts_utc"])
        a = resolve_assignment(assignments, r["meter_id"], ts)
        row_keys = r.keys()
        is_fault = int(r["is_fault"]) if "is_fault" in row_keys and r["is_fault"] is not None else (1 if r["status"] == "fault" else 0)
        adj = overrides.get(r["packet_id"], {})
        adj_kw = adj.get("kw")
        adj_kwh = adj.get("kwh")
        # A raw fault packet enters the energy math only when maintenance supplies BOTH a
        # corrected kW and a corrected kwh_total. Valid packets stay valid when corrected.
        eff_ok = (is_fault == 0) or (adj_kw is not None and adj_kwh is not None)
        readings.append(
            Reading(
                packet_id=r["packet_id"],
                meter_id=r["meter_id"],
                machine_id=a["machine_id"] if a else None,
                assignment_id=a["id"] if a else None,
                ts=ts,
                kw_raw=r["kw_raw"],
                kwh_raw=r["kwh_total_raw"],
                raw_is_fault=is_fault,
                status="ok" if eff_ok else "fault",
                fault_reason=r["fault_reason"],
                ct_multiplier=a["ct_multiplier"] if a else 1.0,
                ts_raw=r["ts_raw"],
                raw_json=r["raw_json"],
                received_at=r["received_at"],
                is_fault=is_fault,
                adj_kw=adj_kw,
                adj_kwh=adj_kwh,
                has_adjustment=adj_kw is not None or adj_kwh is not None,
            )
        )
    return readings


def machine_state(kw: float | None, machine: dict) -> str:
    if kw is None:
        return "unknown"
    if kw < machine["off_below_kw"]:
        return "off"
    if kw <= machine["idle_max_kw"]:
        return "idle"
    return "cutting"


# --------------------------------------------------------------------------- allocation
def _allocate(delta_kwh: float, t1: datetime, t2: datetime) -> list[dict]:
    """Allocate signed energy over [t1, t2) pro-rata to time across tariff/shift boundaries.

    A zero-duration interval (t2 <= t1) is attributed as a point to the bucket of t1.
    """
    if t2 <= t1:
        local = t1.astimezone(IST)
        shift_date, shift = shift_at(local)
        tariff = _tariff(local)
        return [
            {
                "start": t1,
                "end": t1,
                "duration_s": 0.0,
                "tariff": tariff,
                "shift_date": shift_date.isoformat(),
                "shift": shift,
                "kwh": delta_kwh,
                "cost": delta_kwh * TARIFF_RATES[tariff],
            }
        ]
    segs = split_interval(t1, t2)
    total = (t2 - t1).total_seconds()
    for s in segs:
        kwh = delta_kwh * s["duration_s"] / total
        s["kwh"] = kwh
        s["cost"] = kwh * TARIFF_RATES[s["tariff"]]
    return segs


def _tariff(local_dt: datetime) -> str:
    from .timeutil import tariff_at

    return tariff_at(local_dt)


def interval_delta(p1: Reading, p2: Reading) -> tuple[float, bool]:
    """Odometer delta between consecutive valid readings of the same assignment.

    Returns (delta_kwh, reset_detected). On reset (counter dropped, e.g. breaker trip set it
    back to 0) the delta is the new counter value, never a negative number.
    """
    k1, k2 = p1.kwh, p2.kwh
    assert k1 is not None and k2 is not None
    if k2 < k1:
        return max(k2, 0.0), True
    return max(k2 - k1, 0.0), False


# --------------------------------------------------------------------------- report engine
def _new_fact() -> dict:
    return {"kwh": 0.0, "idle_kwh": 0.0}


def _new_acc() -> dict:
    return {
        "kwh": 0.0,
        "idle_kwh": 0.0,
        "cost": 0.0,
        "idle_cost": 0.0,
        "by_tariff": {t: {"kwh": 0.0, "cost": 0.0} for t in TARIFFS},
    }


def _add_fact(acc: dict, tariff: str, kwh: float, idle_kwh: float) -> None:
    rate = TARIFF_RATES[tariff]
    cost = kwh * rate
    idle_cost = idle_kwh * rate
    acc["kwh"] += kwh
    acc["idle_kwh"] += idle_kwh
    acc["cost"] += cost
    acc["idle_cost"] += idle_cost
    tt = acc["by_tariff"][tariff]
    tt["kwh"] += kwh
    tt["cost"] += cost


def _finish_pair(eff: dict, raw: dict) -> dict:
    """Primary numbers are the effective (corrected) values; raw_* shows what meters reported
    and adjustment_* is the net effect of the manual_adjustments ledger on that bucket."""
    return {
        "kwh": r4(eff["kwh"]),
        "raw_kwh": r4(raw["kwh"]),
        "adjustment_kwh": r4(eff["kwh"] - raw["kwh"]),
        "cost": r4(eff["cost"]),
        "raw_cost": r4(raw["cost"]),
        "adjustment_cost": r4(eff["cost"] - raw["cost"]),
        "idle_kwh": r4(eff["idle_kwh"]),
        "idle_cost": r4(eff["idle_cost"]),
        "raw_idle_kwh": r4(raw["idle_kwh"]),
        "raw_idle_cost": r4(raw["idle_cost"]),
        "by_tariff": {
            t: {"kwh": r4(eff["by_tariff"][t]["kwh"]), "cost": r4(eff["by_tariff"][t]["cost"])}
            for t in TARIFFS
        },
    }


def _build_facts(readings: list[Reading], machines: dict) -> dict[tuple, dict]:
    """Bucket energy per (shift_date, shift, tariff, machine_id) for a set of readings.

    Readings are grouped per (machine, meter assignment) and sorted chronologically by event
    time (never arrival order). Each interval's energy is the effective odometer delta (reset
    handling included) allocated pro-rata across tariff and shift boundaries. Idle waste is the
    energy of intervals whose two bracketing valid readings are both Idle.
    """
    facts: dict[tuple, dict] = defaultdict(_new_fact)
    by_assignment: dict[tuple, list[Reading]] = defaultdict(list)
    for r in readings:
        if r.status == "ok" and r.machine_id is not None and r.kw is not None and r.kwh is not None:
            by_assignment[(r.machine_id, r.assignment_id)].append(r)

    for (mid, _aid), plist in by_assignment.items():
        plist.sort(key=lambda r: (r.ts, r.packet_id))
        m = machines[mid]
        for p1, p2 in zip(plist, plist[1:]):
            delta, _reset = interval_delta(p1, p2)
            if delta == 0 and p2.ts == p1.ts:
                continue
            both_idle = machine_state(p1.kw, m) == "idle" and machine_state(p2.kw, m) == "idle"
            for seg in _allocate(delta, p1.ts, p2.ts):
                key = (seg["shift_date"], seg["shift"], seg["tariff"], mid)
                facts[key]["kwh"] += seg["kwh"]
                if both_idle:
                    facts[key]["idle_kwh"] += seg["kwh"]
    return facts


def _top_wasters(machine_accs: dict[str, dict], machines: dict, n: int = 3) -> list[dict]:
    rows = []
    for mid, acc in machine_accs.items():
        if acc["idle_kwh"] > 1e-9:
            m = machines[mid]
            rows.append(
                {
                    "machine_id": mid,
                    "machine_type": m["machine_type"],
                    "cell": m["cell"],
                    "idle_kwh": r4(acc["idle_kwh"]),
                    "idle_cost": r4(acc["idle_cost"]),
                    "kwh": r4(acc["kwh"]),
                    "cost": r4(acc["cost"]),
                }
            )
    rows.sort(key=lambda x: (-x["idle_cost"], -x["idle_kwh"], x["machine_id"]))
    rows = rows[:n]
    for i, row in enumerate(rows, 1):
        row["rank"] = i
    return rows


def compute_report(
    conn,
    date_from: date,
    date_to: date,
    shift_filter: str | None = None,
    cell_filter: str | None = None,
) -> dict:
    machines = load_machines(conn)
    assignments = load_assignments(conn)

    # Raw readings = exactly what the meters reported. Effective readings = raw packets with the
    # append-only manual_adjustments ledger folded over them. Every primary report number comes
    # from the effective set; raw_* / adjustment_* decompose the effect of corrections.
    raw_readings = load_readings(conn, assignments, apply_adjustments=False)
    eff_readings = load_readings(conn, assignments, apply_adjustments=True)
    raw_facts = _build_facts(raw_readings, machines)
    eff_facts = _build_facts(eff_readings, machines)

    # Fault counts always reflect raw fault packets (data-quality truth), mapped at packet time.
    fault_facts: dict[tuple, int] = defaultdict(int)
    for r in raw_readings:
        if r.raw_is_fault and r.machine_id is not None:
            sd, sh = shift_at(r.ts)
            fault_facts[(sd.isoformat(), sh, r.machine_id)] += 1

    allowed = {mid for mid, m in machines.items() if cell_filter is None or m["cell"] == cell_filter}
    frm_s, to_s = date_from.isoformat(), date_to.isoformat()

    def _accumulate(facts: dict[tuple, dict]) -> dict:
        d = {
            "period": _new_acc(),
            "shift": defaultdict(_new_acc),
            "shift_machine": defaultdict(lambda: defaultdict(_new_acc)),
            "cell": defaultdict(_new_acc),
            "cell_machine": defaultdict(lambda: defaultdict(_new_acc)),
            "machine": defaultdict(_new_acc),
        }
        for (sd, sh, tariff, mid), f in facts.items():
            if not (frm_s <= sd <= to_s) or mid not in allowed:
                continue
            if shift_filter and sh != shift_filter:
                continue
            cell = machines[mid]["cell"]
            kwh, idle = f["kwh"], f["idle_kwh"]
            _add_fact(d["period"], tariff, kwh, idle)
            _add_fact(d["shift"][(sd, sh)], tariff, kwh, idle)
            _add_fact(d["shift_machine"][(sd, sh)][mid], tariff, kwh, idle)
            _add_fact(d["cell"][cell], tariff, kwh, idle)
            _add_fact(d["cell_machine"][cell][mid], tariff, kwh, idle)
            _add_fact(d["machine"][mid], tariff, kwh, idle)
        return d

    raw_d = _accumulate(raw_facts)
    eff_d = _accumulate(eff_facts)

    shift_faults: dict[tuple, int] = defaultdict(int)
    cell_faults: dict[str, int] = defaultdict(int)
    machine_faults: dict[str, int] = defaultdict(int)
    period_faults = 0
    for (sd, sh, mid), cnt in fault_facts.items():
        if not (frm_s <= sd <= to_s) or mid not in allowed:
            continue
        if shift_filter and sh != shift_filter:
            continue
        period_faults += cnt
        shift_faults[(sd, sh)] += cnt
        cell_faults[machines[mid]["cell"]] += cnt
        machine_faults[mid] += cnt

    # ---- by_shift (union of raw/effective buckets, chronological)
    by_shift = []
    shift_keys = sorted(set(eff_d["shift"].keys()) | set(raw_d["shift"].keys()))
    for sd, sh in shift_keys:
        finished = _finish_pair(eff_d["shift"][(sd, sh)], raw_d["shift"][(sd, sh)])
        finished.update(
            {
                "date": sd,
                "shift": sh,
                "label": SHIFT_LABELS[sh],
                "faults": shift_faults.get((sd, sh), 0),
                "top_wasters": _top_wasters(eff_d["shift_machine"][(sd, sh)], machines, 3),
            }
        )
        by_shift.append(finished)

    # ---- by_cell (always includes each cell in the filter, zero values included)
    cells = sorted({m["cell"] for m in machines.values()})
    if cell_filter:
        cells = [c for c in cells if c == cell_filter]
    by_cell = []
    for c in cells:
        finished = _finish_pair(eff_d["cell"].get(c, _new_acc()), raw_d["cell"].get(c, _new_acc()))
        finished.update(
            {
                "cell": c,
                "faults": cell_faults.get(c, 0),
                "top_wasters": _top_wasters(eff_d["cell_machine"].get(c, {}), machines, 3),
            }
        )
        by_cell.append(finished)

    # ---- by_machine (all machines matching filter, busiest first)
    by_machine = []
    for mid, m in machines.items():
        if mid not in allowed:
            continue
        finished = _finish_pair(
            eff_d["machine"].get(mid, _new_acc()), raw_d["machine"].get(mid, _new_acc())
        )
        finished.update(
            {
                "machine_id": mid,
                "machine_type": m["machine_type"],
                "cell": m["cell"],
                "rated_max_kw": m["rated_max_kw"],
                "faults": machine_faults.get(mid, 0),
            }
        )
        by_machine.append(finished)
    by_machine.sort(key=lambda x: (-x["kwh"], x["machine_id"]))

    totals = _finish_pair(eff_d["period"], raw_d["period"])
    totals["faults"] = period_faults
    totals["machines_in_filter"] = len(allowed)

    return {
        "filters": {
            "from": frm_s,
            "to": to_s,
            "shift": shift_filter,
            "cell": cell_filter,
        },
        "rates": TARIFF_RATES,
        "tariff_labels": TARIFF_LABELS,
        "totals": totals,
        "by_shift": by_shift,
        "by_cell": by_cell,
        "by_machine": by_machine,
        "top_wasters_period": _top_wasters(eff_d["machine"], machines, 3),
    }


# --------------------------------------------------------------------------- alerts
def _overload_candidates(mid: str, m: dict, valid: list[Reading]) -> list[dict]:
    sustain = config.overload_sustain_seconds()
    rated = m["rated_max_kw"]
    out: list[dict] = []
    runs: list[list[Reading]] = []
    cur: list[Reading] = []
    for r in valid:
        if r.kw is not None and r.kw > rated:
            cur.append(r)
        else:
            if cur:
                runs.append(cur)
                cur = []
    if cur:
        runs.append(cur)
    for run in runs:
        span = (run[-1].ts - run[0].ts).total_seconds()
        # Sustained means STRICTLY longer than the threshold (default 10 s): an 8 s startup spike,
        # or a run whose first and last over-rated readings are exactly 10 s apart, never alerts.
        if len(run) < 2 or span <= sustain + 1e-9:
            continue
        max_kw = max(r.kw for r in run)
        first, last = run[0], run[-1]
        severity = "critical" if max_kw >= 1.25 * rated else "high"
        out.append(
            {
                "alert_key": f"OVERLOAD:{mid}:{first.packet_id}",
                "machine_id": mid,
                "type": "OVERLOAD",
                "severity": severity,
                "started_at_utc": fmt_utc(first.ts),
                "ended_at_utc": fmt_utc(last.ts),
                "message": (
                    f"{mid} sustained overload: peak {max_kw:.2f} kW vs {rated:.2f} kW rated, "
                    f"above rated for {span:.0f} s across {len(run)} readings "
                    f"({_msg_ts(first.ts)} to {_msg_ts(last.ts)})."
                ),
                "details": {
                    "machine_id": mid,
                    "meter_id": first.meter_id,
                    "max_kw": round(max_kw, 2),
                    "rated_max_kw": rated,
                    "samples": len(run),
                    "observed_span_seconds": round(span, 1),
                    "sustain_threshold_seconds": sustain,
                    "first_packet_id": first.packet_id,
                    "last_packet_id": last.packet_id,
                    "packet_ids": [r.packet_id for r in run],
                },
            }
        )
    return out


def _idle_candidates(mid: str, m: dict, valid: list[Reading]) -> list[dict]:
    threshold_s = config.idle_alert_minutes() * 60.0
    out: list[dict] = []
    runs: list[list[Reading]] = []
    cur: list[Reading] = []
    for r in valid:
        if machine_state(r.kw, m) == "idle":
            cur.append(r)
        else:
            if cur:
                runs.append(cur)
                cur = []
    if cur:
        runs.append(cur)
    for run in runs:
        span = (run[-1].ts - run[0].ts).total_seconds()
        if span <= threshold_s + 1e-9:
            continue
        idle_kwh = 0.0
        idle_cost = 0.0
        for p1, p2 in zip(run, run[1:]):
            if p1.assignment_id != p2.assignment_id:
                continue  # never chain odometer across different meters / assignments
            delta, _reset = interval_delta(p1, p2)
            if delta <= 0:
                continue
            for seg in _allocate(delta, p1.ts, p2.ts):
                idle_kwh += seg["kwh"]
                idle_cost += seg["cost"]
        first, last = run[0], run[-1]
        meter_ids = sorted({r.meter_id for r in run})
        out.append(
            {
                "alert_key": f"IDLE_LONG:{mid}:{first.packet_id}",
                "machine_id": mid,
                "type": "IDLE_LONG",
                "severity": "medium",
                "started_at_utc": fmt_utc(first.ts),
                "ended_at_utc": fmt_utc(last.ts),
                "message": (
                    f"{mid} idle for {span / 60.0:.1f} min ({_msg_ts(first.ts)} to {_msg_ts(last.ts)}) "
                    f"with spindle/coolant powered on; estimated idle waste {idle_kwh:.3f} kWh / Rs {idle_cost:.2f}."
                ),
                "details": {
                    "machine_id": mid,
                    "meter_ids": meter_ids,
                    "idle_minutes": round(span / 60.0, 2),
                    "idle_kwh": round(idle_kwh, 4),
                    "idle_cost": round(idle_cost, 4),
                    "samples": len(run),
                    "first_packet_id": first.packet_id,
                    "last_packet_id": last.packet_id,
                    "packet_ids": [r.packet_id for r in run],
                },
            }
        )
    return out


def _trip_candidates(mid: str, valid: list[Reading]) -> list[dict]:
    out: list[dict] = []
    by_assignment: dict[int | None, list[Reading]] = defaultdict(list)
    for r in valid:
        by_assignment[r.assignment_id].append(r)
    for plist in by_assignment.values():
        plist.sort(key=lambda r: (r.ts, r.packet_id))
        for p1, p2 in zip(plist, plist[1:]):
            k1, k2 = p1.kwh, p2.kwh
            if k1 is None or k2 is None:
                continue
            if k2 < k1:
                out.append(
                    {
                        "alert_key": f"TRIP:{mid}:{p2.packet_id}",
                        "machine_id": mid,
                        "type": "TRIP",
                        "severity": "high",
                        "started_at_utc": fmt_utc(p2.ts),
                        "ended_at_utc": fmt_utc(p2.ts),
                        "message": (
                            f"Possible breaker trip on {mid} ({p2.meter_id}): kwh_total dropped from "
                            f"{k1:.2f} to {k2:.2f} between {_msg_ts(p1.ts)} and {_msg_ts(p2.ts)}; "
                            f"odometer restarted from 0, interval energy {k2:.2f} kWh."
                        ),
                        "details": {
                            "machine_id": mid,
                            "meter_id": p2.meter_id,
                            "prev_kwh_total": round(k1, 4),
                            "curr_kwh_total": round(k2, 4),
                            "prev_packet_id": p1.packet_id,
                            "curr_packet_id": p2.packet_id,
                            "interval_kwh": round(k2, 4),
                        },
                    }
                )
    return out


def _fault_candidates(mid: str, m: dict, rs: list[Reading]) -> list[dict]:
    out: list[dict] = []
    last_valid: Reading | None = None
    i = 0
    n = len(rs)
    while i < n:
        r = rs[i]
        if r.status == "ok":
            last_valid = r
            i += 1
            continue
        run = []
        while i < n and rs[i].status == "fault":
            run.append(rs[i])
            i += 1
        first, last = run[0], run[-1]
        meter_ids = sorted({r.meter_id for r in run})
        last_valid_info = None
        if last_valid is not None:
            last_valid_info = {
                "packet_id": last_valid.packet_id,
                "meter_id": last_valid.meter_id,
                "ts_ist": iso_ist(last_valid.ts),
                "kw": round(last_valid.kw, 3) if last_valid.kw is not None else None,
                "state": machine_state(last_valid.kw, m),
            }
        raw_desc = ", ".join(
            f"{r.packet_id}: kw={r.kw_raw if r.kw_raw is not None else 'null'}, "
            f"kwh_total={r.kwh_raw if r.kwh_raw is not None else 'null'}"
            for r in run[:3]
        )
        if len(run) > 3:
            raw_desc += f", +{len(run) - 3} more"
        msg = (
            f"Meter fault on {mid} ({', '.join(meter_ids)}), {len(run)} packet(s) starting "
            f"{_msg_ts(first.ts)}: {raw_desc}. Raw packet retained; excluded from energy/cost reports."
        )
        if last_valid_info and last_valid is not None:
            msg += (
                f" Last known state: {last_valid_info['state']} at {_msg_ts(last_valid.ts)} "
                f"({last_valid_info['packet_id']})."
            )
        out.append(
            {
                "alert_key": f"METER_FAULT:{mid}:{first.packet_id}",
                "machine_id": mid,
                "type": "METER_FAULT",
                "severity": "medium",
                "started_at_utc": fmt_utc(first.ts),
                "ended_at_utc": fmt_utc(last.ts),
                "message": msg,
                "details": {
                    "machine_id": mid,
                    "meter_ids": meter_ids,
                    "fault_count": len(run),
                    "packets": [
                        {
                            "packet_id": r.packet_id,
                            "meter_id": r.meter_id,
                            "ts_ist": iso_ist(r.ts),
                            "kw_raw": r.kw_raw,
                            "kwh_total_raw": r.kwh_raw,
                            "fault_reason": r.fault_reason,
                        }
                        for r in run
                    ],
                    "last_known_valid": last_valid_info,
                },
            }
        )
    return out


def compute_alert_candidates(
    conn,
    machine_ids: set[str] | None = None,
    machines: dict | None = None,
    assignments: list[dict] | None = None,
) -> list[dict]:
    machines = machines or load_machines(conn)
    assignments = assignments if assignments is not None else load_assignments(conn)
    readings = load_readings(conn, assignments)
    by_machine: dict[str, list[Reading]] = defaultdict(list)
    for r in readings:
        if r.machine_id is not None:
            by_machine[r.machine_id].append(r)  # already sorted by ts_utc, packet_id

    candidates: list[dict] = []
    for mid, m in machines.items():
        if machine_ids is not None and mid not in machine_ids:
            continue
        rs = by_machine.get(mid, [])
        valid = [r for r in rs if r.status == "ok" and r.kw is not None]
        candidates.extend(_overload_candidates(mid, m, valid))
        candidates.extend(_idle_candidates(mid, m, valid))
        candidates.extend(_trip_candidates(mid, valid))
        candidates.extend(_fault_candidates(mid, m, rs))
    return candidates


def sync_alerts(conn, machine_ids: list[str] | set[str] | None = None, commit: bool = True) -> dict:
    """Recompute alert candidates and upsert them, preserving acknowledgement + RCA fields."""
    machines = load_machines(conn)
    assignments = load_assignments(conn)
    scope = set(machines.keys()) if machine_ids is None else (set(machine_ids) & set(machines.keys()))
    candidates = compute_alert_candidates(conn, machine_ids=scope, machines=machines, assignments=assignments)
    now = fmt_utc(now_utc())
    by_machine: dict[str, list[dict]] = defaultdict(list)
    for c in candidates:
        by_machine[c["machine_id"]].append(c)

    inserted = updated = removed = 0

    def _apply():
        nonlocal inserted, updated, removed
        for mid in scope:
            existing = {
                row["alert_key"]: row
                for row in conn.execute("SELECT * FROM alerts WHERE machine_id = ?", (mid,)).fetchall()
            }
            cand_keys = set()
            for c in by_machine.get(mid, []):
                key = c["alert_key"]
                cand_keys.add(key)
                details_json = json.dumps(c["details"], ensure_ascii=False, sort_keys=True)
                if key in existing:
                    conn.execute(
                        """UPDATE alerts SET type=?, severity=?, started_at_utc=?, ended_at_utc=?,
                           message=?, details_json=?, updated_at=? WHERE alert_key=?""",
                        (
                            c["type"],
                            c["severity"],
                            c["started_at_utc"],
                            c["ended_at_utc"],
                            c["message"],
                            details_json,
                            now,
                            key,
                        ),
                    )
                    updated += 1
                else:
                    conn.execute(
                        """INSERT INTO alerts (alert_key, machine_id, type, severity, started_at_utc,
                           ended_at_utc, message, details_json, status, created_at, updated_at)
                           VALUES (?,?,?,?,?,?,?,?, 'open', ?, ?)""",
                        (
                            key,
                            mid,
                            c["type"],
                            c["severity"],
                            c["started_at_utc"],
                            c["ended_at_utc"],
                            c["message"],
                            details_json,
                            now,
                            now,
                        ),
                    )
                    inserted += 1
            # Remove only stale, unacknowledged alerts. Acknowledged alerts stay as audit record.
            for key, row in existing.items():
                if row["status"] == "open" and key not in cand_keys:
                    conn.execute("DELETE FROM alerts WHERE alert_key = ?", (key,))
                    removed += 1

    if commit:
        with conn:
            _apply()
    else:
        _apply()
    return {"inserted": inserted, "updated": updated, "removed": removed, "candidates": len(candidates)}


def list_alerts(conn, status_filter: str | None = None, machine_id: str | None = None, type_filter: str | None = None) -> list[dict]:
    machines = load_machines(conn)
    sql = """SELECT a.*, u.username AS ack_username, u.display_name AS ack_display_name
             FROM alerts a LEFT JOIN users u ON u.id = a.acknowledged_by WHERE 1=1"""
    params: list = []
    if status_filter in ("open", "acknowledged"):
        sql += " AND a.status = ?"
        params.append(status_filter)
    if machine_id:
        sql += " AND a.machine_id = ?"
        params.append(machine_id)
    if type_filter:
        sql += " AND a.type = ?"
        params.append(type_filter)
    sql += " ORDER BY CASE a.status WHEN 'open' THEN 0 ELSE 1 END, a.started_at_utc DESC, a.id DESC"
    out = []
    for row in conn.execute(sql, params).fetchall():
        started = parse_stored(row["started_at_utc"])
        ended = parse_stored(row["ended_at_utc"]) if row["ended_at_utc"] else None
        ack_at = parse_stored(row["acknowledged_at"]) if row["acknowledged_at"] else None
        m = machines.get(row["machine_id"], {})
        out.append(
            {
                "id": row["id"],
                "alert_key": row["alert_key"],
                "machine_id": row["machine_id"],
                "cell": m.get("cell"),
                "machine_type": m.get("machine_type"),
                "type": row["type"],
                "severity": row["severity"],
                "started_at_utc": row["started_at_utc"],
                "started_at_ist": iso_ist(started),
                "ended_at_utc": row["ended_at_utc"],
                "ended_at_ist": iso_ist(ended),
                "message": row["message"],
                "details": json.loads(row["details_json"]) if row["details_json"] else {},
                "status": row["status"],
                "acknowledged_by": (
                    {
                        "id": row["acknowledged_by"],
                        "username": row["ack_username"],
                        "display_name": row["ack_display_name"],
                    }
                    if row["acknowledged_by"]
                    else None
                ),
                "acknowledged_at_utc": row["acknowledged_at"],
                "acknowledged_at_ist": iso_ist(ack_at),
                "rca_note": row["rca_note"],
                "created_at_utc": row["created_at"],
                "updated_at_utc": row["updated_at"],
            }
        )
    return out


# --------------------------------------------------------------------------- diagnostics / quality
def _suppressed_spikes(machines: dict, readings: list[Reading]) -> list[dict]:
    sustain = config.overload_sustain_seconds()
    by_machine: dict[str, list[Reading]] = defaultdict(list)
    for r in readings:
        if r.status == "ok" and r.machine_id is not None and r.kw is not None:
            by_machine[r.machine_id].append(r)
    out = []
    for mid, valid in by_machine.items():
        m = machines[mid]
        rated = m["rated_max_kw"]
        valid = sorted(valid, key=lambda r: (r.ts, r.packet_id))
        i = 0
        n = len(valid)
        while i < n:
            if valid[i].kw <= rated:
                i += 1
                continue
            run = []
            while i < n and valid[i].kw > rated:
                run.append(valid[i])
                i += 1
            span = (run[-1].ts - run[0].ts).total_seconds()
            if len(run) >= 2 and span > sustain + 1e-9:
                continue  # promoted to a real OVERLOAD alert
            nxt = valid[i] if i < n else None
            gap = (nxt.ts - run[0].ts).total_seconds() if nxt else None
            out.append(
                {
                    "machine_id": mid,
                    "meter_id": run[0].meter_id,
                    "packet_id": run[0].packet_id,
                    "packet_ids": [r.packet_id for r in run],
                    "ts_utc": fmt_utc(run[0].ts),
                    "ts_ist": iso_ist(run[0].ts),
                    "kw_max": round(max(r.kw for r in run), 2),
                    "rated_max_kw": rated,
                    "samples": len(run),
                    "observed_span_seconds": round(span, 1),
                    "next_reading_gap_seconds": round(gap, 1) if gap is not None else None,
                    "sustain_threshold_seconds": sustain,
                    "reason": (
                        f"Single over-rated sample; next reading {gap:.0f} s later is needed to confirm "
                        f"sustainment (must exceed {sustain} s)."
                        if len(run) == 1 and gap is not None
                        else f"Over-rated for {span:.0f} s only (not longer than the {sustain} s sustain window)."
                    ),
                }
            )
    out.sort(key=lambda x: x["ts_utc"])
    return out


def compute_quality(conn) -> dict:
    machines = load_machines(conn)
    assignments = load_assignments(conn)
    # Data quality describes the raw telemetry as stored; corrections are surfaced separately.
    readings = load_readings(conn, assignments, apply_adjustments=False)

    ok = [r for r in readings if r.status == "ok"]
    faults = [r for r in readings if r.status == "fault"]
    mapped_ok = [r for r in ok if r.machine_id]
    unmapped = [r for r in readings if not r.machine_id]

    # ingest log aggregates
    log_rows = conn.execute("SELECT * FROM ingest_log ORDER BY id").fetchall()
    receipts = len(log_rows)
    duplicates = sum(1 for row in log_rows if row["outcome"] == "duplicate")
    invalid = sum(1 for row in log_rows if row["outcome"] == "invalid")
    out_of_order_rows = [row for row in log_rows if row["out_of_order"]]
    duplicate_rows = [row for row in log_rows if row["outcome"] == "duplicate"]
    invalid_rows = [row for row in log_rows if row["outcome"] == "invalid"]

    # reset events & resets list from per-assignment timelines
    by_assignment: dict[tuple, list[Reading]] = defaultdict(list)
    for r in mapped_ok:
        by_assignment[(r.machine_id, r.assignment_id)].append(r)
    resets = []
    for (mid, _aid), plist in by_assignment.items():
        plist.sort(key=lambda r: (r.ts, r.packet_id))
        for p1, p2 in zip(plist, plist[1:]):
            _delta, is_reset = interval_delta(p1, p2)
            if is_reset:
                resets.append(
                    {
                        "machine_id": mid,
                        "meter_id": p2.meter_id,
                        "ts_utc": fmt_utc(p2.ts),
                        "ts_ist": iso_ist(p2.ts),
                        "prev_kwh_total": p1.kwh_raw,
                        "curr_kwh_total": p2.kwh_raw,
                        "prev_packet_id": p1.packet_id,
                        "packet_id": p2.packet_id,
                    }
                )

    spikes = _suppressed_spikes(machines, readings)

    # per-meter health
    meter_ids = sorted({r.meter_id for r in readings} | {a["meter_id"] for a in assignments})
    meter_health = []
    for mtr in meter_ids:
        rs = [r for r in readings if r.meter_id == mtr]
        if not rs and not any(a["meter_id"] == mtr for a in assignments):
            continue
        last = rs[-1] if rs else None
        log_m = [row for row in log_rows if row["meter_id"] == mtr]
        meter_health.append(
            {
                "meter_id": mtr,
                "stored_packets": len(rs),
                "ok_packets": sum(1 for r in rs if r.status == "ok"),
                "fault_packets": sum(1 for r in rs if r.status == "fault"),
                "duplicate_receipts": sum(1 for row in log_m if row["outcome"] == "duplicate"),
                "out_of_order_receipts": sum(1 for row in log_m if row["out_of_order"]),
                "last_seen_ist": iso_ist(last.ts) if last else None,
                "assigned_machine": rs[-1].machine_id if last and rs[-1].machine_id else None,
            }
        )

    def _fault_view(r: Reading) -> dict:
        return {
            "packet_id": r.packet_id,
            "meter_id": r.meter_id,
            "machine_id": r.machine_id,
            "ts_utc": fmt_utc(r.ts),
            "ts_ist": iso_ist(r.ts),
            "kw_raw": r.kw_raw,
            "kwh_total_raw": r.kwh_raw,
            "fault_reason": r.fault_reason,
        }

    return {
        "summary": {
            "receipts_logged": receipts,
            "unique_stored": len(readings),
            "valid_ok": len(ok),
            "fault_packets": len(faults),
            "mapped_ok": len(mapped_ok),
            "unmapped_packets": len(unmapped),
            "duplicate_receipts": duplicates,
            "invalid_receipts": invalid,
            "out_of_order_receipts": len(out_of_order_rows),
            "odometer_resets": len(resets),
            "suppressed_spikes": len(spikes),
            "adjusted_packets": len(load_adjustment_overrides(conn)),
            "adjustment_rows": conn.execute("SELECT COUNT(*) AS c FROM manual_adjustments").fetchone()["c"],
        },
        "faults": [_fault_view(r) for r in faults],
        "unmapped": [_fault_view(r) for r in unmapped],
        "resets": resets,
        "suppressed_spikes": spikes,
        "out_of_order": [
            {
                "packet_id": row["packet_id"],
                "meter_id": row["meter_id"],
                "outcome": row["outcome"],
                "received_at_ist": iso_ist(parse_stored(row["received_at"])),
            }
            for row in out_of_order_rows
        ],
        "duplicates": [
            {
                "packet_id": row["packet_id"],
                "meter_id": row["meter_id"],
                "detail": row["detail"],
                "received_at_ist": iso_ist(parse_stored(row["received_at"])),
            }
            for row in duplicate_rows
        ],
        "invalid": [
            {
                "packet_id": row["packet_id"],
                "meter_id": row["meter_id"],
                "detail": row["detail"],
                "received_at_ist": iso_ist(parse_stored(row["received_at"])),
            }
            for row in invalid_rows
        ],
        "meter_health": meter_health,
    }


def list_packets(conn, status_filter: str | None = None, limit: int = 200) -> list[dict]:
    machines = load_machines(conn)
    assignments = load_assignments(conn)
    raw_readings = load_readings(conn, assignments, apply_adjustments=False)
    eff_by_id = {r.packet_id: r for r in load_readings(conn, assignments, apply_adjustments=True)}
    ooo: dict[str, bool] = {}
    for row in conn.execute(
        "SELECT packet_id, out_of_order FROM ingest_log WHERE outcome IN ('accepted','fault') ORDER BY id"
    ).fetchall():
        if row["packet_id"] not in ooo:
            ooo[row["packet_id"]] = bool(row["out_of_order"])
    if status_filter in ("ok", "fault"):
        raw_readings = [r for r in raw_readings if r.status == status_filter]
    selected = raw_readings[-limit:]
    out = []
    for r in selected:
        eff = eff_by_id.get(r.packet_id, r)
        m = machines.get(r.machine_id) if r.machine_id else None
        eff_ok = eff.status == "ok"
        out.append(
            {
                "packet_id": r.packet_id,
                "meter_id": r.meter_id,
                "machine_id": r.machine_id,
                "cell": m["cell"] if m else None,
                "ts_utc": fmt_utc(r.ts),
                "ts_ist": iso_ist(r.ts),
                "ts_raw": r.ts_raw,
                "kw_raw": r.kw_raw,
                "kw_actual": round(eff.kw, 4) if (eff_ok and eff.kw is not None) else None,
                "kwh_total_raw": r.kwh_raw,
                "kwh_total_effective": eff.eff_kwh_raw if eff_ok else None,
                "adjusted_kw": eff.adj_kw,
                "adjusted_kwh": eff.adj_kwh,
                "has_adjustment": eff.has_adjustment,
                "ct_multiplier": r.ct_multiplier,
                "status": r.status,
                "is_fault": bool(r.is_fault),
                "effective_ok": eff_ok,
                "fault_reason": r.fault_reason,
                "state": machine_state(eff.kw, m) if (m and eff_ok and eff.kw is not None) else None,
                "out_of_order": ooo.get(r.packet_id, False),
                "received_at_ist": iso_ist(parse_stored(r.received_at)) if r.received_at else None,
            }
        )
    return out


# --------------------------------------------------------------------------- live status
def compute_machines_status(conn) -> dict:
    machines = load_machines(conn)
    assignments = load_assignments(conn)
    readings = load_readings(conn, assignments)

    by_machine: dict[str, list[Reading]] = defaultdict(list)
    for r in readings:
        if r.machine_id is not None:
            by_machine[r.machine_id].append(r)

    open_alerts = {
        row["machine_id"]: row["cnt"]
        for row in conn.execute(
            "SELECT machine_id, COUNT(*) AS cnt FROM alerts WHERE status='open' GROUP BY machine_id"
        ).fetchall()
    }
    last_alerts = {}
    for row in conn.execute("SELECT * FROM alerts ORDER BY started_at_utc DESC, id DESC").fetchall():
        if row["machine_id"] not in last_alerts:
            last_alerts[row["machine_id"]] = {
                "type": row["type"],
                "severity": row["severity"],
                "status": row["status"],
                "started_at_ist": iso_ist(parse_stored(row["started_at_utc"])),
                "message": row["message"],
            }

    out_list = []
    counts = {s: 0 for s in STATE_ORDER}
    latest_day = None
    latest_ts: datetime | None = None
    for mid, m in machines.items():
        rs = by_machine.get(mid, [])
        valid = [r for r in rs if r.status == "ok" and r.kw is not None]
        latest = valid[-1] if valid else None
        last_fault = next((r for r in reversed(rs) if r.status == "fault"), None)
        state = machine_state(latest.kw, m) if latest else "unknown"
        counts[state] = counts.get(state, 0) + 1
        idle_since = None
        idle_minutes = None
        if latest is not None and state == "idle":
            idx = len(valid) - 1
            while idx > 0 and machine_state(valid[idx - 1].kw, m) == "idle":
                idx -= 1
            idle_since = valid[idx].ts
            idle_minutes = round((latest.ts - idle_since).total_seconds() / 60.0, 1)
        if latest is not None:
            d_ist = latest.ts.astimezone(IST).date().isoformat()
            if latest_day is None or d_ist > latest_day:
                latest_day = d_ist
            if latest_ts is None or latest.ts > latest_ts:
                latest_ts = latest.ts
        out_list.append(
            {
                "machine_id": mid,
                "cell": m["cell"],
                "machine_type": m["machine_type"],
                "rated_max_kw": m["rated_max_kw"],
                "off_below_kw": m["off_below_kw"],
                "idle_min_kw": m["idle_min_kw"],
                "idle_max_kw": m["idle_max_kw"],
                "cutting_min_kw": m["cutting_min_kw"],
                "cutting_max_kw": m["cutting_max_kw"],
                "state": state,
                "kw": round(latest.kw, 3) if latest is not None else None,
                "kw_raw": latest.kw_raw if latest is not None else None,
                "has_adjustment": bool(latest.has_adjustment) if latest is not None else False,
                "meter_id": latest.meter_id if latest is not None else None,
                "assignment_id": latest.assignment_id if latest is not None else None,
                "last_packet_id": latest.packet_id if latest is not None else None,
                "last_valid_at_utc": fmt_utc(latest.ts) if latest is not None else None,
                "last_valid_at_ist": iso_ist(latest.ts) if latest is not None else None,
                "idle_since_ist": iso_ist(idle_since) if idle_since else None,
                "idle_minutes": idle_minutes,
                "last_fault": (
                    {
                        "packet_id": last_fault.packet_id,
                        "meter_id": last_fault.meter_id,
                        "ts_ist": iso_ist(last_fault.ts),
                        "fault_reason": last_fault.fault_reason,
                    }
                    if last_fault is not None
                    else None
                ),
                "open_alerts": int(open_alerts.get(mid, 0)),
                "latest_alert": last_alerts.get(mid),
                "current_open_end": [
                    {
                        "meter_id": a["meter_id"],
                        "ct_multiplier": a["ct_multiplier"],
                        "valid_from_ist": iso_ist(a["valid_from"]),
                    }
                    for a in assignments
                    if a["machine_id"] == mid and (a["valid_to"] is None or a["valid_to"] > (latest_ts or now_utc()))
                ],
            }
        )
    return {
        "machines": out_list,
        "summary": {
            "total": len(out_list),
            "cutting": counts.get("cutting", 0),
            "idle": counts.get("idle", 0),
            "off": counts.get("off", 0),
            "unknown": counts.get("unknown", 0),
            "open_alerts": sum(int(v) for v in open_alerts.values()),
        },
        "latest_data_day": latest_day,
        "latest_data_at_ist": iso_ist(latest_ts) if latest_ts else None,
        "server_time_ist": iso_ist(now_utc()),
        "config": {
            "overload_sustain_seconds": config.overload_sustain_seconds(),
            "idle_alert_minutes": config.idle_alert_minutes(),
        },
    }
