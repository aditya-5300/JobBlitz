# Phase 2.4.4.11 Queue Reliability Root Cause Analysis (Dec 9 21:46–21:52 IST)

- **Target**: `D:\JobBlitz` on `Prod` (`c70f1bb26276deb49046158930d6e6bebf54b90b`)
- **Incident Window**: `2026-12-09 21:46:46` – `21:52:07 IST`
- **Verdict**: **NO-GO** for Live Batch/Autopilot until `requeue_deferred_jobs()` and UI/scheduler error handling are fixed (Read-Only RCA; no code or private DB changes made).

---

## 1. Runtime Safety & Logical DB Baseline Changes

- **Runtime State**: Ports `8000`/`8001` stopped (`0`), `LOCK_OK: True`, `ACTIVE_WORKERS: 0`, `LEASED_JOBS: 0`, `ACTIVE_CRON_USERS_COUNT: 0`.
- **New Logical DB Baseline** (`D:\JobBlitz\private\jobblitz.sqlite3`):
  - `a7eaf1149e35b5e73b33ab2ed809dd2584a9955f2760d3e04d200c1c4f5bcbf7`
  - Table counts: `applications=532`, `job_queue=3498`, `pending_questions=0`, `cron_state=3`, `alembic_version=1`.
- **Changes Since Prior Baseline (`ef149ba74debd99a9cca66d655b94da7958d7392b7314f44811dc35f7b7f55da`)**:
  1. **Meera Pending Question Dismissal (`21:47:28 IST`)**: `DELETE /api/naukri/pending-questions/251126034129` (`src/api/main.py:1517`) removed `251126034129` from `pending_questions` (`1 -> 0`).
  2. **Resume Upload & Sync (`21:47:42–21:48:02 IST`)**: Saved `Aditya_Pawar.pdf` and synced `candidate_resume.pdf` to Naukri profile.
  3. **Worker Settings Update (`21:48:13 IST`)**: `POST /api/settings/worker` updated `APPLY_LIMIT` from `1` to `25` (`CRON_INTERVAL_SECONDS=3600`, `MAX_JOB_AGE_DAYS=30`, `CRON_DRY_RUN=False`, `MAX_DISCOVERED_JOBS=10`, `MAX_QUEUE_BACKLOG=1000`).
  4. **Autopilot Toggle On/Off (`21:48:24` & `21:51:57 IST`)**: `cron_state` for `a795c25856b182adda16a575722b6f51` updated to `total_cycles=43`, `last_run='2026-12-09T21:48:24.787879'`, `active_portals_json='["naukri", "cutshort", "indeed", "wellfound", "hirist"]'`, `dry_run=0`, `is_running=0`.

---

## 2. Confirmed Root Cause: `UNIQUE constraint failed: job_queue.user_id, job_queue.job_id`

### Schema & Partial Unique Index
- `job_queue` has partial unique index `uq_job_queue_active_user_job` (`alembic/versions/0002_phase2_1_active_queue_unique_index.py:38`):
  ```sql
  CREATE UNIQUE INDEX uq_job_queue_active_user_job
  ON job_queue (user_id, job_id)
  WHERE status IN ('queued', 'leased')
  ```
- SQLAlchemy session factory (`src/core/db/engine.py:61`) is configured with `autoflush=False`.

### Exact Bug in `requeue_deferred_jobs()` (`src/core/db/store.py:774–837`)
1. `NaukriJobScraper` calls `requeue_deferred_jobs(uid, max_queue_backlog=1000, dry_run=None)` (`src/automation/naukri_scraper.py:653`).
2. `queued_count=380 < 1000` (`available_slots=620`), so the loop iterates over all `233` `deferred` rows (`dry_run=False` for all 233).
3. **In-Loop Unflushed Duplicate Blindness (`store.py:825–836`)**:
   - Inside `for row in deferred_rows:`, `active_conflict` queries SQLite for `status IN ('queued', 'leased')`.
   - Because `autoflush=False`, setting `row.status = "queued"` on an earlier `deferred` row is **not** flushed to SQLite before the next iteration's `SELECT` runs.
   - When two `deferred` rows share the same `(user_id, job_id)` — specifically **`251126034129` row `3496` (`direct_apply`) and row `3497` (`resolve_question`)** — **both** pass `active_conflict is None` and are mutated in-memory to `status='queued'`.
   - On transaction commit, SQLite flushes all 233 updates at once and raises `(sqlite3.IntegrityError) UNIQUE constraint failed: job_queue.user_id, job_queue.job_id` on `uq_job_queue_active_user_job`.
4. **Missing Terminal/Active Application & Queue Exclusion (`store.py:801–821`)**:
   - `blocked_reclaim_jids` only checks `PendingQuestionRecord` and `ApplicationRecord.status == 'needs_user_answer'`.
   - It fails to exclude `ApplicationRecord` rows in `('applied', 'already_applied', 'uncertain', 'in_progress', 'needs_review', 'skipped', 'failed')` or `job_queue` rows in terminal/uncertain states.
   - Consequently, once `251126034129` was dismissed from `pending_questions` at `21:47:28`, `requeue_deferred_jobs()` attempted to reactivate `3496` and `3497` despite `applications` row `532` (`status='uncertain'`, `uncertain=1`) and `job_queue` row `3498` (`status='uncertain'`). Likewise, row `3273` (`271126500565`) has `applications.status='failed'` alongside `deferred`.

