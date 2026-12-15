# DECISIONS.md

## Top summary — What works / What partly works / What I did not do

### What works (implemented and verified by `pytest`, 15 tests passing, plus browser walkthrough)

* **Schema + seed** (`cnc_monitor.db`, auto-created): 5 users with PBKDF2-hashed PINs, 12 machines with
  the exact kW thresholds, 13 time-bounded `meter_assignments` (EM-01A…EM-12A plus M05 `EM-05A` until
  10:00 IST 2026-11-10 and `EM-05B` after, with `ct_multiplier`), append-only `raw_packets` (unique
  `packet_id`, **`is_fault`** flag), `ingest_log`, `alerts` (`acknowledged_by` user id, `rca_note`,
  timestamps), append-only `manual_adjustments` (`packet_id`, **`adjusted_kw`**, **`adjusted_kwh`**,
  `user_id`, `reason`, `created_at`).
* **Ingest** `POST /ingest` (alias `/api/ingest`; single object or array): UTC / `+05:30` /
  naive-as-IST timestamps, duplicate `packet_id` ignored and logged (including payload mismatch),
  fault classification stored with **`is_fault = 1`** (`kw == -999`, `kwh_total == null`, plus
  missing/non-numeric/negative values) and excluded from energy math, out-of-order arrival flagged
  and processed by event time, optional `X-Ingest-Key`, per-packet outcome. Idempotent sample loader
  (`POST /api/sample/load`, `scripts/load_sample.py`, `--file` for custom feeds with `//` comments).
* **Energy & reports**: odometer deltas per meter assignment, reset → new counter value (never
  negative) + `TRIP` alert, pro-rata split at 06:00 / 14:00 / 18:00 / 22:00 IST across tariff and
  shift boundaries, shift C attributed to its start date, idle waste only when both bracketing
  readings are idle, fault counts, zero-fault exclusion. Packet-level manual corrections
  (`POST /adjustments`: `packet_id`, `adjusted_kw`, `adjusted_kwh`, `user_id`, `reason`) are folded
  over the raw readings as an effective-reading overlay, so they flow into **every** calculation
  (totals, ToD buckets, per-shift/cell/machine, idle waste, top wasters, dashboard state, alerts)
  while `raw_packets` stays untouched; reports expose corrected values plus `raw_*` and
  `adjustment_*`. `GET /reports/shifts` returns per-shift and per-cell kWh, cost, idle waste
  (kWh and ₹), fault counts, tariff breakdown and top-3 energy-wasting machines. Sample total
  **6.35 kWh / ₹54.3375**, M09 boundary split 1.415/1.415, M05 **0.00 kWh** with no negative delta.
* **Alerts**: episode-based `OVERLOAD` (over rated for **strictly > 10 s**; 8 s startup spikes and
  runs exactly 10 s apart are ignored), `IDLE_LONG` (> 15 min), `TRIP` (odometer reset), `METER_FAULT`
  (fault episodes). `PKT-004` 8-second spike is suppressed and shown as a diagnostic. Deterministic
  `alert_key` upsert preserves acknowledgement + RCA when an episode is extended; acknowledged alerts
  are never deleted; supervisor/maintenance/IT ack via `POST /alerts/{id}/ack` (alias
  `/api/alerts/{id}/ack`) saving `acknowledged_by` (user id) and `rca_note`, manager read-only.
* **RBAC**: bearer token (and HttpOnly cookie) sessions; 5 users; role checks tested.
* **UI** at `http://localhost:8080`: login; dashboard with live machine cards (Cutting/Idle/Off +
  threshold bars), **active-alerts panel with inline RCA input and Acknowledge**, **shift & cell cost
  snapshot tables** and a **Load sample feed** button; alerts page; reports with Day/Week/Shift/Cell
  filters and top-3 wasters; data quality page + raw log; packet-correction adjustments ledger
  (pick a packet, enter `adjusted_kw` / `adjusted_kwh` + reason); meter mapping + swap form. Verified
  in browser with no console errors after the latest changes.
