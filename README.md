# Unit-2 CNC Power & Energy Monitor

LAN-only system for the 12 CNC machines of Unit-2 (3 cells, clamp-on smart meters pushing JSON over HTTP).
It turns messy meter telemetry into **trustworthy alerts**, **per-shift / per-cell energy & ToD cost reports**,
**idle-waste rankings**, and an **auditable correction trail**.

* **Stack:** Python 3.11+ · FastAPI · SQLite (WAL) · vanilla JS/CSS single-page UI (no build step)
* **App URL:** <http://localhost:8080> · OpenAPI docs at <http://localhost:8080/docs>
* **No cloud:** no ThingSpeak / AWS / cloud MQTT — everything runs on one box, SQLite file `cnc_monitor.db`
* **Design docs:** [DESIGN.md](DESIGN.md) · [ASSUMPTIONS.md](ASSUMPTIONS.md) · [DECISIONS.md](DECISIONS.md) · [PROMPTS.md](PROMPTS.md)

---

## 1. Run it

### Option A — Python + venv (primary, tested path)

```bash
# from the project root
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8080
```

Open <http://localhost:8080>. On first start the app creates and seeds `./cnc_monitor.db`
(users, 12 machines, 13 time-bounded meter assignments). Nothing else is required.
Set `CNC_DB_PATH` to put the SQLite file elsewhere.

### Option B — Docker Compose (convenience; optional)

```bash
docker compose up -d --build
```

Runs the same app on port `8080` with SQLite persisted on the named volume `cnc_data`
(`CNC_DB_PATH=/var/lib/cnc/cnc_monitor.db`), restart `unless-stopped`, and a healthcheck
on `/api/health`. Docker was not installed on the machine where this was built, so the
venv path above is the one that was executed and tested end-to-end.

### Load the sample feed

Either click **Load sample feed** on the Dashboard, or:

```bash
python scripts/load_sample.py
# or
curl -s -X POST http://localhost:8080/api/sample/load
```

