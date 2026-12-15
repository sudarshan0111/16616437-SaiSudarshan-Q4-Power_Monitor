# DESIGN.md — Unit-2 CNC Power & Energy Monitor

## 1. Problem and conflicting stakeholder notes

Unit-2 has 12 CNC machines in 3 cells. Clamp-on smart meters push JSON packets through a
plant gateway over HTTP. We must turn messy telemetry into **trustworthy alerts**, **shift /
cell energy-cost reports**, and an **auditable correction trail** — entirely on the LAN.

The notes conflict in four places, and each conflict drives a design choice:

| Conflict | Who says what | Resolution |
|---|---|---|
| Alert sensitivity vs. alert storms | Ramesh wants idle/trip/overload alerts but "DO NOT flood my phone"; an 8-second spindle surge must not alert | Alerts are derived from **time-based episodes**, not single samples: overload needs strictly **> 10 s** above rated max (8 s spikes ignored), idle needs > 15 min, one alert per episode, never re-alerted. |
| Keeping bad data vs. trusting numbers | Meenakshi: faults (`-999`/`null`) must be excluded from kWh/peak reports but **not discarded**; raw readings immutable | Append-only `raw_packets` keeps every unique packet with a status and an `is_fault` flag (`1` for `kw == -999` or `kwh_total == null`, etc.). Reports filter `is_fault = 1` packets out of the raw log and surface `fault_count`. Corrections go into a **separate append-only ledger** folded in at query time. |
| Meter identity ≠ machine identity | EM-05A → EM-05B swapped on M05 at 10:00, CT ratio changed | Time-bounded `meter_assignments` `[valid_from, valid_to)` with a per-assignment `ct_multiplier`. Odometer deltas never chain across assignments. Machines aggregate across their assignments. |
| Simplicity vs. accuracy at boundaries | 17:50–18:10 crosses Normal → Peak; 21:50–22:10 crosses shift B → C | Each odometer interval is split at the union of IST tariff/shift boundaries and energy is allocated **pro-rata to time**, then priced per sub-interval's tariff and attributed to the sub-interval's shift. |

## 2. Architecture

```
Gateway --HTTP POST /ingest--> [FastAPI, port 8080]
                                     │
                     ┌───────────────┼────────────────┐
                     ▼               ▼                ▼
              raw_packets      ingest_log         alerts (materialised,
              (append-only)    (every receipt)    ack overlay)
                     │
      ┌──────────────┼─────────────────┐
      ▼              ▼                 ▼
 meter_assignments  manual_adjustments  machines / users
      └──────────────┴─────────────────┘
                     │  derived at query time (single analytics module)
                     ▼
        intervals → ToD/shift buckets → reports JSON → SPA (same origin)
```

* **Stack:** Python 3.13, FastAPI, SQLite (WAL) at `./cnc_monitor.db`, vanilla JS/CSS SPA served
  from `/`, no build step, no external services, no cloud MQTT/ThingSpeak/AWS.
* **Single analytics module** (`app/analytics.py`) is the only place that knows how to turn raw
  packets + assignments + adjustments into intervals, reports and alert candidates. Routes in
  `app/main.py` stay thin.
* **Why compute reports on the fly from the raw log?** Late and out-of-order packets then
  require no back-dated corrections or re-derivation jobs: the next report simply sorts by
  event time. The dataset is small (12 machines), so SQLite can do this in milliseconds.
* **Alerts** are recomputed for the affected machine on every ingest (and on mapping changes)
  and **upserted by `alert_key`**, so acknowledgement and RCA notes survive recomputation.

## 3. Data model (SQLite)