* **Docs & artifacts**: `README.md`, `DESIGN.md`, `ASSUMPTIONS.md`, `DECISIONS.md`, `PROMPTS.md`,
  `requirements.txt`, `Dockerfile`, `docker-compose.yml`, `tests/test_invariants.py`,
  `scripts/load_sample.py`, `data/sample_feed.json`.

### What partly works / has limits

* **Alert timeliness is tied to gateway cadence.** A sustained overload is confirmed only once a
  later over-rated reading shows > 10 s elapsed; a single over-rated sample never alerts (this is
  deliberate, to suppress startup spikes). With sparse readings an overload alert can be raised up
  to one sampling interval after it truly began. Idle > 15 min is likewise detected from readings
  that bracket > 15 min.
* **Trip detection is odometer-reset based.** A breaker trip that resets `kwh_total` raises `TRIP`;
  a fault sentinel raises `METER_FAULT`; a machine going to Off without counter reset is treated as a
  normal stop because there is no production schedule to distinguish them.
* **Energy is odometer-only.** Meters with fewer than two valid readings in one assignment contribute
  0 kWh (M05 in the sample). No kW×time or trapezoidal estimation is added — trustworthy over
  complete.
* **`ct_multiplier` semantics.** Applied as a scaling factor to both kW and raw cumulative kWh before
  deltas; seeded at `1.0` because the brief's packets appear primary-scaled and no ratio was given.
  Needs confirming against the real gateway configuration.
* **Reports are computed on the fly from the raw log on each request.** Fine for 12 machines / this
  dataset (milliseconds), not designed for millions of packets.
* **Docker files were authored but not executed here** (Docker is not installed on this Windows
  machine). The Python venv path is the one that was run and tested end-to-end.
* **Single-process SQLite** (WAL) — appropriate for one Linux box in the electrical room, not for
  multiple app replicas writing concurrently.
* **Notifications are in-app only** (no SMS/push/e-mail/WhatsApp channel).
* **Corrections are reading overrides, not interval-level deltas.** A maintenance correction replaces
  fields of one raw packet (latest non-null value per field wins across multiple rows); an interval's
  energy therefore changes through the adjacent odometer readings. Report fault counts always reflect
  raw `is_fault` packets, even if a corrected raw fault becomes effective-valid through an adjustment
  supplying both `adjusted_kw` and `adjusted_kwh`.

### What I did not do

* No production-schedule integration, so "trip mid-shift" cannot be cross-checked against a planned
  cutting schedule.
* No push notification gateway, no CSV/PDF export, no multi-plant tenancy, no un-acknowledge endpoint,
  no edit/delete of ledger rows (by design — compensate with an opposite entry), no redundant-meter
  (two meters on one machine at the same time) support.
* No load/performance testing beyond the dataset size here.
* The separate final typed write-up is authored by the candidate personally, in their own words, as
  required by the brief.

---

## ADR records

### ADR-1 — FastAPI + SQLite single service with reports derived on the fly from the raw log
* **Decision:** One FastAPI process on port 8080, SQLite file `cnc_monitor.db`, static SPA served from
  the same origin. Energy intervals, buckets and reports are computed per request from append-only
  `raw_packets` + `meter_assignments` + `manual_adjustments`; alerts are materialised into `alerts`
  and upserted by `alert_key`.
* **Alternatives:** Pre-aggregated rollup tables updated at ingest; Postgres/Timescale; separate
  frontend build toolchain.
* **Why:** Out-of-order and late packets need no back-dated repair or re-derivation jobs — the next
  query sorts by event time; corrections and mapping changes take effect immediately; the whole
  analytics logic lives in one testable module (`app/analytics.py`). Dataset is tiny.
* **Revisit if:** Packet volume grows beyond ~10⁶ rows or reports exceed a few hundred ms → add
  materialised rollups keyed by bucket + invalidation on late packets.

### ADR-2 — Odometer deltas are the sole source of energy; reset delta = new counter value
* **Decision:** For consecutive valid readings on the same assignment, `Δ = kwh2 − kwh1` when
  `kwh2 ≥ kwh1`, else (reset) `Δ = kwh2`. No interpolation or kW×time estimation. Two meters are
  never chained.
* **Alternatives:** Integrate kW over time (trapezoid); on reset use `prev + curr`; interpolate across
  fault gaps.