### Inspected Rows & Overlap Breakdown
- **Rows `3243–3250`**: `naukri`, `batch_apply`, `status='deferred'` (`err='Temporarily deferred: does not match current search keywords.'`), distinct `job_id`s, overlapping only with historical `skipped` rows (`228` of the `233` `deferred` rows overlap with `skipped` history).
- **Rows `3496–3498` (`job_id='251126034129'`)**:
  - `3496`: `direct_apply`, `deferred` (`Paused: Question 'Are you currently residing in Pune ? where in pune?'...`)
  - `3497`: `resolve_question`, `deferred` (`Paused: Question 'Any PF Deduction in your current organisation?'...`)
  - `3498`: `resolve_question`, `uncertain` (`Questionnaire drawer disappeared after submit without confirmation.`)
- **Isolated Reproduction**: Calling `requeue_deferred_jobs('a795c25856b182adda16a575722b6f51', max_queue_backlog=1000, dry_run=None)` on an isolated copy of `jobblitz.sqlite3` reproduced `IntegrityError: UNIQUE constraint failed: job_queue.user_id, job_queue.job_id` and verified full transaction rollback (`BEFORE_COPY == AFTER_COPY`, `0` partial writes).

---

## 3. Portal Selection, Scheduler, Error Handling & Duplicate Protection

1. **Autopilot 5-Portal Request vs Batch Naukri-Only**:
   - In `src/api/templates/index.html:754–771`, all 5 checkboxes (`portal-naukri`, `portal-cutshort`, `portal-indeed`, `portal-wellfound`, `portal-hirist`) default to `checked`.
   - At `21:48:24`, `toggleCronAutopilot()` (`index.html:3878–3885`) read all 5 checked boxes and sent `POST /api/cron/toggle?portals=naukri,cutshort,indeed,wellfound,hirist&dry_run=false`.
   - Before `21:49:33`, the user unchecked the 4 secondary portals (`cutshort`, `indeed`, `wellfound`, `hirist`), so the 3 Batch Apply requests (`21:49:33`, `21:49:44`, `21:49:56`) sent `portals: ['naukri']`, and stopping Autopilot at `21:51:57` sent `portals=naukri`.
   - Secondary portals remain **ON HOLD**; UI defaults and Autopilot portal selection should not auto-enable ON HOLD portals.
2. **Scheduler Status (`src/automation/hourly_apply_cron.py:316–340`)**:
   - `self.last_run` and `self.total_cycles += 1` are incremented **before** `run_single_cycle()`. When `IntegrityError` is raised (`21:48:25.143`), `_cron_loop` logs the error, skips `_save_history(summary)` and `next_run` update, and keeps `is_running=True`, causing `/api/cron/status` to display `"Active (Cycles: 43)"` with no failed-cycle indicator.
3. **Raw SQL Exposure & Batch UI Loading State (`src/api/main.py:910–911`, `index.html:2884–2939`)**:
   - `scrape_and_apply_api` returns `{"status": "error", "message": str(e)}` on HTTP `500`, leaking raw SQLite/SQLAlchemy exception text to the frontend.
   - In `index.html:2884–2939`, HTTP `500` enters `else { alert('Cycle error: ...'); }` without resetting `scrape-cycle-badge` (`Scraping Active...` + `animate-pulse`) or `scrape-progress-items` spinner (only `btn` is reset in `finally`).
4. **Meera `251126034129` Duplicate Protection & Zero Submissions**:
   - All 4 failed runs (`21:48:25`, `21:49:33`, `21:49:44`, `21:49:57`) aborted in `238–618 ms` during `requeue_deferred_jobs()` before any browser launch or Apply click. Zero submissions occurred.
   - `251126034129` remains recorded as `status='uncertain'`, `uncertain=1`, `attempt_state='submission_attempted'` in both `applications` (row `532`) and `applied_jobs.json`, preserving duplicate protection against re-application.

---

## 4. Consolidated Repair Plan (For Next Implementation Phase)

1. **Conflict-Aware, Idempotent `requeue_deferred_jobs()` (`src/core/db/store.py`)**:
   - Track a `seen_promoted_jids: set[str]` within the transaction so at most **one** `deferred` row per `(user_id, job_id)` can be promoted per call.
   - Preload and exclude `job_id`s that already have:
     - any `JobQueueItem` in `('queued', 'leased', 'completed', 'uncertain', 'failed')`, or
     - any `ApplicationRecord` in `('applied', 'already_applied', 'uncertain', 'in_progress', 'needs_review', 'needs_user_answer', 'failed', 'skipped')`, or
     - any `PendingQuestionRecord`.
   - Supersede/close stale duplicate `deferred` rows (e.g. `3496`/`3497` when `uncertain` or duplicate `deferred` exists) instead of leaving them perpetually eligible for requeue.
   - Preserve `uq_job_queue_active_user_job`, leases, `source_workflow`, `attempt_state`, quota, and ledger safeguards.
2. **Sanitized Error Handling, Scheduler Failure State & Batch UI Reset**:
   - Return a sanitized error message on HTTP `500` in `scrape_and_apply_api` / `run_cron_now_api` (log full exception server-side only).
   - Track `last_cycle_status` / `last_cycle_error` in `HourlyApplyCronService` so `/api/cron/status` distinguishes `is_running` (scheduler enabled) from failed cycle execution.
   - Reset `scrape-cycle-badge` and `scrape-progress-items` cleanly on non-`cycle_completed` / HTTP `500` responses in `index.html`.
   - Uncheck ON HOLD secondary portals by default (`portal-naukri` checked only) or gate them clearly in UI.
3. **Regression Plan**:
   - Unit/integration tests on isolated SQLite DBs for: duplicate `deferred` rows (`3496`/`3497` shape), `deferred` overlapping `queued`/`leased`/`uncertain`/`applied`/`failed`, sequential & concurrent Batch + Autopilot calls, dry-run vs live filtering, and rollback on error.
   - Browser tests for Batch UI HTTP `500` badge/spinner reset and sanitized error display.
