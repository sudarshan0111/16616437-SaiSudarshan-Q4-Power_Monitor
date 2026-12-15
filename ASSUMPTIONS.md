# ASSUMPTIONS.md

Every assumption below is an interpretation where the brief is silent or ambiguous. Each one
is implemented explicitly and can be changed without touching the raw data.

## Time, shifts, tariffs

1. **All instants are stored in UTC**; all reporting is in plant-local IST, a fixed `+05:30`
   offset (India has no DST).
2. **Naive timestamps** (no `Z` / offset) are treated as IST, not rejected, because some
   gateways omit the offset. Offset-aware packets are converted; e.g. `2026-11-10T08:25:00Z`
   = `2026-11-10T13:55:00+05:30`.
3. **Shifts** are fixed IST windows: A 06:00–14:00, B 14:00–22:00, C 22:00–06:00. Shift C is
   attributed to the calendar date on which it started (2026-11-11 00:30 IST → 2026-11-10 C).
   A timestamp exactly on a boundary (e.g. 14:00:00) belongs to the shift starting there.
4. **A "week"** in the report UI is Monday 00:00 IST through Sunday 24:00 IST containing the
   selected date. The API itself takes any `from`/`to` range.
5. **Tariffs** (IST): Peak 18:00–22:00 ₹10.50/kWh; Normal 06:00–18:00 ₹8.00/kWh; Off-Peak
   22:00–06:00 ₹6.00/kWh. A timestamp exactly on a boundary belongs to the new tariff
   (18:00:00 is Peak, 06:00:00 is Normal, 22:00:00 is Off-Peak).
6. **Timestamps exactly on meter-assignment boundaries** (10:00:00 on 2026-11-10) belong to
   the new assignment: valid ranges are half-open `[valid_from, valid_to)`. EM-05A covers
   `< 2026-11-10T10:00:00+05:30`, EM-05B covers `≥` that instant.

## Meter identity, CT ratio, odometer

7. **Seeded mapping inception:** EM-01A…EM-12A (except EM-05A) are assigned to M01…M12 from
   `2026-01-01T00:00:00+05:30` with no end date. EM-05A → M05 from that date until
   `2026-11-10T10:00:00+05:30`; EM-05B → M05 from `2026-11-10T10:00:00+05:30` with no end.
   The CT change is represented by `ct_multiplier` on the new assignment (default `1.0`).
8. **Packets are assumed to carry primary-side values** (kW and kWh already scaled by the
   meter). `ct_multiplier` is a per-assignment audit/override factor, default `1.0`, applied to
   both kW and kWh figures if a gateway actually reports secondary-side values. The sample
   feed is loaded with `1.0` because no raw CT ratio is given.
9. **Odometer is the source of truth for energy.** Energy over an interval is the `kwh_total`
   delta; no trapezoidal or kW×time estimation is added. A meter with fewer than two valid
   readings in an assignment therefore contributes 0 kWh for that assignment.
10. **Odometer reset:** if `kwh_total` decreases between consecutive valid readings of the
    same assignment, the meter is assumed to have been reset to 0 by a breaker trip; the
    interval's energy is taken as the new reading value (`curr − 0`). Energy consumed between
    the previous reading and the trip is unrecoverable from odometer data and is not invented.
11. **Same-timestamp readings:** two distinct valid packets at the same instant for one meter
    are processed in `packet_id` order; any odometer change is attributed to the bucket
    containing that instant (zero-duration interval), with no divide-by-zero.
12. **CT scaling is applied before deltas**, i.e. scaled counter = raw counter × multiplier;
    with the default 1.0 this is identical to raw values.

## Faults, duplicates, bad input

13. **Fault definition:** a packet is a *fault* if `kw == -999` (sentinel; any `kw ≤ -999`),
    `kwh_total == null`, or `kw`/`kwh_total` is missing, non-numeric or negative. Fault packets
    are stored in `raw_packets` with `status = 'fault'`, **`is_fault = 1`** and a reason (valid
    packets get `is_fault = 0`). They are excluded from all energy, peak-demand, cost and state
    calculations, counted in fault counts, and raise/join a `METER_FAULT` alert for the machine
    mapped at that timestamp. Only the derived `is_fault` calculation ignores them — they are
    never deleted.