* **Why:** The brief calls `kwh_total` the odometer and explicitly warns against negative garbage.
  `curr` is the energy metered since the reset; energy between the previous reading and the trip is
  unrecoverable. Never chaining across assignments prevents `0.45 − 510.40` nonsense on M05.
* **Revisit if:** Meters' counters prove unreliable or gateway feeds become sparse enough that
  odometer-only under-reports; then add kW-integration as a clearly labelled estimated series.

### ADR-3 — Time-pro-rata allocation across tariff and shift boundaries
* **Decision:** Cut every interval at the union of IST boundaries `{06:00, 14:00, 18:00, 22:00}` and
  allocate energy proportional to sub-interval duration; price each part at its tariff; attribute to
  the sub-interval's shift (C after midnight → previous date). Same splitter applied to adjustments.
* **Alternatives:** Classify the whole interval by its start time; weight by endpoint kW; require
  gateways to align readings to boundaries.
* **Why:** Only the odometer delta is known across the interval; uniform rate is the neutral
  assumption and matches the brief's own 17:50→18:10 figures exactly (2.83 kWh → 1.415 + 1.415).
  Adjustments over a window get the same fair split.
* **Revisit if:** Higher-resolution or power-weighted sub-metering is available.

### ADR-4 — Time-bounded meter ↔ machine mapping, half-open, never chained
* **Decision:** `meter_assignments(meter_id, machine_id, valid_from_utc, valid_to_utc NULL=open,
  ct_multiplier, note)`. Intervals are `[from, to)`; a timestamp exactly at a boundary belongs to the
  new meter. Swap API closes prior mappings at the effective instant, deletes superseded future rows,
  and rejects a meter already mapped to another machine overlapping `[effective, ∞)` (409). Mapping
  changes recompute alerts for that machine.
* **Alternatives:** Single active meter per machine (loses history); meter_id encodes machine (breaks
  on swap); carrying odometer across meters.
* **Why:** Matches Meenakshi's "meter identity is not 1-to-1 over time" and lets M05 aggregate both
  assignments seamlessly. `ct_multiplier` records the CT ratio change per assignment.
* **Revisit if:** Redundant meters per machine or machine-to-machine moves need more than one meter
  active at once — then relax the overlap rule to allow concurrent same-machine assignments with
  priority.

### ADR-5 — Idle waste counted only when both bracketing readings are Idle
* **Decision:** A sub-interval's energy is "idle waste" only if the reading at its start **and** the
  reading at its end are both in the Idle band. Transition intervals (idle → cutting / off) are not
  counted as waste.
* **Alternatives:** Use the start reading's state; interpolate crossing point using kW.
* **Why:** In the sample, M01 reads 0.85 kW (idle) at 06:00 and 6.20 kW (cutting) at 06:10, and the
  odometer delta is 1.05 kWh (average 6.3 kW). Tagging that interval idle would claim 1.05 kWh of
  "waste" while the machine was ramping up to cut. Conservative counting avoids overstating idle
  waste to the Plant Manager; idle duration alerts use reading spans (> 15 min) so a long idle run
  still alerts.
* **Revisit if:** Meters send sub-minute data and the transition share matters financially.

### ADR-6 — Episode-based alerts with debounce; one alert per episode; recompute + upsert preserves ack
* **Decision:** `OVERLOAD` needs a contiguous over-rated run (`kw > rated_max_kw`) spanning
  **strictly more than 10 s** (`OVERLOAD_SUSTAIN_SECONDS`, default 10) — a single over-rated sample
  never alerts, and an 8 s startup spike or a run ending exactly 10.0 s after it started is ignored
  (recorded as a suppressed-spike diagnostic); an 11 s run alerts. `IDLE_LONG` needs a contiguous
  Idle run strictly > 15 min; `TRIP` on odometer decrease; `METER_FAULT` per contiguous fault run.
  `alert_key = TYPE:machine:first_packet_id`. On each ingest/mapping change, alerts for affected
  machines are recomputed and upserted; ack fields are untouched; stale *unacknowledged* alerts are
  removed, acknowledged ones are retained as audit. No reminders/re-alerts.