| Table | Purpose / key columns |
|---|---|
| `users` | `username` PK (lower-case), `display_name`, `pin_hash` (PBKDF2-SHA256 + salt), `role` (`supervisor`, `maintenance`, `manager`, `it_admin`) |
| `sessions` | Opaque bearer tokens with `user_id`, `expires_at` |
| `machines` | `machine_id` PK, `cell`, `machine_type`, `rated_max_kw`, `off_below_kw`, `idle_min_kw`, `idle_max_kw`, `cutting_min_kw`, `cutting_max_kw` |
| `meter_assignments` | `meter_id`, `machine_id`, `valid_from_utc`, `valid_to_utc` (NULL = open), `ct_multiplier`, `note`. Half-open interval; no overlapping assignments per meter or per machine |
| `raw_packets` | `packet_id` UNIQUE, `meter_id`, `ts_utc`, `ts_raw`, `kw_raw`, `kwh_total_raw`, `status` (`ok`/`fault`), **`is_fault`** (`1` = fault: `kw == -999` / `kwh_total == null` / missing or non-numeric / negative), `fault_reason`, `received_at`, `raw_json`. **Append-only enforced by SQLite triggers** |
| `ingest_log` | Every receipt attempt: `outcome` (`accepted`, `duplicate`, `fault`, `invalid`), `detail`, `out_of_order`, `received_at` — append-only |
| `alerts` | `alert_key` UNIQUE (`TYPE:machine:first_packet_id`), `machine_id`, `type`, `severity`, `started_at_utc`, `ended_at_utc`, `message`, `details_json`, `status`, `acknowledged_by`, `acknowledged_at`, `rca_note` |
| `manual_adjustments` | Append-only packet-correction ledger: `packet_id` (→ `raw_packets.packet_id`), `adjusted_kw`, `adjusted_kwh` (at least one non-null, both ≥ 0), `user_id`, `reason`, `created_at` |

All timestamps are stored in UTC. Plant-local reporting uses IST (fixed `+05:30`, no DST).

## 4. Core algorithms

### 4.1 Normalisation, idempotency, faults, ordering

* **Time:** ISO-8601 parsed to an aware UTC instant. `Z` and `+05:30` are equivalent; a naive
  timestamp is treated as IST (documented assumption). Example: `2026-11-10T08:25:00Z` =
  `13:55 IST`.
* **Duplicates:** `packet_id` is the idempotency key. The first accepted copy wins; later copies
  (including ones with different payloads) are logged as `duplicate` in `ingest_log` and do not
  alter raw data.
* **Faults:** `kw` missing/non-numeric or `≤ -999`, or `kwh_total` missing/non-numeric ⇒ stored
  with `status = 'fault'`, counted per machine/meter, excluded from every kWh/peak/cost/waste
  calculation, and surfaced as a `METER_FAULT` alert episode.
* **Ordering:** energy intervals are built from packets sorted by `ts_utc`, never by arrival
  order. PKT-013 (08:25Z) arriving before PKT-015 (08:15Z) still produces a positive
  13:45 → 13:55 IST interval.

### 4.2 Energy from the odometer (`kwh_total`)

For consecutive valid readings **on the same assignment** (same meter during one mapping):

```
dt   = ts2 - ts1
if kwh2 >= kwh1:  ΔkWh = kwh2 - kwh1          # normal odometer delta
else:             ΔkWh = kwh2                  # reset: breaker trip set counter to 0
```

A reset yields a **TRIP** alert and never a negative value. Two different meters are never
chained: M05's EM-05A (last valid 510.40 at 09:30, fault at 09:45) and EM-05B (0.45 at 10:05)
each have a single reading in the sample feed, so M05 reports 0.00 kWh rather than the nonsense
`0.45 − 510.40`. The next EM-05B reading will create a clean delta from 0.45 onward.
Faults are skipped entirely (no interpolation across them).

### 4.3 Interval allocation across tariff and shift boundaries

The IST tariff boundaries are 06:00, 18:00, 22:00; shift boundaries are 06:00, 14:00, 22:00.
The union is `{06:00, 14:00, 18:00, 22:00}` IST. An odometer interval `[t1, t2)` is cut at any
of those boundaries inside it; each sub-interval gets

```
energy_i = ΔkWh * duration_i / duration_total
cost_i   = energy_i * tariff_rate(sub-interval)
```

Worked sample (PKT-016 → PKT-017, M09, 17:50 → 18:10 IST, Δ = 2.83 kWh):