14. **Structurally invalid payloads** (not an object, missing/non-string `packet_id` or
    `meter_id`, unparseable timestamp) are rejected per-packet and logged in `ingest_log` with
    `outcome='invalid'`; they are not inserted into `raw_packets` (there is no usable reading).
15. **Duplicate `packet_id`:** first accepted copy wins. Later copies are logged as duplicates
    and never modify raw data. If a duplicate copy has a different payload, the log detail says
    `payload mismatch` for audit.
16. **Unmapped meters / times:** packets with no meter assignment at their timestamp are
    stored (immutable) and counted as `unmapped` in data quality, but excluded from machine
    reports and alerts. Adding a mapping later makes historical packets count automatically.
17. **Peak demand** is not reported as a separate billing quantity because the brief gives
    only energy tariffs; "peak reports" in Meenakshi's note is honoured by excluding faults
    from all tariff/kWh aggregates and from the observed maximum-demand diagnostic.

## States, waste, alerts

18. **State thresholds:** Off `< off_below_kw`; Idle `[off_below_kw, idle_max_kw]`; Cutting
    `> idle_max_kw` (including overload). The published cutting values (e.g. 1.81) sit just
    above idle max (1.80); that narrow gap resolves to Cutting. Overload is not a fourth state;
    it is a separate alert/diagnostic when `kw > rated_max_kw`.
19. **Idle waste** counts only sub-intervals where both the starting and ending valid readings
    are Idle. Transition intervals (idle → cutting / idle → off) are not counted as waste.
    Idle waste is reported at the tariff(s) of the sub-intervals it spans.
20. **Overload debounce:** sustained means a contiguous run of over-rated valid readings
    (`kw > rated_max_kw`) with `last_ts − first_ts` **strictly greater than 10 seconds**
    (`OVERLOAD_SUSTAIN_SECONDS`, default 10; configurable). A run spanning exactly 10.0 s does
    not alert; 11 s does. A single over-rated sample never alerts, no matter how high, because
    its duration is unknown — this is what suppresses the 8-second PKT-004 spike (17.50 kW →
    6.10 kW eight seconds later). A fault packet or a normal reading ends the run. There is no
    separate instantaneous "extreme" overload alert.
21. **Idle alert:** a contiguous run of Idle readings spans strictly more than 15 minutes
    (`last_ts − first_ts > 900 s`, configurable). It raises exactly one alert per episode.
    If the feed has only readings every 10 minutes, a 20-minute idle run (3 readings) alerts,
    and a 10-minute idle run (2 readings) does not.
22. **Trip:** defined as an odometer reset (see 10) on the same assignment. A transition from
    Cutting to Off without a counter reset is treated as a normal stop, not a trip (we have no
    production schedule to prove otherwise). A fault sentinel produces `METER_FAULT`, not
    `TRIP`.
23. **Fault alert episodes:** consecutive fault packets for the same machine (no valid reading
    in between) form one `METER_FAULT` alert; the next valid reading closes the episode.
24. **Alert recomputation** is idempotent per machine from the event-time timeline. A
    previously acknowledged alert keeps its acknowledgement and RCA note even if a late packet
    extends the episode. Unacknowledged alerts that cease to qualify after late data arrives
    are removed. "Detected at" is ingestion time, not event time.
25. **RCA note is optional** on acknowledgement (the brief says an operator "can add" one);
    when provided it is stored verbatim with user and timestamp. Acknowledgement is final — no
    un-ack endpoint.