* **Alternatives:** Alert on every over-threshold sample; rate limiting / cool-down windows; alert per
  sample with dedupe by time; immediate alert on single extreme kW; a longer 60 s sustain window.
* **Why:** Directly answers Ramesh's flood complaint: PKT-004's 17.5 kW for 8 s is recorded as a
  suppressed spike, no alert, while a genuine sustained overload is caught after 10 s. Deterministic
  recompute means late/out-of-order packets cannot corrupt alert state.
* **Revision note:** the first cut used a 60 s sustain window. The candidate's follow-up instruction
  specified "kw > rated_max for > 10 seconds, ignoring 8s startup spikes", so the default became 10 s
  with a strict greater-than comparison (8 s and exactly 10 s suppressed; 11 s alerts) and the tests
  were updated accordingly. Only the environment default changed — the algorithm is the same.
* **Revisit if:** Plant wants configurable thresholds per machine/shift or repeat reminders while an
  episode stays open; add reminder cadence and per-machine overrides.

### ADR-7 — Append-only raw data and ledger enforced in the database
* **Decision:** SQLite triggers `BEFORE UPDATE` / `BEFORE DELETE` raise on `raw_packets`,
  `ingest_log` and `manual_adjustments`. Duplicates and invalid payloads are logged in `ingest_log`
  (not in `raw_packets`); manual corrections are packet-level rows `(packet_id, adjusted_kw,
  adjusted_kwh, user_id, reason, created_at)` folded over raw readings at calculation time; mistakes
  are reversed with another correction row (append-only).
* **Alternatives:** Application-level checks only; soft-delete flags; allowing edits with audit
  history table.
* **Why:** Meenakshi's strict immutability requirement; DB-level triggers hold even if a future code
  path or direct SQL tries to mutate raw readings. Separating the ledger keeps raw and corrected
  views distinct and explains every rupee.
* **Revisit if:** Legal retention requires purging; add a controlled archival export and drop.

### ADR-8 — Auth: PIN → PBKDF2 hash, opaque DB-backed session tokens (bearer + cookie), role matrix
* **Decision:** 5 seeded users; `POST /api/login` returns a random token stored in `sessions`
  (12 h) and sets an HttpOnly cookie; requests authenticate via `Authorization: Bearer` first, cookie
  fallback. Supervisor = view + ack; maintenance = + adjustments + meter mapping; it_admin =
  everything; manager = read-only. Ingest is LAN-open unless `INGEST_API_KEY` is set.
* **Alternatives:** HTTP Basic on every call; JWT; no auth (LAN-only trust); per-user gateway keys.
* **Why:** 4-digit PINs are weak, so at least hash them and use revocable sessions; roles mirror the
  brief's personas (Ramesh/Anitha acknowledge, Meenakshi corrects/maps, Kavitha reads, Prakash
  administers); gateways cannot log in as people, hence open ingest with optional shared key.
* **Revisit if:** Exposed beyond the plant LAN → TLS reverse proxy, stronger credentials/SSO, rotate
  ingest keys per gateway.

### ADR-9 — Vanilla JS SPA with change-aware polling, no build step
* **Decision:** One `index.html`, one CSS, one JS file served by FastAPI. 15 s polling on the
  dashboard, re-render only when data actually changed. Login page includes click-to-fill plant
  accounts for evaluation convenience.
* **Alternatives:** React/Vite build; server-rendered templates; WebSockets/SSE push.
* **Why:** Zero build/toolchain risk on an air-gapped plant box; fast to deliver in the 90-minute
  window; 12 machines do not need real-time sockets. Change-aware polling avoids swallowing clicks or
  half-typed text.
* **Revisit if:** Many concurrent users or sub-second updates require SSE/WebSockets and a component
  framework.

### ADR-10 — Defined fault semantics and UTC/IST normalization
* **Decision:** Fault if `kw` is null/non-numeric/`≤ -999`/negative or `kwh_total` is
  null/non-numeric/negative. Faults are stored, counted, raise `METER_FAULT`, excluded from energy,
  state, idle, tariff and cost. Structurally invalid payloads (bad/missing ids or ts) are logged
  `invalid` and not stored as raw readings. Timestamps converted to UTC, naive treated as IST, all
  reporting in fixed `+05:30` IST.
