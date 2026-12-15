# PROMPTS.md — AI Prompt Log

Raw prompts sent to the AI coding assistant during this assessment, in chronological order,
including failed attempts. (Being updated live as the session continues.)

| # | Time (IST) | Prompt (verbatim) | Outcome / note |
|---|---|---|---|
| 1 | 2026-12-15 (session start) | `hii` | Greeting only; assistant replied and asked what was needed. |
| 2 | 2026-12-15 | `just go through it .... do build orr do any task` + attached file `Q4 Power Monitor Candidate Brief (1).pdf` | Assistant could not read PDF directly (model does not support PDF input); extracted text with Python `pdfplumber` after installing it. Then read the brief. |
| 3 | 2026-12-15 | `Create a Python FastAPI application with SQLite (cnc_monitor.db) served on http://localhost:8080. Create the database schema and startup seed data for:` — 5 users (Ramesh/1111 supervisor, Anitha/2222 supervisor, Meenakshi/3333 maintenance, Kavitha/4444 manager, Prakash/5555 it_admin); 12 CNC machines across 3 cells with exact kW thresholds (C1: M01, M02 VMC-850 max 15.0 off <0.15 idle 0.15–1.80 cutting 1.81–15.0; C1: M03, M04 CNC Lathe max 11.0 off <0.10 idle 0.10–1.20 cutting 1.21–11.0; C2: M05, M06 5-Axis Mill max 22.0 off <0.20 idle 0.20–2.50 cutting 2.51–22.0; C2: M07, M08 Surface Grinder max 7.5 off <0.10 idle 0.10–0.90 cutting 0.91–7.5; C3: M09, M10 Boring Mill max 18.5 off <0.20 idle 0.20–2.20 cutting 2.21–18.5; C3: M11, M12 HMC-500 max 18.5 off <0.20 idle 0.20–2.20 cutting 2.21–18.5); time-bounded `meter_assignments` mapping EM-01A..EM-12A to M01..M12 with M05 using EM-05A up to 2026-11-10T10:00:00+05:30 and EM-05B after, including a `ct_multiplier` column; append-only `raw_packets` (unique `packet_id`), `manual_adjustments` ledger (with `user_id` and `reason`), and `alerts` (with `acknowledged_by` and `rca_note`). | This was the build instruction used for the implementation (schema, seed data, API, analytics, UI, tests). |
