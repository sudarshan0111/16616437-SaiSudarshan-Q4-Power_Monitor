"""Invariant tests: every rule from the brief is asserted against a fresh temporary SQLite DB."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import config
from app.db import init_db
from app.main import app
from app.timeutil import IST, split_interval

SAMPLE_DAY = "2026-11-10"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    monkeypatch.setenv("CNC_DB_PATH", str(db))
    monkeypatch.delenv("OVERLOAD_SUSTAIN_SECONDS", raising=False)  # exercise the default: > 10 s
    monkeypatch.delenv("IDLE_ALERT_MINUTES", raising=False)  # exercise the default: > 15 min
    monkeypatch.delenv("INGEST_API_KEY", raising=False)
    with TestClient(app) as c:
        yield c


# --------------------------------------------------------------------------- helpers
def login(client, username, pin):
    r = client.post("/api/login", json={"username": username, "pin": str(pin)})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def ingest(client, packets):
    r = client.post("/api/ingest", json=packets)
    assert r.status_code == 200, r.text
    return r.json()


def load_sample(client):
    r = client.post("/api/sample/load")
    assert r.status_code == 200, r.text
    return r.json()


def pkt(pid, meter, ts, kw, kwh):
    return {"packet_id": pid, "meter_id": meter, "ts": ts, "kw": kw, "kwh_total": kwh}


def report(client, headers, **params):
    r = client.get("/api/reports", headers=headers, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def alerts(client, headers, **params):
    r = client.get("/api/alerts", headers=headers, params=params)
    assert r.status_code == 200, r.text
    return r.json()["alerts"]


def raw_db():
    conn = sqlite3.connect(str(config.db_path()))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# --------------------------------------------------------------------------- 1. schema + seed
def test_seed_users_machines_and_assignments(client):
    # every user can log in; wrong PIN rejected
    for username, pin in [("ramesh", "1111"), ("anitha", "2222"), ("meenakshi", "3333"), ("kavitha", "4444"), ("prakash", "5555")]:
        h = login(client, username, pin)
        me = client.get("/api/me", headers=h).json()["user"]
        assert me["username"] == username
    assert client.post("/api/login", json={"username": "ramesh", "pin": "0000"}).status_code == 401
    h = login(client, "kavitha", "4444")

    # 12 machines with exact thresholds
    data = client.get("/api/machines", headers=h).json()
    machines = {m["machine_id"]: m for m in data["machines"]}
    assert len(machines) == 12
    expected = {
        "M01": ("C1", "VMC-850", 15.0, 0.15, 0.15, 1.80, 1.81, 15.0),
        "M03": ("C1", "CNC Lathe", 11.0, 0.10, 0.10, 1.20, 1.21, 11.0),
        "M05": ("C2", "5-Axis Mill", 22.0, 0.20, 0.20, 2.50, 2.51, 22.0),
        "M07": ("C2", "Surface Grinder", 7.5, 0.10, 0.10, 0.90, 0.91, 7.5),
        "M09": ("C3", "Boring Mill", 18.5, 0.20, 0.20, 2.20, 2.21, 18.5),
        "M12": ("C3", "HMC-500", 18.5, 0.20, 0.20, 2.20, 2.21, 18.5),
    }
    for mid, (cell, mtype, rated, off, imin, imax, cmin, cmax) in expected.items():
        m = machines[mid]
        assert (m["cell"], m["machine_type"], m["rated_max_kw"], m["off_below_kw"], m["idle_min_kw"], m["idle_max_kw"], m["cutting_min_kw"], m["cutting_max_kw"]) == (cell, mtype, rated, off, imin, imax, cmin, cmax)

    # assignments incl. time-bounded M05 swap and ct_multiplier
    assigns = client.get("/api/assignments", headers=h).json()["assignments"]
    assert len(assigns) == 13
    m05 = [a for a in assigns if a["machine_id"] == "M05"]
    assert len(m05) == 2
    a, b = sorted(m05, key=lambda x: x["valid_from_utc"])
    assert a["meter_id"] == "EM-05A" and a["valid_to_utc"] == "2026-11-10T04:30:00.000000Z"  # 10:00 IST
    assert b["meter_id"] == "EM-05B" and b["valid_from_utc"] == "2026-11-10T04:30:00.000000Z" and b["is_open_ended"]
    assert all(x["ct_multiplier"] == 1.0 for x in assigns)
    m01 = [x for x in assigns if x["machine_id"] == "M01"][0]
    assert m01["meter_id"] == "EM-01A"
    m12 = [x for x in assigns if x["machine_id"] == "M12"][0]
    assert m12["meter_id"] == "EM-12A"

    # schema tables exist
    conn = raw_db()
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in ("users", "machines", "meter_assignments", "raw_packets", "manual_adjustments", "alerts", "ingest_log", "sessions"):
        assert t in tables
    conn.close()


# --------------------------------------------------------------------------- 2. sample feed totals
def test_sample_feed_totals_and_idempotency(client):
    h = login(client, "kavitha", "4444")
    first = load_sample(client)
    assert first["summary"] == {"received": 12, "accepted": 10, "fault": 1, "duplicate": 1, "invalid": 0}
    again = load_sample(client)
    assert again["summary"] == {"received": 12, "accepted": 0, "fault": 0, "duplicate": 12, "invalid": 0}

    rep = report(client, h, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    t = rep["totals"]
    assert t["kwh"] == 6.35
    assert t["raw_kwh"] == 6.35 and t["adjustment_kwh"] == 0.0
    assert t["cost"] == 54.3375
    assert t["idle_kwh"] == 0.0 and t["idle_cost"] == 0.0
    assert t["faults"] == 1
    assert t["by_tariff"]["normal"] == {"kwh": 4.935, "cost": 39.48}
    assert t["by_tariff"]["peak"] == {"kwh": 1.415, "cost": 14.8575}
    assert t["by_tariff"]["off_peak"] == {"kwh": 0.0, "cost": 0.0}

    by_shift = {(s["date"], s["shift"]): s for s in rep["by_shift"]}
    assert set(by_shift) == {(SAMPLE_DAY, "A"), (SAMPLE_DAY, "B")}
    assert by_shift[(SAMPLE_DAY, "A")]["kwh"] == 3.52 and by_shift[(SAMPLE_DAY, "A")]["cost"] == 28.16
    assert by_shift[(SAMPLE_DAY, "A")]["faults"] == 1
    assert by_shift[(SAMPLE_DAY, "B")]["kwh"] == 2.83 and by_shift[(SAMPLE_DAY, "B")]["cost"] == 26.1775

    by_cell = {c["cell"]: c for c in rep["by_cell"]}
    assert (by_cell["C1"]["kwh"], by_cell["C1"]["cost"]) == (1.62, 12.96)
    assert (by_cell["C2"]["kwh"], by_cell["C2"]["cost"]) == (1.9, 15.2)
    assert (by_cell["C3"]["kwh"], by_cell["C3"]["cost"]) == (2.83, 26.1775)

    by_machine = {m["machine_id"]: m for m in rep["by_machine"]}
    assert by_machine["M01"]["kwh"] == 1.62
    assert by_machine["M06"]["kwh"] == 1.9  # out-of-order UTC pair
    assert by_machine["M09"]["kwh"] == 2.83
    assert by_machine["M05"]["kwh"] == 0.0  # never chains EM-05A -> EM-05B
    assert all(v["kwh"] >= 0 for v in by_machine.values())

    # duplicates never created rows; unique stored = 11
    q = client.get("/api/quality", headers=h).json()
    assert q["summary"]["unique_stored"] == 11
    assert q["summary"]["fault_packets"] == 1
    assert q["summary"]["suppressed_spikes"] == 1
    packets = client.get("/api/packets", headers=h).json()["packets"]
    assert [p["packet_id"] for p in packets].count("PKT-003") == 1


# --------------------------------------------------------------------------- 3. immutability + ordering + faults
def test_raw_packets_are_append_only_and_ordered_by_event_time(client):
    h = login(client, "meenakshi", "3333")
    load_sample(client)

    # PKT-013 (08:25Z = 13:55 IST) arrived before PKT-015 (08:15Z = 13:45 IST) => 015 flagged out-of-order
    packets = {p["packet_id"]: p for p in client.get("/api/packets", headers=h).json()["packets"]}
    assert packets["PKT-015"]["out_of_order"] is True
    assert packets["PKT-013"]["out_of_order"] is False
    assert packets["PKT-015"]["ts_ist"].startswith("2026-11-10T13:45:00")
    assert packets["PKT-013"]["ts_ist"].startswith("2026-11-10T13:55:00")

    # the M06 interval is 13:45 -> 13:55 IST (not arrival order): 820.50 - 818.60 = 1.90 kWh @ Normal
    rep = report(client, h, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY, "cell": "C2"})
    m06 = {m["machine_id"]: m for m in rep["by_machine"]}["M06"]
    assert m06["kwh"] == 1.9 and m06["cost"] == 15.2
    assert m06["by_tariff"]["normal"] == {"kwh": 1.9, "cost": 15.2}

    # fault PKT-010 stored + counted, excluded from kWh; fault alert raised
    q = client.get("/api/quality", headers=h).json()
    assert [f["packet_id"] for f in q["faults"]] == ["PKT-010"]
    assert q["faults"][0]["fault_reason"]
    assert packets["PKT-010"]["status"] == "fault"
    assert packets["PKT-010"]["state"] is None
    assert q["duplicates"][0]["packet_id"] == "PKT-003"

    # DB-level append-only triggers
    conn = raw_db()
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE raw_packets SET kw_raw = 999 WHERE packet_id = 'PKT-001'")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM raw_packets WHERE packet_id = 'PKT-001'")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM ingest_log")
    conn.close()


# --------------------------------------------------------------------------- 4. meter swap + reset + trip alert
def test_meter_swap_never_chains_and_reset_is_never_negative(client):
    h = login(client, "meenakshi", "3333")
    load_sample(client)

    # M05 has one valid reading per meter assignment => 0 kWh, no negative garbage
    rep = report(client, h, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    assert {m["machine_id"]: m for m in rep["by_machine"]}["M05"]["kwh"] == 0.0
    assert client.get("/api/quality", headers=h).json()["summary"]["odometer_resets"] == 0

    # next EM-05B readings: normal delta 5.00-0.45=4.55 then breaker-trip reset to 0.20 => +0.20
    ingest(client, [
        pkt("PKT-101", "EM-05B", "2026-11-10T10:15:00+05:30", 9.0, 5.00),
        pkt("PKT-102", "EM-05B", "2026-11-10T10:25:00+05:30", 8.5, 0.20),
    ])
    rep = report(client, h, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    m05 = {m["machine_id"]: m for m in rep["by_machine"]}["M05"]
    assert m05["kwh"] == 4.75  # 4.55 + 0.20
    assert m05["cost"] == 38.0  # Shift A, Normal @ 8.00
    assert all(m["kwh"] >= 0 for m in rep["by_machine"])

    q = client.get("/api/quality", headers=h).json()
    assert q["summary"]["odometer_resets"] == 1
    assert q["resets"][0]["packet_id"] == "PKT-102"
    assert q["resets"][0]["prev_kwh_total"] == 5.0 and q["resets"][0]["curr_kwh_total"] == 0.2

    trips = alerts(client, h, type="TRIP")
    assert len(trips) == 1
    assert trips[0]["machine_id"] == "M05" and trips[0]["type"] == "TRIP"
    assert trips[0]["details"]["interval_kwh"] == 0.2
    assert "dropped from 5.00 to 0.20" in trips[0]["message"]


# --------------------------------------------------------------------------- 5. boundary allocation
def test_tod_and_shift_boundary_split_and_shift_c_attribution(client):
    # unit: 17:50 -> 18:10 splits into Normal and Peak, 600 s each
    start = datetime(2026, 11, 10, 17, 50, tzinfo=IST).astimezone(timezone.utc)
    end = datetime(2026, 11, 10, 18, 10, tzinfo=IST).astimezone(timezone.utc)
    segs = split_interval(start, end)
    assert [(s["tariff"], s["shift"], s["duration_s"]) for s in segs] == [("normal", "B", 600.0), ("peak", "B", 600.0)]
    assert segs[0]["shift_date"] == "2026-11-10" and segs[1]["shift_date"] == "2026-11-10"

    h = login(client, "kavitha", "4444")
    # 21:50 -> 22:10 crosses Peak->Off-Peak and shift B->C; then 22:10 -> 23:50 -> 00:10 (C after midnight stays on 11-10)
    ingest(client, [
        pkt("B-01", "EM-02A", "2026-11-10T21:50:00+05:30", 5.0, 10.0),
        pkt("B-02", "EM-02A", "2026-11-10T22:10:00+05:30", 5.0, 13.0),
        pkt("B-03", "EM-02A", "2026-11-10T23:50:00+05:30", 5.0, 20.0),
        pkt("B-04", "EM-02A", "2026-11-11T00:10:00+05:30", 5.0, 23.0),
    ])
    rep = report(client, h, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    by_shift = {(s["date"], s["shift"]): s for s in rep["by_shift"]}
    assert set(by_shift) == {(SAMPLE_DAY, "B"), (SAMPLE_DAY, "C")}
    b = by_shift[(SAMPLE_DAY, "B")]
    # 21:50-22:00 Peak/B 1.5 kWh (15.75); 22:00-22:10 Off-Peak/C 1.5 kWh (9.0)
    # 22:10-23:50 Off-Peak/C 7.0 kWh (42.0); 23:50-00:00 C 1.5 + 00:00-00:10 C 1.5 = 3.0 kWh (18.0)
    assert b["by_tariff"]["peak"] == {"kwh": 1.5, "cost": 15.75}
    assert b["kwh"] == 1.5 and b["cost"] == 15.75
    assert b["by_tariff"]["off_peak"] == {"kwh": 0.0, "cost": 0.0}
    c = by_shift[(SAMPLE_DAY, "C")]
    assert c["kwh"] == 11.5 and c["cost"] == 69.0
    assert c["by_tariff"]["off_peak"] == {"kwh": 11.5, "cost": 69.0}
    assert rep["totals"]["kwh"] == 13.0 and rep["totals"]["cost"] == 84.75

    # 2026-11-11 has no activity: the after-midnight part belongs to 2026-11-10 shift C
    rep_next = report(client, h, **{"from": "2026-11-11", "to": "2026-11-11"})
    assert rep_next["totals"]["kwh"] == 0.0 and rep_next["by_shift"] == []

    # week mode & filters
    week = report(client, h, **{"from": "2026-11-09", "to": "2026-11-15", "shift": "C", "cell": "C1"})
    assert week["totals"]["kwh"] == 11.5
    assert report(client, h, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY, "cell": "C2"})["totals"]["kwh"] == 0.0


# --------------------------------------------------------------------------- 6. anti alert-storm
def test_spike_is_suppressed_and_sustained_overload_alerts_once(client):
    h = login(client, "ramesh", "1111")
    load_sample(client)

    # sample: the 17.5 kW / 8 s spike on M01 must not create an overload alert
    all_alerts = alerts(client, h)
    assert [a["type"] for a in all_alerts] == ["METER_FAULT"]
    assert all_alerts[0]["machine_id"] == "M05"
    q = client.get("/api/quality", headers=h).json()
    spike = q["suppressed_spikes"][0]
    assert spike["machine_id"] == "M01" and spike["packet_id"] == "PKT-004"
    assert spike["kw_max"] == 17.5 and spike["rated_max_kw"] == 15.0
    assert spike["next_reading_gap_seconds"] == 8.0
    assert spike["sustain_threshold_seconds"] == 10  # default rule: over rated for > 10 s

    # M04: two over-rated samples only 8 s apart (startup-spike pattern) => not > 10 s => no alert
    ingest(client, [
        pkt("S-01", "EM-04A", "2026-11-10T10:00:00+05:30", 12.0, 10.0),
        pkt("S-02", "EM-04A", "2026-11-10T10:00:08+05:30", 12.5, 10.02),
    ])
    assert alerts(client, h, type="OVERLOAD") == []
    spikes = client.get("/api/quality", headers=h).json()["suppressed_spikes"]
    m04_spikes = [s for s in spikes if s["machine_id"] == "M04"]
    assert len(m04_spikes) == 1 and m04_spikes[0]["observed_span_seconds"] == 8.0 and m04_spikes[0]["samples"] == 2

    # M03: sustained overload across 65 s (3 readings, > 10 s) => exactly one OVERLOAD alert
    ingest(client, [
        pkt("O-01", "EM-03A", "2026-11-10T10:00:00+05:30", 12.0, 100.0),
        pkt("O-02", "EM-03A", "2026-11-10T10:00:30+05:30", 12.2, 100.2),
        pkt("O-03", "EM-03A", "2026-11-10T10:01:05+05:30", 12.4, 100.5),
    ])
    overloads = alerts(client, h, type="OVERLOAD")
    assert len(overloads) == 1
    ov = overloads[0]
    assert ov["machine_id"] == "M03" and ov["alert_key"] == "OVERLOAD:M03:O-01"
    assert ov["details"]["samples"] == 3 and ov["details"]["observed_span_seconds"] == 65.0
    assert "12.40 kW vs 11.00 kW rated" in ov["message"]

    # acknowledging stores who + RCA; a later packet extending the same run updates the alert
    # but keeps the acknowledgement and never creates a second alert.
    ack = client.post(f"/api/alerts/{ov['id']}/ack", headers=h, json={"rca_note": "Operator ran wrong program; corrected."})
    assert ack.status_code == 200, ack.text
    acked = ack.json()
    assert acked["status"] == "acknowledged" and acked["acknowledged_by"]["display_name"] == "Ramesh"
    assert acked["rca_note"] == "Operator ran wrong program; corrected." and acked["acknowledged_at_utc"]

    ingest(client, [pkt("O-04", "EM-03A", "2026-11-10T10:01:30+05:30", 12.6, 100.7)])
    overloads = alerts(client, h, type="OVERLOAD")
    assert len(overloads) == 1
    assert overloads[0]["status"] == "acknowledged"
    assert overloads[0]["rca_note"] == "Operator ran wrong program; corrected."
    assert overloads[0]["details"]["samples"] == 4

    # a second ack is rejected (audit record is final)
    assert client.post(f"/api/alerts/{ov['id']}/ack", headers=h, json={"rca_note": "changed"}).status_code == 409

    # M11: exactly 10.0 s over rated is NOT "> 10 s" => suppressed; 11.0 s => sustained OVERLOAD alert
    ingest(client, [
        pkt("N-01", "EM-11A", "2026-11-10T10:00:00+05:30", 20.0, 1.00),
        pkt("N-02", "EM-11A", "2026-11-10T10:00:10+05:30", 20.0, 1.10),
    ])
    assert len(alerts(client, h, type="OVERLOAD")) == 1  # still only M03
    spikes = client.get("/api/quality", headers=h).json()["suppressed_spikes"]
    m11 = [s for s in spikes if s["machine_id"] == "M11"]
    assert len(m11) == 1 and m11[0]["observed_span_seconds"] == 10.0 and m11[0]["samples"] == 2

    ingest(client, [pkt("N-03", "EM-11A", "2026-11-10T10:00:11+05:30", 19.5, 1.12)])
    overloads = alerts(client, h, type="OVERLOAD")
    assert len(overloads) == 2
    m11_alert = [a for a in overloads if a["machine_id"] == "M11"][0]
    assert m11_alert["alert_key"] == "OVERLOAD:M11:N-01"
    assert m11_alert["details"]["samples"] == 3 and m11_alert["details"]["observed_span_seconds"] == 11.0
    spikes = client.get("/api/quality", headers=h).json()["suppressed_spikes"]
    assert [s for s in spikes if s["machine_id"] == "M11"] == []  # promoted to a real alert


# --------------------------------------------------------------------------- 7. idle > 15 min + idle waste
def test_idle_long_alert_threshold_and_idle_waste(client):
    h = login(client, "kavitha", "4444")
    # M07 Surface Grinder: idle band 0.10-0.90 kW, rated 7.5
    ingest(client, [
        pkt("I-01", "EM-07A", "2026-11-10T06:00:00+05:30", 0.50, 10.00),
        pkt("I-02", "EM-07A", "2026-11-10T06:05:00+05:30", 0.50, 10.04),
        pkt("I-03", "EM-07A", "2026-11-10T06:10:00+05:30", 0.50, 10.08),
        pkt("I-04", "EM-07A", "2026-11-10T06:15:00+05:30", 0.50, 10.12),
    ])
    # exactly 15 minutes is NOT "> 15 minutes"
    assert alerts(client, h, type="IDLE_LONG") == []

    ingest(client, [pkt("I-05", "EM-07A", "2026-11-10T06:20:00+05:30", 0.50, 10.16)])
    idle_alerts = alerts(client, h, type="IDLE_LONG")
    assert len(idle_alerts) == 1
    ia = idle_alerts[0]
    assert ia["machine_id"] == "M07" and ia["alert_key"] == "IDLE_LONG:M07:I-01"
    assert ia["details"]["idle_minutes"] == 20.0
    assert ia["details"]["idle_kwh"] == 0.16 and ia["details"]["idle_cost"] == 1.28

    # transition interval (idle -> cutting) is not counted as waste
    ingest(client, [pkt("I-06", "EM-07A", "2026-11-10T06:25:00+05:30", 4.0, 10.50)])
    rep = report(client, h, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    m07 = {m["machine_id"]: m for m in rep["by_machine"]}["M07"]
    assert m07["idle_kwh"] == 0.16 and m07["idle_cost"] == 1.28
    assert m07["kwh"] == 0.5 and m07["cost"] == 4.0  # 0.50 kWh * 8.00
    assert rep["top_wasters_period"][0]["machine_id"] == "M07"
    assert rep["top_wasters_period"][0]["idle_cost"] == 1.28
    by_shift = {(s["date"], s["shift"]): s for s in rep["by_shift"]}
    assert by_shift[(SAMPLE_DAY, "A")]["top_wasters"][0]["machine_id"] == "M07"
    # episode closed: still exactly one alert, ending 06:20
    assert len(alerts(client, h, type="IDLE_LONG")) == 1

    # a second, separate 20-minute idle episode raises one new alert (one per episode, not per sample)
    ingest(client, [
        pkt("I-07", "EM-07A", "2026-11-10T06:30:00+05:30", 0.40, 10.55),
        pkt("I-08", "EM-07A", "2026-11-10T06:50:00+05:30", 0.40, 10.63),
    ])
    idle_alerts = alerts(client, h, type="IDLE_LONG")
    assert len(idle_alerts) == 2
    rep = report(client, h, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    m07 = {m["machine_id"]: m for m in rep["by_machine"]}["M07"]
    assert m07["idle_kwh"] == 0.24  # 0.16 + 0.08
    assert m07["idle_cost"] == 1.92


# --------------------------------------------------------------------------- 8. adjustments ledger + roles
def test_packet_adjustments_fold_into_all_reports_and_are_append_only(client):
    load_sample(client)
    h_meena = login(client, "meenakshi", "3333")
    h_ramesh = login(client, "ramesh", "1111")
    h_kavitha = login(client, "kavitha", "4444")
    h_prakash = login(client, "prakash", "5555")
    meena_id = client.get("/api/me", headers=h_meena).json()["user"]["id"]
    prakash_id = client.get("/api/me", headers=h_prakash).json()["user"]["id"]
    assert (meena_id, prakash_id) == (3, 5)

    payload = {
        "packet_id": "PKT-017",
        "adjusted_kw": 9.0,
        "adjusted_kwh": 403.83,
        "user_id": meena_id,
        "reason": "Meter under-read during voltage dip; verified with portable analyser",
    }
    # supervisors and managers cannot record corrections
    assert client.post("/adjustments", headers=h_ramesh, json=payload).status_code == 403
    assert client.post("/adjustments", headers=h_kavitha, json=payload).status_code == 403

    r = client.post("/adjustments", headers=h_meena, json=payload)
    assert r.status_code == 201, r.text
    adj = r.json()
    assert adj["packet_id"] == "PKT-017" and adj["machine_id"] == "M09" and adj["cell"] == "C3"
    assert adj["adjusted_kw"] == 9.0 and adj["adjusted_kwh"] == 403.83
    assert adj["raw_kw"] == 8.6 and adj["raw_kwh_total"] == 402.83  # raw packet untouched
    assert adj["user"]["id"] == meena_id and adj["user"]["display_name"] == "Meenakshi"
    assert adj["reason"] == payload["reason"]

    # validation
    assert client.post("/adjustments", headers=h_meena, json=dict(payload, reason="   ")).status_code == 400
    assert client.post("/adjustments", headers=h_meena, json={**payload, "adjusted_kw": -1}).status_code == 400
    assert client.post("/adjustments", headers=h_meena, json={**payload, "adjusted_kwh": -0.1}).status_code == 400
    no_values = {k: v for k, v in payload.items() if k not in ("adjusted_kw", "adjusted_kwh")}
    assert client.post("/adjustments", headers=h_meena, json=no_values).status_code == 400
    assert client.post("/adjustments", headers=h_meena, json=dict(payload, packet_id="PKT-999")).status_code == 404
    assert client.post("/adjustments", headers=h_meena, json=dict(payload, user_id=prakash_id)).status_code == 403

    # raw packet is immutable and unchanged in the DB
    conn = raw_db()
    raw = conn.execute("SELECT kw_raw, kwh_total_raw FROM raw_packets WHERE packet_id='PKT-017'").fetchone()
    conn.close()
    assert (raw["kw_raw"], raw["kwh_total_raw"]) == (8.6, 402.83)

    # Corrected PKT-017: 17:50->18:10 delta = 403.83 - 400.00 = 3.83 kWh (+1.0 vs raw 2.83),
    # split 50/50 across 18:00: +0.5 kWh Normal (+4.00) and +0.5 kWh Peak (+5.25) => +9.25
    rep = report(client, h_kavitha, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    t = rep["totals"]
    assert t["kwh"] == 7.35 and t["raw_kwh"] == 6.35 and t["adjustment_kwh"] == 1.0
    assert t["cost"] == 63.5875 and t["raw_cost"] == 54.3375 and t["adjustment_cost"] == 9.25
    assert t["by_tariff"]["normal"] == {"kwh": 5.435, "cost": 43.48}
    assert t["by_tariff"]["peak"] == {"kwh": 1.915, "cost": 20.1075}
    by_shift = {(s["date"], s["shift"]): s for s in rep["by_shift"]}
    a = by_shift[(SAMPLE_DAY, "A")]
    b = by_shift[(SAMPLE_DAY, "B")]
    assert a["kwh"] == 3.52 and a["cost"] == 28.16 and a["adjustment_kwh"] == 0.0
    assert b["kwh"] == 3.83 and b["cost"] == 35.4275 and b["adjustment_kwh"] == 1.0
    cells = {c["cell"]: c for c in rep["by_cell"]}
    assert (cells["C3"]["kwh"], cells["C3"]["cost"], cells["C3"]["adjustment_kwh"]) == (3.83, 35.4275, 1.0)
    m09 = {m["machine_id"]: m for m in rep["by_machine"]}["M09"]
    assert m09["kwh"] == 3.83 and m09["adjustment_kwh"] == 1.0 and m09["raw_kwh"] == 2.83
    assert m09["by_tariff"]["normal"] == {"kwh": 1.915, "cost": 15.32}
    assert m09["by_tariff"]["peak"] == {"kwh": 1.915, "cost": 20.1075}

    # GET /reports/shifts returns per-shift and per-cell kWh, cost, idle waste, faults + top 3
    sh = client.get("/reports/shifts", headers=h_kavitha, params={"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    assert sh.status_code == 200, sh.text
    sj = sh.json()
    assert sj["tariffs"]["peak"] == {"label": "Peak", "hours": "18:00–22:00", "rate": 10.5}
    assert sj["tariffs"]["normal"] == {"label": "Normal", "hours": "06:00–18:00", "rate": 8.0}
    assert sj["tariffs"]["off_peak"] == {"label": "Off-Peak", "hours": "22:00–06:00", "rate": 6.0}
    assert sj["shift_windows"] == {"A": "06:00–14:00", "B": "14:00–22:00", "C": "22:00–06:00"}
    sby = {(s["date"], s["shift"]): s for s in sj["by_shift"]}
    assert set(sby) == {(SAMPLE_DAY, "A"), (SAMPLE_DAY, "B")}
    assert (sby[(SAMPLE_DAY, "A")]["kwh"], sby[(SAMPLE_DAY, "A")]["cost"], sby[(SAMPLE_DAY, "A")]["faults"]) == (3.52, 28.16, 1)
    sb = sby[(SAMPLE_DAY, "B")]
    assert (sb["kwh"], sb["cost"], sb["idle_waste_kwh"], sb["idle_waste_cost"], sb["faults"]) == (3.83, 35.4275, 0.0, 0.0, 0)
    assert sb["by_tariff"]["normal"] == {"kwh": 1.915, "cost": 15.32}
    assert sb["by_tariff"]["peak"] == {"kwh": 1.915, "cost": 20.1075}
    assert sb["top_wasters"] == []
    cby = {c["cell"]: c for c in sj["by_cell"]}
    assert (cby["C1"]["kwh"], cby["C1"]["cost"], cby["C1"]["faults"]) == (1.62, 12.96, 0)
    assert (cby["C2"]["kwh"], cby["C2"]["cost"], cby["C2"]["faults"]) == (1.9, 15.2, 1)
    assert (cby["C3"]["kwh"], cby["C3"]["cost"], cby["C3"]["adjustment_kwh"]) == (3.83, 35.4275, 1.0)
    assert sj["totals"]["kwh"] == 7.35 and sj["totals"]["cost"] == 63.5875 and sj["totals"]["faults"] == 1
    assert sj["totals"]["idle_waste_kwh"] == 0.0 and sj["totals"]["idle_waste_cost"] == 0.0
    # auth + filters (clear the TestClient cookie jar so the request is truly unauthenticated)
    client.cookies.clear()
    assert client.get("/reports/shifts").status_code == 401
    filt = client.get("/reports/shifts", headers=h_kavitha, params={"from": SAMPLE_DAY, "to": SAMPLE_DAY, "shift": "B", "cell": "C3"}).json()
    assert filt["totals"]["kwh"] == 3.83 and len(filt["by_shift"]) == 1 and len(filt["by_cell"]) == 1

    # A later adjustment by IT admin overrides only the fields it provides; latest per field wins.
    # adjusted_kwh -> 404.33 (delta 4.33, +1.5 vs raw); then a kw-only row leaves kwh at 404.33.
    r2 = client.post("/adjustments", headers=h_prakash, json={
        "packet_id": "PKT-017", "adjusted_kw": 9.5, "adjusted_kwh": 404.33,
        "user_id": prakash_id, "reason": "Re-checked against clamp meter log",
    })
    assert r2.status_code == 201, r2.text
    r3 = client.post("/adjustments", headers=h_prakash, json={
        "packet_id": "PKT-017", "adjusted_kw": 9.8,
        "reason": "Final kW value; kwh_total remains from the previous entry",
    })
    assert r3.status_code == 201, r3.text
    rep2 = report(client, h_kavitha, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    t2 = rep2["totals"]
    assert t2["kwh"] == 7.85 and t2["adjustment_kwh"] == 1.5 and t2["raw_kwh"] == 6.35
    assert t2["cost"] == 68.2125 and t2["adjustment_cost"] == 13.875
    m09b = {m["machine_id"]: m for m in rep2["by_machine"]}["M09"]
    assert m09b["kwh"] == 4.33 and m09b["adjustment_kwh"] == 1.5
    assert m09b["by_tariff"]["normal"] == {"kwh": 2.165, "cost": 17.32}
    assert m09b["by_tariff"]["peak"] == {"kwh": 2.165, "cost": 22.7325}
    pkts = {p["packet_id"]: p for p in client.get("/api/packets", headers=h_kavitha).json()["packets"]}
    assert pkts["PKT-017"]["kw_actual"] == 9.8 and pkts["PKT-017"]["kwh_total_effective"] == 404.33
    assert pkts["PKT-017"]["kw_raw"] == 8.6 and pkts["PKT-017"]["kwh_total_raw"] == 402.83
    assert pkts["PKT-017"]["has_adjustment"] is True and pkts["PKT-017"]["adjusted_kw"] == 9.8 and pkts["PKT-017"]["adjusted_kwh"] == 404.33

    ledger = client.get("/adjustments", headers=h_kavitha).json()
    assert ledger["count"] == 3 and ledger["can_adjust"] is False
    by_id = {x["id"]: x for x in ledger["adjustments"]}
    assert by_id[1]["user"]["display_name"] == "Meenakshi" and by_id[1]["adjusted_kwh"] == 403.83
    assert by_id[3]["user"]["display_name"] == "Prakash" and by_id[3]["adjusted_kw"] == 9.8 and by_id[3]["adjusted_kwh"] is None

    # append-only triggers on the ledger
    conn = raw_db()
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE manual_adjustments SET adjusted_kw = 99 WHERE id = 1")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM manual_adjustments WHERE id = 1")
    conn.close()


def test_adjustments_change_idle_state_waste_and_alerts(client):
    h_kav = login(client, "kavitha", "4444")
    h_meena = login(client, "meenakshi", "3333")

    # M07 Surface Grinder (idle 0.10–0.90 kW, rated 7.5): 4 idle readings every 10 min
    ingest(client, [
        pkt("I-01", "EM-07A", "2026-11-10T06:00:00+05:30", 0.50, 10.00),
        pkt("I-02", "EM-07A", "2026-11-10T06:10:00+05:30", 0.50, 10.04),
        pkt("I-03", "EM-07A", "2026-11-10T06:20:00+05:30", 0.50, 10.08),
        pkt("I-04", "EM-07A", "2026-11-10T06:30:00+05:30", 0.50, 10.12),
    ])
    idle_alerts = alerts(client, h_kav, type="IDLE_LONG")
    assert len(idle_alerts) == 1 and idle_alerts[0]["machine_id"] == "M07"

    # /reports/shifts: Shift A (06:00–06:30), Cell C2, top waster M07, idle waste 0.12 kWh / Rs 0.96
    sh = client.get("/reports/shifts", headers=h_kav, params={"from": SAMPLE_DAY, "to": SAMPLE_DAY}).json()
    sa = {(s["date"], s["shift"]): s for s in sh["by_shift"]}[(SAMPLE_DAY, "A")]
    assert sa["kwh"] == 0.12 and sa["cost"] == 0.96
    assert sa["idle_kwh"] == 0.12 and sa["idle_cost"] == 0.96
    assert sa["idle_waste_kwh"] == 0.12 and sa["idle_waste_cost"] == 0.96
    assert sa["faults"] == 0
    assert len(sa["top_wasters"]) == 1
    w = sa["top_wasters"][0]
    assert (w["rank"], w["machine_id"], w["cell"], w["idle_kwh"], w["idle_cost"], w["kwh"], w["cost"]) == (1, "M07", "C2", 0.12, 0.96, 0.12, 0.96)
    c2 = {c["cell"]: c for c in sh["by_cell"]}["C2"]
    assert c2["idle_waste_kwh"] == 0.12 and c2["idle_waste_cost"] == 0.96 and c2["top_wasters"][0]["machine_id"] == "M07"

    # maintenance corrects I-02 to a Cutting kW (4.0): raw packet unchanged, state/alerts/energy follow
    r = client.post("/adjustments", headers=h_meena, json={
        "packet_id": "I-02", "adjusted_kw": 4.0, "adjusted_kwh": 10.04,
        "reason": "Spindle was cutting; clamp meter had stuck relay contact",
    })
    assert r.status_code == 201, r.text
    assert r.json()["alerts_sync"]["removed"] == 1  # stale unacknowledged IDLE_LONG removed

    # after correction: I-02 is Cutting, so idle runs are [I-01] and [I-03, I-04] (10 min) => no IDLE_LONG
    assert alerts(client, h_kav, type="IDLE_LONG") == []
    rep = report(client, h_kav, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    m07 = {m["machine_id"]: m for m in rep["by_machine"]}["M07"]
    assert m07["kwh"] == 0.12 and m07["raw_kwh"] == 0.12
    # Only interval I-03 -> I-04 (10 min, both readings Idle) counts as idle waste: 0.04 kWh / Rs 0.32
    assert m07["idle_kwh"] == 0.04 and m07["idle_cost"] == 0.32
    assert rep["top_wasters_period"][0]["machine_id"] == "M07" and rep["top_wasters_period"][0]["idle_kwh"] == 0.04
    assert rep["top_wasters_period"][0]["rank"] == 1

    # latest machine state is still Idle from I-04; adjust I-04 to Off kW (0.05) -> machine becomes Off
    r = client.post("/adjustments", headers=h_meena, json={
        "packet_id": "I-04", "adjusted_kw": 0.05,
        "reason": "Machine was switched off after job; meter showed standby draw",
    })
    assert r.status_code == 201
    machines = {m["machine_id"]: m for m in client.get("/api/machines", headers=h_kav).json()["machines"]}
    assert machines["M07"]["state"] == "off" and machines["M07"]["kw"] == 0.05 and machines["M07"]["has_adjustment"] is True
    rep2 = report(client, h_kav, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    m07b = {m["machine_id"]: m for m in rep2["by_machine"]}["M07"]
    assert m07b["idle_kwh"] == 0.0  # I-03 -> I-04 is no longer a both-Idle interval
    # raw readings still intact in the raw log
    pkts = {p["packet_id"]: p for p in client.get("/api/packets", headers=h_kav).json()["packets"]}
    assert pkts["I-02"]["kw_raw"] == 0.5 and pkts["I-02"]["kw_actual"] == 4.0 and pkts["I-04"]["kw_raw"] == 0.5


# --------------------------------------------------------------------------- 9. RBAC + ack + auth
def test_rbac_acknowledgement_and_auth(client):
    load_sample(client)
    # unauthenticated access rejected (no bearer token and no session cookie)
    client.cookies.clear()
    assert client.get("/api/reports").status_code == 401
    assert client.get("/api/alerts").status_code == 401
    assert client.get("/api/machines").status_code == 401

    h_kavitha = login(client, "kavitha", "4444")
    h_ramesh = login(client, "ramesh", "1111")
    h_anitha = login(client, "anitha", "2222")

    # manager is read-only for alerts
    res = client.get("/api/alerts?status=open", headers=h_kavitha).json()
    assert res["can_ack"] is False and len(res["alerts"]) == 1
    alert_id = res["alerts"][0]["id"]
    assert client.post(f"/api/alerts/{alert_id}/ack", headers=h_kavitha, json={"rca_note": "x"}).status_code == 403

    # supervisor acknowledges with RCA note; who + why + when stored
    r = client.post(f"/api/alerts/{alert_id}/ack", headers=h_ramesh, json={"rca_note": "EM-05A probe loose after swap; EM-05B fitted at 10:00"})
    assert r.status_code == 200, r.text
    a = r.json()
    assert a["status"] == "acknowledged"
    assert a["acknowledged_by"]["display_name"] == "Ramesh"
    assert a["rca_note"] == "EM-05A probe loose after swap; EM-05B fitted at 10:00"
    assert a["acknowledged_at_utc"]

    # second supervisor cannot overwrite the RCA record
    assert client.post(f"/api/alerts/{alert_id}/ack", headers=h_anitha, json={"rca_note": "other"}).status_code == 409
    assert client.post("/api/alerts/99999/ack", headers=h_ramesh, json={}).status_code == 404

    # open filter is now empty, acknowledged filter has it
    assert client.get("/api/alerts?status=open", headers=h_kavitha).json()["alerts"] == []
    acked = client.get("/api/alerts?status=acknowledged", headers=h_kavitha).json()["alerts"]
    assert len(acked) == 1 and acked[0]["rca_note"].startswith("EM-05A probe loose")

    # ack without a note is allowed; note stays empty
    ingest(client, [pkt("T-01", "EM-01A", "2026-11-10T20:00:00+05:30", 6.0, 1250.0)])
    # logout invalidates token
    assert client.post("/api/logout", headers=h_ramesh).status_code == 200
    assert client.get("/api/me", headers=h_ramesh).status_code == 401


# --------------------------------------------------------------------------- 10. meter swap API + CT multiplier
def test_swap_meter_api_conflicts_and_ct_multiplier(client):
    load_sample(client)
    h_meena = login(client, "meenakshi", "3333")
    h_ramesh = login(client, "ramesh", "1111")
    h_kav = login(client, "kavitha", "4444")

    # supervisor forbidden
    body = {"new_meter_id": "EM-05C", "effective_from": "2026-11-10T11:00:00+05:30", "ct_multiplier": 1.5, "note": "Second swap"}
    assert client.post("/api/machines/M05/swap-meter", headers=h_ramesh, json=body).status_code == 403

    r = client.post("/api/machines/M05/swap-meter", headers=h_meena, json=body)
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["assignment"]["meter_id"] == "EM-05C" and out["assignment"]["ct_multiplier"] == 1.5
    assert len(out["closed_assignment_ids"]) == 1

    assigns = client.get("/api/assignments", headers=h_kav).json()["assignments"]
    m05 = sorted([a for a in assigns if a["machine_id"] == "M05"], key=lambda x: x["valid_from_utc"])
    assert [a["meter_id"] for a in m05] == ["EM-05A", "EM-05B", "EM-05C"]
    assert m05[1]["valid_to_utc"] == "2026-11-10T05:30:00.000000Z"  # 11:00 IST closed
    assert m05[2]["valid_from_utc"] == "2026-11-10T05:30:00.000000Z" and m05[2]["is_open_ended"]

    # new meter EM-05C with ct_multiplier 1.5: actual kW = raw*1.5, energy delta = raw delta*1.5
    ingest(client, [
        pkt("C-01", "EM-05C", "2026-11-10T11:05:00+05:30", 6.0, 2.00),  # actual 9.0 kW
        pkt("C-02", "EM-05C", "2026-11-10T11:15:00+05:30", 6.0, 3.00),  # delta 1.0 * 1.5 = 1.5 kWh
    ])
    rep = report(client, h_kav, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    m05r = {m["machine_id"]: m for m in rep["by_machine"]}["M05"]
    assert m05r["kwh"] == 1.5 and m05r["cost"] == 12.0  # Shift A Normal @ 8.00
    machines = {m["machine_id"]: m for m in client.get("/api/machines", headers=h_kav).json()["machines"]}
    assert machines["M05"]["kw"] == 9.0 and machines["M05"]["state"] == "cutting"

    # conflict: EM-05C is already mapped to M05 after 11:00 -> cannot map it to M06 at 12:00
    conflict = {"new_meter_id": "EM-05C", "effective_from": "2026-11-10T12:00:00+05:30", "ct_multiplier": 1.0, "note": "bad"}
    assert client.post("/api/machines/M06/swap-meter", headers=h_meena, json=conflict).status_code == 409
    # unknown machine -> 404, bad multiplier -> 400
    assert client.post("/api/machines/M99/swap-meter", headers=h_meena, json=body).status_code == 404
    assert client.post("/api/machines/M05/swap-meter", headers=h_meena, json=dict(body, new_meter_id="EM-05D", ct_multiplier=0)).status_code == 400


# --------------------------------------------------------------------------- 11. ingest validation + unmapped
def test_ingest_validation_faults_unmapped_and_naive_timestamps(client):
    h = login(client, "prakash", "5555")
    res = ingest(client, [
        {"packet_id": "V-1", "meter_id": "EM-01A", "ts": "not-a-time", "kw": 1.0, "kwh_total": 1.0},
        42,
        {"packet_id": "V-2", "ts": "2026-11-10T06:00:00+05:30", "kw": 1.0, "kwh_total": 1.0},
        {"meter_id": "EM-01A", "ts": "2026-11-10T06:00:00+05:30", "kw": 1.0, "kwh_total": 1.0},
        {"packet_id": "V-3", "meter_id": "EM-01A", "ts": "2026-11-10T06:00:00+05:30", "kw": None, "kwh_total": 5.0},
        {"packet_id": "V-4", "meter_id": "EM-01A", "ts": "2026-11-10T06:00:00+05:30", "kw": 5.0, "kwh_total": None},
        {"packet_id": "V-5", "meter_id": "EM-01A", "ts": "2026-11-10T06:00:00+05:30", "kw": -999.0, "kwh_total": 5.0},
        {"packet_id": "V-6", "meter_id": "EM-99Z", "ts": "2026-11-10T06:00:00+05:30", "kw": 5.0, "kwh_total": 100.0},
        {"packet_id": "V-7", "meter_id": "EM-02A", "ts": "2026-11-10T06:00:00", "kw": 5.0, "kwh_total": 200.0},  # naive -> IST
        {"packet_id": "V-8", "meter_id": "EM-02A", "ts": "2026-11-10T06:10:00+05:30", "kw": 5.0, "kwh_total": 201.0},
    ])
    s = res["summary"]
    assert s == {"received": 10, "accepted": 3, "fault": 3, "duplicate": 0, "invalid": 4}

    # malformed top-level bodies rejected
    assert client.post("/api/ingest", content="{not json", headers={"Content-Type": "application/json"}).status_code == 400
    assert client.post("/api/ingest", json="hello").status_code == 400

    packets = {p["packet_id"]: p for p in client.get("/api/packets", headers=h).json()["packets"]}
    assert packets["V-7"]["ts_utc"] == "2026-11-10T00:30:00.000000Z"  # 06:00 IST == 00:30 UTC
    assert packets["V-6"]["machine_id"] is None and packets["V-6"]["status"] == "ok"

    q = client.get("/api/quality", headers=h).json()
    assert q["summary"]["unmapped_packets"] == 1
    assert q["summary"]["fault_packets"] == 3
    assert q["summary"]["invalid_receipts"] == 4

    # report: only V-7 -> V-8 on M02 counts: 1.0 kWh @ Normal Shift A; faults/unmapped excluded
    rep = report(client, h, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    assert rep["totals"]["kwh"] == 1.0 and rep["totals"]["cost"] == 8.0 and rep["totals"]["faults"] == 3
    m02 = {m["machine_id"]: m for m in rep["by_machine"]}["M02"]
    assert m02["kwh"] == 1.0

    # fault episodes raise METER_FAULT alerts; unmapped packets do not
    fault_alerts = alerts(client, h, type="METER_FAULT")
    assert len(fault_alerts) == 1 and fault_alerts[0]["machine_id"] == "M01"
    assert fault_alerts[0]["details"]["fault_count"] == 3


# --------------------------------------------------------------------------- 12. duplicate with differing payload keeps first copy
def test_duplicate_packet_id_with_different_payload_keeps_first_copy(client):
    h = login(client, "prakash", "5555")
    ingest(client, [pkt("D-1", "EM-01A", "2026-11-10T06:00:00+05:30", 5.0, 100.0)])
    res = ingest(client, [pkt("D-1", "EM-01A", "2026-11-10T06:00:00+05:30", 9.9, 999.0)])
    assert res["summary"]["duplicate"] == 1 and res["summary"]["accepted"] == 0
    assert "payload mismatch" in res["results"][0]["detail"]
    packets = client.get("/api/packets", headers=h).json()["packets"]
    assert len(packets) == 1 and packets[0]["kw_raw"] == 5.0 and packets[0]["kwh_total_raw"] == 100.0
    q = client.get("/api/quality", headers=h).json()
    assert q["duplicates"][0]["detail"] == "payload mismatch - first accepted copy kept"


# --------------------------------------------------------------------------- 13. /ingest + /alerts/{id}/ack + is_fault
def test_unprefixed_ingest_and_ack_routes_and_is_fault_column(client):
    h_ramesh = login(client, "ramesh", "1111")

    # single object on POST /ingest (no /api prefix)
    r = client.post("/ingest", json=pkt("R-01", "EM-02A", "2026-11-10T07:00:00+05:30", 6.0, 100.0))
    assert r.status_code == 200, r.text
    assert r.json()["summary"]["accepted"] == 1

    # array on POST /ingest: duplicate, valid pair, and faults (kw == -999 / kwh_total == null / kw null)
    r = client.post("/ingest", json=[
        pkt("R-01", "EM-02A", "2026-11-10T07:00:00+05:30", 6.0, 100.0),       # duplicate
        pkt("R-02", "EM-02A", "2026-11-10T07:10:00+05:30", 6.0, 101.0),       # valid
        pkt("F-01", "EM-01A", "2026-11-10T07:00:00+05:30", -999.0, 1300.0),    # kw == -999
        pkt("F-02", "EM-01A", "2026-11-10T07:05:00+05:30", 6.0, None),         # kwh_total == null
        pkt("F-03", "EM-03A", "2026-11-10T07:05:00+05:30", None, 50.0),        # kw null
    ])
    assert r.status_code == 200, r.text
    assert r.json()["summary"] == {"received": 5, "accepted": 1, "fault": 3, "duplicate": 1, "invalid": 0}

    # re-sending is idempotent
    again = client.post("/ingest", json=pkt("R-02", "EM-02A", "2026-11-10T07:10:00+05:30", 6.0, 101.0)).json()
    assert again["summary"]["accepted"] == 0 and again["summary"]["duplicate"] == 1

    # is_fault column stored as 1 for faults, 0 for valid packets
    conn = raw_db()
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(raw_packets)").fetchall()}
    assert "is_fault" in cols
    flags = {
        r["packet_id"]: (r["is_fault"], r["status"])
        for r in conn.execute("SELECT packet_id, is_fault, status FROM raw_packets").fetchall()
    }
    conn.close()
    assert flags == {
        "R-01": (0, "ok"),
        "R-02": (0, "ok"),
        "F-01": (1, "fault"),
        "F-02": (1, "fault"),
        "F-03": (1, "fault"),
    }
    packets = {p["packet_id"]: p for p in client.get("/api/packets", headers=h_ramesh).json()["packets"]}
    assert packets["F-01"]["is_fault"] is True and packets["R-02"]["is_fault"] is False

    # faults stored but excluded from energy math: only R-01 -> R-02 counts (1.0 kWh on M02, Normal, Shift A)
    rep = report(client, h_ramesh, **{"from": SAMPLE_DAY, "to": SAMPLE_DAY})
    assert rep["totals"]["kwh"] == 1.0 and rep["totals"]["cost"] == 8.0
    assert rep["totals"]["faults"] == 3
    m02 = {m["machine_id"]: m for m in rep["by_machine"]}["M02"]
    assert m02["kwh"] == 1.0 and m02["cost"] == 8.0
    assert {m["machine_id"]: m for m in rep["by_machine"]}["M01"]["kwh"] == 0.0

    # METER_FAULT episodes raised for mapped fault packets (M01: F-01+F-02 contiguous; M03: F-03)
    fault_alerts = alerts(client, h_ramesh, type="METER_FAULT")
    assert sorted(a["machine_id"] for a in fault_alerts) == ["M01", "M03"]
    m01_alert = [a for a in fault_alerts if a["machine_id"] == "M01"][0]
    assert m01_alert["details"]["fault_count"] == 2

    # POST /alerts/{id}/ack (no /api prefix) saves user_id and rca_note
    rca = "operator left coolant pump on during tea break"
    r = client.post(f"/alerts/{m01_alert['id']}/ack", headers=h_ramesh, json={"rca_note": rca})
    assert r.status_code == 200, r.text
    acked = r.json()
    assert acked["status"] == "acknowledged"
    assert acked["rca_note"] == rca
    assert acked["acknowledged_by"]["username"] == "ramesh"
    assert acked["acknowledged_at_utc"]

    conn = raw_db()
    row = conn.execute(
        """SELECT a.acknowledged_by, a.rca_note, u.username
           FROM alerts a JOIN users u ON u.id = a.acknowledged_by WHERE a.id = ?""",
        (m01_alert["id"],),
    ).fetchone()
    conn.close()
    assert row["username"] == "ramesh"
    assert row["acknowledged_by"] == acked["acknowledged_by"]["id"]
    assert row["rca_note"] == rca

    # manager still cannot ack through the unprefixed route
    h_kav = login(client, "kavitha", "4444")
    m03_alert = [a for a in fault_alerts if a["machine_id"] == "M03"][0]
    assert client.post(f"/alerts/{m03_alert['id']}/ack", headers=h_kav, json={"rca_note": "x"}).status_code == 403


# --------------------------------------------------------------------------- 14. schema migration
def test_existing_db_migrates_is_fault_column_without_breaking_append_only(tmp_path, monkeypatch):
    db = tmp_path / "legacy.db"
    monkeypatch.setenv("CNC_DB_PATH", str(db))
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE raw_packets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            packet_id TEXT NOT NULL UNIQUE,
            meter_id TEXT NOT NULL,
            ts_utc TEXT NOT NULL,
            ts_raw TEXT NOT NULL,
            kw_raw REAL,
            kwh_total_raw REAL,
            status TEXT NOT NULL CHECK (status IN ('ok','fault')),
            fault_reason TEXT,
            received_at TEXT NOT NULL,
            raw_json TEXT NOT NULL
        );
        INSERT INTO raw_packets (packet_id, meter_id, ts_utc, ts_raw, kw_raw, kwh_total_raw, status, fault_reason, received_at, raw_json)
        VALUES
          ('OLD-1','EM-01A','2026-11-10T00:30:00.000000Z','2026-11-10T06:00:00+05:30',5.0,100.0,'ok',NULL,'2026-11-10T00:30:00.000000Z','{}'),
          ('OLD-2','EM-01A','2026-11-10T00:35:00.000000Z','2026-11-10T06:05:00+05:30',-999.0,NULL,'fault','kw fault sentinel (-999)','2026-11-10T00:35:00.000000Z','{}');

        -- legacy window-based adjustments ledger (old schema, before packet corrections)
        CREATE TABLE manual_adjustments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            machine_id TEXT NOT NULL,
            start_utc TEXT NOT NULL,
            end_utc TEXT NOT NULL,
            kwh_delta REAL NOT NULL,
            reason TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TRIGGER manual_adjustments_no_update BEFORE UPDATE ON manual_adjustments
        BEGIN SELECT RAISE(ABORT, 'manual_adjustments is append-only: UPDATE is forbidden'); END;
        INSERT INTO manual_adjustments (machine_id, start_utc, end_utc, kwh_delta, reason, user_id, created_at)
        VALUES ('M09','2026-11-10T12:20:00.000000Z','2026-11-10T12:40:00.000000Z',2.0,'legacy row','3','2026-11-10T12:00:00.000000Z');
        """
    )
    conn.commit()
    conn.close()

    init_db()  # adds is_fault + backfill, replaces the legacy ledger and keeps append-only triggers

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(raw_packets)").fetchall()}
    assert "is_fault" in cols
    flags = {r["packet_id"]: r["is_fault"] for r in conn.execute("SELECT packet_id, is_fault FROM raw_packets").fetchall()}
    assert flags == {"OLD-1": 0, "OLD-2": 1}
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE raw_packets SET is_fault = 0 WHERE packet_id = 'OLD-2'")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM raw_packets WHERE packet_id = 'OLD-2'")

    # legacy ledger rows are archived, not deleted; the live ledger has the packet-correction shape
    adj_cols = {r["name"] for r in conn.execute("PRAGMA table_info(manual_adjustments)").fetchall()}
    assert {"packet_id", "adjusted_kw", "adjusted_kwh", "user_id", "reason"} <= adj_cols
    assert "kwh_delta" not in adj_cols
    legacy = conn.execute("SELECT kwh_delta, reason FROM manual_adjustments_legacy").fetchall()
    assert [(r["kwh_delta"], r["reason"]) for r in legacy] == [(2.0, "legacy row")]
    conn.close()

    # fresh writes to the new ledger work and remain append-only
    conn2 = sqlite3.connect(str(db))
    conn2.execute("PRAGMA foreign_keys = ON")
    conn2.execute(
        """INSERT INTO manual_adjustments (packet_id, adjusted_kw, adjusted_kwh, user_id, reason, created_at)
           VALUES ('OLD-1', 6.0, 101.0, 3, 'post-migration correction', '2026-11-10T12:05:00.000000Z')"""
    )
    conn2.commit()
    with pytest.raises(sqlite3.DatabaseError):
        conn2.execute("UPDATE manual_adjustments SET adjusted_kw = 1 WHERE packet_id = 'OLD-1'")
    with pytest.raises(sqlite3.DatabaseError):
        conn2.execute("DELETE FROM manual_adjustments WHERE packet_id = 'OLD-1'")
    conn2.close()