* **Alternatives:** Drop faults entirely; treat non-numeric strings as faults vs invalid; reject
  naive timestamps; store local times.
* **Why:** Matches "exclude from kWh/peak reports but DO NOT discard them" and mixed UTC/IST
  gateways in the brief; storing UTC avoids DST/offset ambiguity forever.
* **Revisit if:** Real gateways send schema variants (e.g., `power_w`, epoch milliseconds) → add an
  adapter layer before classification.

### ADR-11 — Ranking and report shape
* **Decision:** "Top 3 energy-wasting machines" = top 3 by **idle cost (₹)**, tie-break idle kWh then
  machine id; only machines with idle waste > 0; each carries `rank`. Computed per (date, shift)
  inside the queried range, per cell (within that cell) and for the whole queried period (UI week
  mode = Mon–Sun IST). Per-cell/per-machine tables always list every machine in the filter, zeros
  included; per-shift lists active buckets. `GET /reports/shifts` exposes the dedicated shift/cell
  view (`kwh`, `cost`, `idle_waste_kwh`, `idle_waste_cost`, `faults`, `by_tariff`, `top_wasters`,
  `tariffs`, `shift_windows`, `totals`) with `/api/reports/shifts` as an alias.
* **Alternatives:** Rank by idle kWh only; rank by total kWh; only list top 3 with no per-shift view.
* **Why:** Waste in rupees is what the Plant Manager acts on; per-shift + weekly views are both asked
  for in the brief. Per-shift cost vs kWh ranking diverges only across tariff boundaries, where cost
  is the business-relevant metric.
* **Revisit if:** Stakeholders prefer kWh-based ranking — it is a one-line sort key change.

### ADR-12 — Gateway-facing unprefixed routes with `/api/*` aliases; explicit `is_fault` column
* **Decision:** `POST /ingest`, `POST /alerts/{id}/ack`, `GET/POST /adjustments` and
  `GET /reports/shifts` are the documented primary routes; the `/api/*` variants remain as hidden
  aliases used by the bundled SPA. Fault packets carry `raw_packets.is_fault = 1` (valid packets `0`)
  in addition to `status`; raw data-quality analytics filter on `is_fault`. Existing databases are
  migrated at startup by adding the column, backfilling from `status` with the append-only trigger
  briefly dropped and immediately recreated.
* **Alternatives:** Only `/api/*` routes; deriving fault status only from `status`/`kw_raw` in every
  query; recreating the database on schema change (unacceptable once raw packets exist).
* **Why:** Matches the candidate's interface instructions exactly, keeps the UI working unchanged,
  makes fault filtering a single indexed boolean predicate, and preserves existing raw data.
* **Revisit if:** An API gateway prefix is introduced later; then keep one canonical route set.

### ADR-13 — Packet-level corrections as an effective-reading overlay over the immutable raw log
* **Decision:** `manual_adjustments` stores `(id, packet_id, adjusted_kw, adjusted_kwh, user_id,
  reason, created_at)` with `packet_id` referencing `raw_packets`; at least one of the two adjusted
  fields is required, both must be ≥ 0 and finite. `load_readings(apply_adjustments=True)` folds the
  ledger in insertion order — latest non-null value per field wins — producing effective readings;
  `load_readings(apply_adjustments=False)` gives the raw readings. `compute_report` builds facts from
  both sets and reports corrected numbers as primary plus `raw_*` and `adjustment_*` decomposition.
  Alert candidates, machine status and idle-waste classification use the effective set. Posting a
  correction re-syncs alerts for the machine mapped to that packet. The `user_id` body field is
  optional but must match the authenticated maintenance user; the server records the session user.
* **Alternatives:** Storing corrections as additive signed kWh deltas over a window (the first-cut
  design); mutating raw rows; requiring a new packet revision to shadow the old one; applying
  corrections only to reports and not to alerts/state.
* **Why:** The candidate's follow-up specified this exact payload and required corrections to flow
  into "all report calculations" without modifying raw data. Overriding the reading itself is the
  only approach that also keeps odometer deltas on both adjacent intervals, ToD/shift pro-rating,
  idle waste, top-waster ranks, state and overload detection mutually consistent from one source of
  truth. Old window-ledger rows cannot be mapped to packets, so migration archives them to
  `manual_adjustments_legacy` instead of deleting them.
