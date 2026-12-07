# JobBlitz Phase 2.3 Completion Report (Naukri-Only Release)

**Branch:** `feat/phase2-sqlite-queue-and-recovery` (based on `Prod` `aff2205`)
**Date:** 2026-12-07
**Verdict:** **GO (Naukri-Only Release)** — `REL-01` and `REL-03` are resolved, secondary portal (`indeed`, `cutshort`, `wellfound`, `hirist`) live automation is disabled ON HOLD (`REL-02`), and **75/75 offline tests** pass.

---

## 1. Resolved Defects

### `REL-01` [MEDIUM] — Lease Heartbeat Integrated into `_execute_retry_failed_jobs()`
- **Change (`src/api/main.py`):**
  - Wrapped `engine.apply_to_job(...)` inside `_execute_retry_failed_jobs()` with `run_with_lease_heartbeat(uid=uid, queue_id=claim["queue_id"], worker_id=worker_id, coro=apply_coro, lease_seconds=300, heartbeat_interval=60.0)`.
  - Added `except LeaseLostError:` handling to record `status="uncertain"`, `uncertain=True` without calling `complete_job_lease()` (preserving stale-ownership rejection) and without retrying automatically.
  - Preserved `asyncio.CancelledError` and exception handling.
- **Verification:** `test_13_phase2_3_retry_heartbeat_reconcile_guard_and_secondary_hold` reproduces `LeaseLostError` and `asyncio.CancelledError` inside `_execute_retry_failed_jobs()` and confirms both mark the application `uncertain`.

### `REL-03` [LOW] — `reconcile_uncertain_job()` Restricted to Uncertain Records
- **Change (`src/core/db/store.py`):**
  - Updated `reconcile_uncertain_job()` to require `rec.uncertain or rec.status == "uncertain"` before modifying `ApplicationRecord` or `JobQueueItem`.
  - Non-uncertain records (`applied`, `failed`, `needs_user_answer`, `queued`) are rejected (`False` / HTTP `404` from `POST /api/jobs/reconcile`) without modification.
- **Verification:** `test_13` verifies `applied`, `failed`, and `needs_user_answer` records are rejected and left unmodified.

---

## 2. Deferred Issues (`REL-02` — ON HOLD)

- **Secondary Portals (`indeed`, `cutshort`, `wellfound`, `hirist`) Kept ON HOLD:**
  - Per Phase 2.3 scope, `src/automation/indeed_scraper.py`, `cutshort_scraper.py`, `wellfound_scraper.py`, and `hirist_scraper.py` were **not modified**.
  - **Known Duplicate Risk (Deferred):** Those four scrapers still compute `md5(title_company_url)[:12]` in `_make_job_id()`, which differs from `canonicalize_job_id(url, portal)` used by `/api/auto-apply/run`.
  - **Mitigation Enforced:** Secondary **live** automation (`dry_run=False`) is disabled across all live entry points:
    - `MultiPortalApplyEngine.apply_to_job()` (`src/automation/portal_apply_engine.py`)
    - `_execute_retry_failed_jobs()` and `/api/auto-apply/run` (`src/api/main.py`)
    - `HourlyApplyCron` (`src/automation/hourly_apply_cron.py`, defaulting `active_portals` to `["naukri"]` and skipping secondary portals in Live Mode)

---

## 3. Changed Files (Phase 2.3 Delta)

- `src/api/main.py` (`_execute_retry_failed_jobs` heartbeat & secondary live hold, `/api/auto-apply/run` secondary live hold, `naukri_auto_apply_api` `_uuid` import)
- `src/core/db/store.py` (`reconcile_uncertain_job` uncertain-only guard)
- `src/automation/portal_apply_engine.py` (`MultiPortalApplyEngine.apply_to_job` secondary live hold)
- `src/automation/hourly_apply_cron.py` (default `active_portals=["naukri"]`, skip secondary portals in Live Mode)
- `tests/test_phase2_1_regressions.py` (`test_13_phase2_3_retry_heartbeat_reconcile_guard_and_secondary_hold`)
- `docs/PHASE2_3_COMPLETION_REPORT.md`

---

## 4. Actual Validation Results

Executed on `feat/phase2-sqlite-queue-and-recovery`:
- `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` → **Exit code 0**
- `.\.venv\Scripts\python.exe tests/run_all_verifications.py` → **`Ran 75 tests in 56.081s` — `OK` (`OVERALL: ALL TESTS PASSED`)**
- `git diff --check` → **Exit code 0**

---

## 5. Remaining Risks & Final Verdict

- **Secondary portals (`REL-02`):** Remain ON HOLD until `_make_job_id()` is migrated to `canonicalize_job_id()` in a future phase.
- **Cross-portal duplicate listings:** Out of scope for Phase 2; Naukri-only release deduplicates deterministically by canonical Naukri `job_id` across Batch Apply, 1-Hour Autopilot, Retry Failed, Save & Re-Apply Now, and `/api/naukri/auto-apply`.

**Verdict:** **GO (Naukri-Only Release)** — Ready for commit/review on `feat/phase2-sqlite-queue-and-recovery` (`Prod` and `main` remain untouched).
