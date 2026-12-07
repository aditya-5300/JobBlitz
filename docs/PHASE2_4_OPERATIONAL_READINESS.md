# Phase 2.4 Operational Readiness Report (`Prod` @ `731904b`)

- **Branch / Commit:** `Prod` at `731904b2f8c553fb7488a8533cea1194ad6fc084` (`## Prod...origin/Prod`, clean working tree)
- **Scope:** Post-merge read-only operational readiness check (Naukri-only; `REL-02` secondary portals, Autonomous Screening Intelligence, RAG, and LLM activation remain **ON HOLD**).
- **Operational Verdict:** **GO** (ready to run after cleanly stopping the currently running pre-merge server holding `private/.jobblitz.process.lock`)

---

## 1. Environment, Database & Process Lock Readiness

- **Python / `.venv`:** `D:\JobBlitz\.venv\Scripts\python.exe` (`Python 3.12.12`)
  - `fastapi 0.165.0`, `uvicorn 0.54.0`, `sqlalchemy 2.1.9`, `alembic 1.20.1`, `playwright` importable.
- **Process Lock (`private/.jobblitz.process.lock`):**
  - **Confirmed Issue (Active Process):** `private/.jobblitz.process.lock` is currently locked by an existing running Python process (`PermissionError` on read due to Windows `msvcrt` exclusive lock). Starting a second instance will fail `enforce_single_process()`, and the running instance will not pick up `731904b` until restarted.
- **Isolated Database Backup Check (`private/jobblitz.sqlite3`):**
  - Alembic revision: `0002_phase2_1_active_claim_uniqueness` (up to date; zero pending migrations).
  - `cron_state`: `is_running=0`, `dry_run=0`, `active_portals=["naukri"]`, `total_cycles=36`.
  - `job_queue`: `completed=67`, `failed=71`, `uncertain=4` (`0` active `queued`/`leased` rows).
  - `applications`: `180` confirmed live (`applied`, `dry_run=0`), `52` dry-run `applied`, `45` live `failed`, `5` dry-run `failed`, `2` dry-run `error`, `1` `needs_user_answer`, `2` dry-run `uncertain`.

---

## 2. Effective Non-Sensitive Configuration & Live-Safety Check

- **Global / New-User Defaults (`GET /api/settings/worker` offline probe):**
  - `MAX_JOB_AGE_DAYS`: `30`
  - `APPLY_LIMIT`: `100`
  - `MAX_PAGES_PER_FEED`: `50`
  - `MAX_DISCOVERED_JOBS`: `1000`
  - `MAX_QUEUE_BACKLOG`: `1000` (verified expandable via `POST /api/settings/worker` up to `5000`, e.g. `2000` returned `{"status": "success"}`)
  - `CRON_INTERVAL_SECONDS`: `3600` (60-minute cadence)
  - `CRON_DRY_RUN`: `True`
- **Saved Local User Settings (`private/users/*`, non-sensitive keys only):**
  - `1` local user directory with explicit saved values: `CRON_DRY_RUN=False`, `APPLY_LIMIT=100`, `MAX_JOB_AGE_DAYS=30`, `CRON_INTERVAL_SECONDS=3600`.
- **Unexpected Live-Automation Safety:**
  - Because `cron_state.is_running == 0`, restarting the server will **not** auto-start Autopilot or trigger unexpected live applications.
  - Because the saved user profile has `CRON_DRY_RUN=False` and `APPLY_LIMIT=100`, manual UI testing should explicitly select **Dry-Run** (or use a separate test account) before clicking **Batch Apply** or **Start Autopilot**.

---

## 3. Isolated Offline Operational Probe (`TestClient(app)`)

- `GET /api/queue/status` returned all `17` telemetry keys (`backlog_saturated`, `confirmed_live`, `deferred`, `deferred_discovery`, `discovered`, `dry_run`, `eligible`, `expired`, `failed`, `feed_cursor`, `feed_pages`, `last_scan_at`, `processing`, `queued`, `queued_dry_run`, `queued_live`, `uncertain`).
- Verified `HourlyApplyCron._compute_initial_delay_seconds()` returns `1200.0s` for a `+20m` future `next_run`.
- Verified dry-run/live isolation, persistent backlog, deferred recovery, `discovery_state` preservation, independent workflows, and duplicate prevention across the `84`-test suite on `Prod`.

---

## 4. Exact Startup Instructions

1. Stop the currently running JobBlitz server process holding `private/.jobblitz.process.lock` (e.g., `Ctrl+C` in its console window).
2. Launch the dashboard from `D:\JobBlitz`:
   ```powershell
   cd D:\JobBlitz
   .\start_dashboard.ps1
   ```
   *(Executes `D:\JobBlitz\.venv\Scripts\python.exe -m uvicorn src.api.main:app --host 127.0.0.1 --port 8001 --workers 1`.)*
3. Open `http://127.0.0.1:8001`, confirm **Execution Mode = Dry-Run** before any test run, and inspect the Discovery & Backlog Telemetry Bar.