* **Revisit if:** Maintenance needs interval-level energy-only additions that are independent of any
  single packet; that could be added as a second row type or a separate ledger table.

### ADR-14 — Dashboard composes all four stakeholder essentials on the landing page
* **Decision:** In addition to the dedicated tabs, the Dashboard (after the state KPIs) renders an
  **Active alerts** panel with inline RCA textarea + Acknowledge for permitted roles, and a
  **Shift & cell cost** snapshot (latest data day) with top-3 waster chips and a link to full reports;
  the machine status grid (Cutting/Idle/Off) and **Load sample feed** button stay on the same page.
  Acknowledging from the dashboard calls the same `POST /alerts/{id}/ack` and reloads dashboard data.
* **Alternatives:** Keeping alerts and shift costs only on separate tabs; iframes; duplicating fetch
  logic for a separate alerts widget.
* **Why:** Makes the landing page itself show live status, active alerts with RCA input, shift/cell
  cost tables and the sample-load button exactly as requested, without removing the deeper tabs.
* **Revisit if:** The dashboard becomes too dense on small screens — panels already collapse to one
  column below 1020 px; could turn snapshot into a compact link card on mobile.

---

## Where the AI was wrong and how I caught it

1. **Undefined SQL alias in the swap-meter conflict check.** The first version of
   `POST /api/machines/{id}/swap-meter` selected `m2.machine_id` without joining/aliasing a table,
   causing `sqlite3.OperationalError: no such column: m2.machine_id` (HTTP 500).
   **Caught by:** `test_swap_meter_api_conflicts_and_ct_multiplier` failing with the traceback.
   **Fix:** `SELECT a.*, a.machine_id AS other_machine FROM meter_assignments a …`. Re-run: all tests pass (15/15 today).
2. **Dashboard polling re-rendered the whole DOM every 15 s even when nothing changed.** While
   clicking through the alerts tab in the browser check, a click landed on a stale element because
   the poll had replaced the page. It could also wipe half-typed text on the dashboard.
   **Caught by:** browser walkthrough (`browser.click` failing with stale node) and reading the
   network log. **Fix:** `loadDashboard(silent=true)` compares `JSON.stringify` of the payloads and
   only calls `render()` when something actually changed; background errors no longer replace the
   screen. Verified by re-running the browser flow.
3. **First-draft test arithmetic was wrong twice.** I initially expected the adjustment test to total
   +2.5 kWh when the entries were +2.0 and a compensating −0.5 (net +1.5), and I mis-stated M09's
   normal/peak split after adjustments (2.415 vs the correct 2.165 kWh per tariff). I also left a
   stray wrong intermediate assertion in the boundary test.
   **Caught by:** pytest failures showing the real numbers; I recomputed by hand (6.35 + 1.5 = 7.85
   kWh, ₹54.3375 + ₹13.875 = ₹68.2125) and corrected the tests — the implementation was right.
4. **The "unauthenticated" test was actually authenticated.** Because `TestClient` keeps cookies,
   earlier logins in the same test left a valid `session` cookie, so `GET /api/reports` returned 200
   instead of 401. **Caught by:** the assertion failing in `test_rbac_acknowledgement_and_auth`.
   **Fix:** clear the cookie jar before the 401 checks — and it highlighted that cookie fallback is a
   real auth path, so it is now documented in ADR-8.
5. **Alert message timestamps were ugly/redundant** (`2026-11-10T09:45:00+05:30 IST`).
   **Caught by:** reviewing the alerts-page screenshot in the browser. **Fix:** added `_msg_ts()` in
   `analytics.py` so messages read `2026-11-10 09:45 IST`; tests re-run green.
6. **Week-mode label bug.** `report["week"]["label"]` was only set when `from == to`, but week mode is
   always a range (Mon–Sun), so the UI would have rendered "null" in the week heading.
   **Caught by:** frontend review before testing week mode. **Fix:** always emit
   `iso_week_label(frm)` plus `is_full_week`; `test_tod_and_shift_boundary_split_and_shift_c_attribution`
   exercises a week range.