26. **Manual adjustments are packet-level reading corrections**, stored as
    `(packet_id, adjusted_kw, adjusted_kwh, user_id, reason, created_at)` in the append-only
    `manual_adjustments` table; `raw_packets` is never modified. At least one of `adjusted_kw` /
    `adjusted_kwh` must be supplied (both must be finite and ≥ 0 when given) and values are raw-side
    primary values, i.e. `ct_multiplier` is applied afterwards just like raw readings.
    * `adjusted_kwh` is the corrected **cumulative odometer reading** (`kwh_total`) for that packet,
      so it changes the energy delta of the interval ending at that packet and of the interval
      starting at it (reset logic applies unchanged). `adjusted_kw` is the corrected power used for
      machine state, idle-waste classification, top-waster ranking and overload detection.
    * If several adjustments target the same packet, they are folded in insertion order and the
      latest non-null value per field wins (a later `adjusted_kw`-only row leaves the previously
      corrected `adjusted_kwh` in place).
    * A correction can also rescue a raw fault packet: it becomes effective-valid only when both
      `adjusted_kw` and `adjusted_kwh` are supplied. Raw fault counts (Data Quality) still reflect
      the stored raw `is_fault` flag.
    * Corrections are folded into **all** report calculations (totals, ToD/shift split, per-cell,
      per-machine, idle waste, `/reports/shifts`), dashboard state and alert detection for the
      affected machine. Reports expose corrected values as primary plus `raw_*` and `adjustment_*`
      (effective − raw) for reconciliation.
    * Reversal is by another correction row (append-only). The user is the authenticated
      maintenance / it_admin caller; if `user_id` is sent in the body it must equal that caller
      (otherwise 403). Reason is mandatory and stored verbatim.
    * Legacy databases with the earlier window-based ledger are migrated at startup by archiving
      those rows to `manual_adjustments_legacy` (nothing deleted) and creating the new table.

## Users, auth, deployment

27. **Usernames** are the first names in lower case (`ramesh`, `anitha`, `meenakshi`,
    `kavitha`, `prakash`); PINs are `1111`…`5555` as strings. Session tokens are random 256-bit
    values, valid 12 hours, stored in SQLite so logins survive restarts.
28. **Role permissions:** supervisor and it_admin and maintenance may acknowledge alerts;
    manager is read-only; maintenance and it_admin may append adjustments and change meter
    mappings; every authenticated user may read dashboards, reports, alerts, quality and
    ledger. Supervisors do **not** post adjustments or change mappings.
29. **Ingest is open on the trusted plant LAN by default** because gateways cannot log in with
    user PINs. If `INGEST_API_KEY` is set in the environment, the gateway must send it in
    `X-Ingest-Key`. `POST /api/sample/load` is a demo helper with the same trust level and is
    idempotent (re-loading the sample adds nothing new).
30. **SQLite file** is `./cnc_monitor.db` by default (`CNC_DB_PATH` overrides it; Docker uses a
    named volume). WAL mode; one Uvicorn process. Fine for one plant box / 12 meters.
31. **Top-3 energy wasters** are ranked by idle cost in ₹ (tie-break idle kWh, then machine
    id); only machines with idle waste > 0 appear. "Per shift" is per (date, shift) bucket
    inside the queried range; `/reports/shifts` also returns the per-cell top 3 (machines within
    that cell) and the period top 3; "week" uses the whole queried range (UI defaults Mon–Sun).
    `GET /reports/shifts` defaults to the latest day with telemetry when `from`/`to` are omitted
    and accepts the same `shift` / `cell` filters as `/api/reports`.
32. **Suppressed spikes** (over-rated runs shorter than the sustain window) are shown in Data
    Quality as a diagnostic, not as alerts.

## Not done / deliberately out of scope

* No SMS/email/push/WhatsApp gateway — alerts are in-app (the phone-notification channel is
  deployment-specific and out of scope for the 90-minute slice).
* No production-schedule integration, so "trip mid-shift" is detected only via odometer reset
  (plus visible `METER_FAULT`), not via comparing against a planned cutting schedule.
* No multi-plant tenancy, no external cloud services, no MQTT broker, no CSV/PDF export.
* No editing/deleting of raw packets, alerts' ack fields, or adjustment entries — by design.