* 17:50–18:00, 10 min, Normal (₹8.00): 1.415 kWh → ₹11.32
* 18:00–18:10, 10 min, Peak (₹10.50): 1.415 kWh → ₹14.8575
* total 2.83 kWh, ₹26.1775

Shifts (IST): A 06:00–14:00, B 14:00–22:00, C 22:00–06:00. Shift C is attributed to the date
on which it started (so 2026-11-11T00:30 IST belongs to **2026-11-10 shift C**).

### 4.4 Machine state and idle waste

For actual kW (after `ct_multiplier`): `Off` if `kw < off_below_kw`; `Idle` if
`off_below_kw ≤ kw ≤ idle_max_kw`; `Cutting` if `kw > idle_max_kw` (values above
`rated_max_kw` are Cutting **and** overload candidates).

**Idle waste** is energy in sub-intervals whose two bracketing valid readings are *both* Idle.
A transition interval (idle → cutting) is deliberately not counted as waste: in the sample,
M01 reads 0.85 kW at 06:00 and 6.20 kW at 06:10, and counting that interval as idle would
claim 1.05 kWh of "waste" while the odometer says the machine averaged 6.3 kW. Cost of idle
waste uses the tariff of each sub-interval.

### 4.5 Alerts (anti-storm rules)

| Type | Trigger | One alert per… |
|---|---|---|
| `OVERLOAD` | Contiguous valid readings with `kw > rated_max_kw` whose span is **strictly > 10 s** (env `OVERLOAD_SUSTAIN_SECONDS`, default 10). A single over-limit sample never alerts; an 8 s startup spike or a run exactly 10 s apart never alerts (PKT-004, 17.5 kW with 6.10 kW 8 s later, is recorded as a *suppressed spike*). An 11 s over-rated run does alert. | over-limit run |
| `IDLE_LONG` | Contiguous Idle readings spanning **> 15 min** (env `IDLE_ALERT_MINUTES`) | idle episode; `ended_at_utc` extends as the episode continues, never re-alerted |
| `TRIP` | Odometer decreases between consecutive valid readings of the same assignment | reset event |
| `METER_FAULT` | One or more fault packets for a mapped meter | contiguous fault episode |

`alert_key = TYPE:machine_id:first_packet_id` makes recomputation idempotent. On recompute,
existing ack fields (`acknowledged_by`, `acknowledged_at`, `rca_note`) are preserved. Only
unacknowledged alerts that no longer match the recomputed timeline are removed; acknowledged
alerts are retained as an audit record.

### 4.6 Manual adjustments ledger (packet-level corrections)

Maintenance / IT admin post `(packet_id, adjusted_kw, adjusted_kwh, user_id, reason)` to
`POST /adjustments`. The row lands in the append-only `manual_adjustments` table (`user_id` is the
authenticated maintenance user; the raw packet in `raw_packets` is never modified; UPDATE/DELETE
are blocked by triggers). At calculation time the ledger is folded over the raw readings: for each
packet, the latest non-null `adjusted_kw` and latest non-null `adjusted_kwh` become the effective
reading (`load_readings(apply_adjustments=True)`), with raw values kept in the raw set. This one
effective-reading overlay automatically flows into **every** calculation: odometer deltas (a
corrected cumulative `kwh_total` changes the intervals on both sides), ToD/shift pro-rating,
per-cell/per-machine totals, idle waste and top-3 rankings, dashboard state, and alert candidates
(overload/idle/trip/fault) for the affected machine. Raw faults become effective-valid only when
both `adjusted_kw` and `adjusted_kwh` are supplied. Reports show corrected numbers as primary and
expose `raw_*` and `adjustment_*` (= effective − raw) for reconciliation.

### 4.7 Reports, shifts endpoint and ranking