Loading is **idempotent**: the 12 receipts become 10 accepted + 1 fault + 1 duplicate on the first
run; every later run reports 12 duplicates and adds nothing. To push a custom feed file (tolerates
`//` trailing comments like the brief's sample):

```bash
python scripts/load_sample.py --file path/to/feed.json     # POSTs to /ingest
```

Any gateway/simulator can push directly to **`POST /ingest`** (single packet or JSON array;
`/api/ingest` is kept as an alias):

```bash
curl -s -X POST http://localhost:8080/ingest \
  -H 'Content-Type: application/json' \
  -d '{"packet_id":"PKT-101","meter_id":"EM-05B","ts":"2026-11-10T10:15:00+05:30","kw":9.0,"kwh_total":5.00}'

curl -s -X POST http://localhost:8080/ingest \
  -H 'Content-Type: application/json' \
  -d '[{"packet_id":"PKT-102","meter_id":"EM-05B","ts":"2026-11-10T04:45:00Z","kw":9.0,"kwh_total":6.00}]'
# each response lists every packet's outcome: accepted | fault | duplicate | invalid, plus alerts_sync
```

* `Z` and `+05:30` timestamps are both normalized to UTC (naive timestamps are treated as IST).
* Duplicate `packet_id`s are ignored idempotently (first accepted copy wins; every receipt is logged).
* Fault packets (`kw == -999`, `kwh_total == null`, or missing/non-numeric/negative values) are stored
  in `raw_packets` with **`is_fault = 1`** and are excluded from all energy math.

`/ingest` and `/api/sample/load` are open on the trusted plant LAN by default. Set
`INGEST_API_KEY` to require `X-Ingest-Key: <value>` on both.

---

## 2. Accounts and roles

| Name | Username | PIN | Role | Can do |
|---|---|---|---|---|
| Ramesh | `ramesh` | `1111` | `supervisor` | View everything · **acknowledge alerts with RCA note** |
| Anitha | `anitha` | `2222` | `supervisor` | Same as Ramesh |
| Meenakshi | `meenakshi` | `3333` | `maintenance` | View · acknowledge alerts · **append adjustments** · **swap/assign meters** |
| Kavitha | `kavitha` | `4444` | `manager` | **Read-only** reports, dashboard, alerts, quality, ledger, mapping |
| Prakash | `prakash` | `5555` | `it_admin` | Everything (ack, adjustments, meter mapping) |

Login: `POST /api/login` with `{"username":"kavitha","pin":"4444"}` returns a bearer token (and
sets an HttpOnly session cookie). Send `Authorization: Bearer <token>` on all other endpoints
except ingest/health/sample-load. PINs are stored as PBKDF2-SHA256 hashes, never plaintext.

```bash
TOKEN=$(curl -s -X POST http://localhost:8080/api/login -H 'Content-Type: application/json' \
  -d '{"username":"kavitha","pin":"4444"}' | python -c "import sys,json;print(json.load(sys.stdin)['token'])")
curl -s "http://localhost:8080/api/reports?from=2026-11-10&to=2026-11-10" -H "Authorization: Bearer $TOKEN"
```

---

## 3. What the UI gives each stakeholder

| Tab | What you see |
|---|---|
| **Dashboard** | Live per-machine state **Cutting / Idle / Off** (with kW vs dual thresholds bar, meter, last reading time, idle duration, open alerts) grouped by Cell C1/C2/C3, plus latest-day kWh, cost, idle waste and open-alert KPIs. Polls every 15 s and only re-renders when data changed. |
| **Alerts** | Episode alerts: `OVERLOAD` (above rated max for **strictly > 10 s**; 8 s startup spikes are ignored), `IDLE_LONG` (> 15 min idle), `TRIP` (odometer reset), `METER_FAULT`. Supervisors/maintenance/IT can **Acknowledge** with an RCA note; who/when/note are saved permanently. Filter Open / Acknowledged / All. |
| **Reports** | Date / Day or Week (Mon–Sun) / Shift / Cell filters. Total kWh, cost, idle waste (kWh + ₹), faults, adjustments; **Peak / Normal / Off-Peak** breakdown; **Top 3 energy-wasting machines** for the period/week and per shift; per-shift, per-cell and per-machine tables. |
| **Data Quality** | Unique vs received packets, faults (raw retained, excluded from kWh), duplicates, out-of-order arrivals, **suppressed transient spikes**, odometer resets, raw packet log with flags, meter health. |
| **Adjustments** | Append-only manual corrections ledger (± kWh, window, reason, who, when) and an append form for maintenance/IT. Folded into reports and ToD buckets. |
| **Meter Mapping** | Time-bounded `meter_assignments` incl. M05 `EM-05A → EM-05B` at 10:00 IST on 2026-11-10, `ct_multiplier`, and a swap form for maintenance/IT (closes the old mapping, opens the new one, prevents conflicts). |

API docs (Swagger UI) are at `/docs`.

---

## 4. Sample feed walkthrough — expected results

`data/sample_feed.json` is the brief's 12 receipts (14 raw rows minus comments): 10 valid packets,
1 duplicate `PKT-003`, 1 fault `PKT-010`, out-of-order UTC packets `PKT-013`/`PKT-015`, the 8-second
spike `PKT-004` → `PKT-005`, the M05 swap `EM-05A` → `EM-05B`, and `PKT-016` → `PKT-017` crossing 18:00.

For **2026-11-10** the reports show:

| Metric | Value |
|---|---|
| Total energy | **6.35 kWh** (M01 1.62 + M06 1.90 + M09 2.83) |
| Total cost | **₹54.3375** (UI: ₹54.34) |
| Normal 06–18 | 4.935 kWh · ₹39.48 |
| Peak 18–22 | 1.415 kWh · ₹14.8575 |
| Off-Peak 22–06 | 0 kWh · ₹0 |
| Shift A | 3.52 kWh · ₹28.16 · 1 fault |
| Shift B | 2.83 kWh · ₹26.1775 (Normal 1.415 + Peak 1.415) |
| Cell C1 / C2 / C3 | 1.62 / ₹12.96 · 1.90 / ₹15.20 · 2.83 / ₹26.1775 |
| Fault packets | 1 (`PKT-010`, retained, excluded from kWh) |
| Duplicate receipts | 1 (`PKT-003`, ignored by `packet_id`) |
| Out-of-order receipts | 1 (`PKT-015` arrived after `PKT-013`, processed as 13:45→13:55 IST) |
| Suppressed spikes | 1 (`PKT-004` 17.50 kW, next reading 8 s later → not > 10 s, **no overload alert**) |
| Odometer resets | 0 |
| Alerts raised | 1 `METER_FAULT` on M05 (`PKT-010`); no OVERLOAD / IDLE_LONG / TRIP |
| M05 kWh | 0.00 — EM-05A and EM-05B are never chained; each has a single valid reading, so no delta exists yet |

M09 boundary split (`PKT-016` 17:50, 400.00 → `PKT-017` 18:10, 402.83, Δ = 2.83 kWh):
10 min Normal @ ₹8.00 = 1.415 kWh → ₹11.32, and 10 min Peak @ ₹10.50 = 1.415 kWh → ₹14.8575.

Everything listed above is asserted by `tests/test_invariants.py` (plus reset/trip, idle > 15 min,
sustained overload, week/shift-C attribution, adjustment folding, RBAC, append-only triggers).

---

## 5. Key API endpoints

| Method & path | Auth | Purpose |
|---|---|---|
| `POST /api/login` · `POST /api/logout` · `GET /api/me` | – / token | Session (bearer token + cookie) |
| `POST /ingest` (alias `/api/ingest`) | LAN-open / `X-Ingest-Key` | Ingest single packet `{packet_id, meter_id, ts, kw, kwh_total}` or JSON array; dedupe by `packet_id`; stores faults with `is_fault = 1`; returns per-packet outcome + alert sync counts |
| `POST /api/sample/load` | LAN-open / `X-Ingest-Key` | Idempotently load bundled sample feed |
| `GET /api/machines` | any user | Latest state/kW/meter/alerts per machine + summary + latest data day |
| `GET /api/alerts?status=open\|acknowledged\|all&type=&machine_id=` | any user | List alerts with ack + RCA |
| `POST /alerts/{id}/ack` (alias `/api/alerts/{id}/ack`) | supervisor, maintenance, it_admin | Body `{"rca_note": "..."}`; saves `acknowledged_by` (user id), timestamp and `rca_note`; second ack → 409 |
| `GET /api/reports?from=&to=&shift=&cell=` | any user | Totals, ToD breakdown, per-shift (top 3 wasters each), per-cell, per-machine, period top 3, fault counts, adjustments |
| `GET /api/quality` · `GET /api/packets?status=&limit=` | any user | Data quality diagnostics + raw packet log |
| `GET /api/adjustments` · `POST /api/adjustments` | any user / maintenance, it_admin | Append-only correction ledger (machine_id, start, end, kwh_delta, reason) |
| `GET /api/assignments` · `POST /api/machines/{id}/swap-meter` | any user / maintenance, it_admin | Time-bounded meter mapping + CT multiplier; closes old, opens new, 409 on meter conflict |
| `GET /api/health` | – | Liveness |

Examples:

```bash
# Acknowledge alert 1 with an RCA note as Ramesh (unprefixed gateway-facing route)
curl -s -X POST http://localhost:8080/alerts/1/ack \
  -H "Authorization: Bearer $RAMESH_TOKEN" -H 'Content-Type: application/json' \
  -d '{"rca_note":"operator left coolant pump on during tea break"}'

# Append a correction as Meenakshi (+2 kWh over the 17:50–18:10 window on M09)
curl -s -X POST http://localhost:8080/api/adjustments \
  -H "Authorization: Bearer $MEENAKSHI_TOKEN" -H 'Content-Type: application/json' \
  -d '{"machine_id":"M09","start":"2026-11-10T17:50:00+05:30","end":"2026-11-10T18:10:00+05:30","kwh_delta":2.0,"reason":"Meter under-read during voltage dip; verified with portable analyser"}'

# Swap M05 to a new meter from 11:00 IST with a CT multiplier (as Meenakshi)
curl -s -X POST http://localhost:8080/api/machines/M05/swap-meter \
  -H "Authorization: Bearer $MEENAKSHI_TOKEN" -H 'Content-Type: application/json' \
  -d '{"new_meter_id":"EM-05C","effective_from":"2026-11-10T11:00:00+05:30","ct_multiplier":1.0,"note":"second swap"}'
```

Timestamps without an offset are treated as IST; `Z` and `+05:30` are both accepted and converted
to UTC. `from`/`to` report filters are IST calendar dates (`YYYY-MM-DD`). If `from`/`to` are omitted,
the report defaults to the latest day that has telemetry.

### Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `CNC_DB_PATH` | `./cnc_monitor.db` | SQLite file location |
| `OVERLOAD_SUSTAIN_SECONDS` | `10` | Over-rated run must span **strictly more** than this many seconds to raise an `OVERLOAD` alert (8 s spikes ignored) |
| `IDLE_ALERT_MINUTES` | `15` | Idle span strictly greater than this raises `IDLE_LONG` |
| `INGEST_API_KEY` | unset (open on LAN) | If set, ingest/sample-load require `X-Ingest-Key` |
| `SESSION_HOURS` | `12` | Login session lifetime |

---

## 6. Tests

```bash
python -m pytest -q
```

14 tests in `tests/test_invariants.py` run against a fresh temporary SQLite DB each and cover:
seed data (users, 12 machines with exact thresholds, 13 assignments incl. M05 swap + `ct_multiplier`);
sample totals and idempotent reload; duplicate + out-of-order UTC ordering + fault exclusion;
append-only DB triggers on `raw_packets`, `ingest_log` and `manual_adjustments`; meter-swap isolation
and odometer reset (never negative, `TRIP` alert); ToD/shift boundary split, shift-C attribution and
filters; spike suppression at 8 s and at exactly 10 s vs sustained overload at 11 s and 65 s + ack/RCA
persistence on alert extension; idle threshold (> 15 min, not = 15) and idle-waste accounting;
adjustments folding + RBAC + validation; alert ack RBAC and auth; swap-meter API incl. conflicts and
CT multiplier; ingest validation, faults, unmapped meters and naive-timestamp handling; duplicate
`packet_id` with differing payload; unprefixed `POST /ingest` (single + array) and
`POST /alerts/{id}/ack` saving `user_id` + `rca_note`; `is_fault = 1` storage for `kw == -999` /
`kwh_total == null` with exclusion from energy; migration of a legacy DB to add `is_fault` while
keeping append-only triggers.

---

## 7. Project layout

```
app/
  main.py       FastAPI routes, RBAC, static SPA serving
  db.py         SQLite schema, append-only triggers, seed users/machines/assignments, PIN hashing
  analytics.py  interval allocation, ToD/shift split, idle waste, report engine, alerts, quality
  ingest.py     validation, fault classification, dedup, out-of-order detection, alert sync
  auth.py       bearer/cookie session lookup, role checks, ingest key
  timeutil.py   IST/UTC helpers, tariffs, shifts, boundary splitting, week range
  config.py     env-driven settings
  static/       index.html · styles.css · app.js (SPA, no build step)
data/sample_feed.json     clean JSON of the brief's sample feed
scripts/load_sample.py    HTTP loader for the sample or any JSON feed file
tests/test_invariants.py  pytest suite (14 tests)
DESIGN.md · ASSUMPTIONS.md · DECISIONS.md · PROMPTS.md
requirements.txt · Dockerfile · docker-compose.yml · .gitignore
```

## 8. Troubleshooting

* **Port 8080 already in use:** stop the other process or run `uvicorn app.main:app --port 8080`
  only after freeing it (the gateways and UI expect 8080).
* **Start fresh:** stop the server and delete `cnc_monitor.db` (plus `-wal`/`-shm`); the next start
  reseeds users/machines/mappings. With Docker: `docker compose down -v`.
* **`python` not found on Linux:** use `python3` / `python3 -m venv .venv`.
* **Load sample twice:** expected — second load reports all duplicates and changes nothing.