7. **Design self-correction on idle waste before coding.** My first reading of "idle waste" was to
   classify each interval by its starting reading's state. Checking that against the sample showed it
   would label M01's 06:00→06:10 interval as 1.05 kWh of idle waste even though the interval average
   is 6.3 kW and the closing reading is Cutting. I changed the rule to "both bracketing readings
   Idle" and froze it in ASSUMPTIONS §19 and ADR-5. No AI prompt was needed — it was caught by
   working the sample numbers by hand.
8. **Minor UI polish:** cell subtitle rendered "VMC-850 +" when a cell had two machine types; changed
   to list the distinct types ("VMC-850, CNC Lathe"). Caught in the dashboard screenshot.
9. **BOM intolerance in the feed loader.** `scripts/load_sample.py --file` assumed plain UTF-8; a
   Windows/PowerShell-written feed file starts with a UTF-8 BOM, which made `json.loads` fail with
   "Unexpected UTF-8 BOM". **Caught by:** running the script against a commented test feed with
   `--file`. **Fix:** both the script and `/api/sample/load` now read with `utf-8-sig`; the commented
   feed then loaded 3 packets and raised the expected `IDLE_LONG` alert for a 20-minute idle run.
10. **Migration order bug on legacy databases.** After changing `manual_adjustments` to the
    packet-correction shape, `SCHEMA_SQL` (which creates an index on `manual_adjustments(packet_id)`)
    ran before the migration that renames the old table. On a database that still had the window
    ledger, startup failed with `sqlite3.OperationalError: no such column: packet_id`.
    **Caught by:** the extended `test_existing_db_migrates_is_fault_column_without_breaking_append_only`
    test creating a legacy DB. **Fix:** run `_migrate_manual_adjustments(conn)` before
    `executescript(SCHEMA_SQL)`; legacy rows are archived in `manual_adjustments_legacy`, and the
    migration test asserts both schemas and the append-only triggers afterwards.
11. **First-cut ledger shape was a guess that the follow-up corrected.** Before the candidate's third
    instruction, adjustments were stored as window-based signed kWh deltas (`machine_id, start_utc,
    end_utc, kwh_delta`). The follow-up specified packet-level corrections `(packet_id, adjusted_kw,
    adjusted_kwh, user_id, reason)` folded into all report calculations. **Fix:** replaced the ledger
    schema, API payload, analytics (raw vs effective reading overlay), UI form/table, tests and docs;
    legacy rows are archived rather than deleted. Re-ran the full suite and browser checks: 15/15 pass.

---

## Answers to the brief's four open design questions (quick index)

| Question | Answer | Where |
|---|---|---|
| kWh with resets, out-of-order packets, duplicates | Odometer delta per assignment; reset → new counter value (never negative) + `TRIP`; dedupe by unique `packet_id` (first copy wins); intervals built in event-time order, never arrival order | ADR-2, `analytics.interval_delta`, `ingest.ingest_payloads` |
| Time-bounded meter→machine mapping for M05 | Half-open `[valid_from, valid_to)` rows; EM-05A until 10:00 IST, EM-05B from 10:00 IST; machine aggregates both; deltas never cross assignments; `ct_multiplier` per row; swap API closes/opens & rejects conflicts | ADR-4, `meter_assignments`, `/api/machines/{id}/swap-meter` |
| Allocation across tariff (17:50→18:10) and shift (21:50→22:10) boundaries | Split at union `{06:00, 14:00, 18:00, 22:00}` IST; energy and adjustments pro-rata to duration; shift C attributed to start date; rate per sub-interval | ADR-3, `timeutil.split_interval`, `analytics._allocate` |
| Prevent false overload alerts on 8 s spikes while catching sustained overloads / >15 min idle | Sustained overload needs a contiguous over-rated run strictly > 10 s (8 s and exactly 10 s runs suppressed, PKT-004 shown in Data Quality as a no-alert spike; 11 s+ alerts); single sample never alerts; idle alert needs contiguous idle run strictly > 15 min; one alert per episode keyed by first packet; ack + RCA preserved on episode extension | ADR-6, `analytics._overload_candidates`, `_idle_candidates`, `sync_alerts` |