`GET /api/reports` returns totals, ToD breakdown, per-shift (with top-3 wasters), per-cell (with
top-3 wasters), per-machine, period top-3, fault counts and correction impact. `GET /reports/shifts`
is the dedicated shift/cell view: per-shift and per-cell total `kwh`, `cost`, idle waste
(`idle_waste_kwh`/`idle_waste_cost`, also `idle_kwh`/`idle_cost`), `faults`, `by_tariff`, and
`top_wasters` (top 3 energy-wasting machines, ranked by **idle cost (₹)**, tie-broken by idle kWh
then machine id; only machines with idle waste > 0; each entry carries `rank`). Energy and cost are
pro-rated across IST shifts A 06:00–14:00, B 14:00–22:00, C 22:00–06:00 (C attributed to its start
date) and ToD tariffs Peak 18:00–22:00 ₹10.50, Normal 06:00–18:00 ₹8.00, Off-Peak 22:00–06:00 ₹6.00.

## 5. API and roles

| Method & path | Auth | Notes |
|---|---|---|
| `POST /api/login`, `POST /api/logout`, `GET /api/me` | – / token | Bearer token (also set as cookie) |
| `POST /ingest` (alias `/api/ingest`) | LAN-open (optional `X-Ingest-Key` when `INGEST_API_KEY` set) | Single packet `{packet_id, meter_id, ts, kw, kwh_total}` or JSON array; returns per-packet outcome |
| `GET /api/machines` | any user | Latest state, kW, meter, open alerts |
| `GET /api/alerts`, `POST /alerts/{id}/ack` (alias `/api/alerts/{id}/ack`) | any user / supervisor, maintenance, it_admin | Ack body `{rca_note}`; saves `acknowledged_by` (user id), timestamp and `rca_note` |
| `GET /api/reports` | any user | Filters `from`, `to`, `shift`, `cell` (IST dates); full per-shift/cell/machine payload |
| `GET /reports/shifts` (alias `/api/reports/shifts`) | any user | Per-shift and per-cell kWh, cost, idle waste (kWh + ₹), faults, tariff breakdown, top 3 energy-wasting machines |
| `GET /api/quality`, `GET /api/packets` | any user | Fault counts, duplicates, out-of-order, suppressed spikes, raw log (+ effective values / adjustment flags) |
| `GET /adjustments`, `POST /adjustments` (aliases `/api/adjustments`) | any user / maintenance, it_admin | Packet-level correction ledger: `{packet_id, adjusted_kw?, adjusted_kwh?, user_id?, reason}`; raw untouched; alerts re-synced |
| `GET /api/assignments`, `POST /api/machines/{id}/swap-meter` | any user / maintenance, it_admin | Time-bounded meter mapping with `ct_multiplier` |
| `POST /api/sample/load` | LAN-open | Idempotently load bundled sample feed (demo convenience) |
| `GET /api/health` | – | Liveness |

Roles: **supervisor** (Ramesh, Anitha) = view + acknowledge with RCA; **maintenance**
(Meenakshi) = + adjustments + meter mapping; **manager** (Kavitha) = read-only reports/alerts;
**it_admin** (Prakash) = everything. Passwords are 4-digit PINs hashed with PBKDF2-SHA256.

## 6. Verification

`tests/test_invariants.py` (pytest + FastAPI TestClient, temporary DB; 15 tests) asserts: duplicate
suppression, out-of-order UTC interval, fault exclusion + fault count, `is_fault = 1` storage for
`kw == -999` / `kwh_total == null` (and migration of legacy DBs incl. the old ledger), unprefixed
`POST /ingest` and `POST /alerts/{id}/ack` storing user id + `rca_note`, M05 swap with no negative
delta, 17:50–18:10 split (1.415/1.415, ₹26.1775), spike suppression (no overload alert at 8 s or at
exactly 10 s; alert at 11 s), idle > 15 min alert, reset/trip handling, shift-C date attribution,
packet-level `POST /adjustments` folding into all reports and `/reports/shifts` (incl. corrections
changing idle waste, top-waster ranking, machine state and alerts), RBAC (manager cannot ack;
supervisor cannot post adjustments), append-only triggers, and the exact sample totals
(6.35 kWh, ₹54.3375 raw before corrections).
