# JobBlitz Phase 2 Independent Code Review

**Branch:** `feat/phase2-sqlite-queue-and-recovery` (based on `Prod` `aff2205`)
**Date:** 2026-12-04
**Mode:** Read-only independent review of uncommitted Phase 2 changes

---

## 1. Executive Summary & Verdict

Phase 2 establishes a clean SQLAlchemy 2.x + SQLite WAL schema (`applications`, `job_queue`, `pending_questions`, `cron_state`), Alembic scaffolding, one-time JSON auto-migration, job-level lease primitives (`claim_next_job`, `claim_specific_job`), and concurrent non-blocking execution across Batch Apply, 1-Hour Autopilot, and Save & Re-Apply Now. All **61 offline tests** pass.

However, independent inspection identified **4 confirmed defects** (3 High, 1 Medium) and **3 potential risks / test coverage gaps**:

- **GO / NO-GO Verdict:** **NO-GO (Conditional)** — Resolve **P2-DEF-01** through **P2-DEF-04** (and strengthen `test_phase2_sqlite_queue.py`) before committing or merging `feat/phase2-sqlite-queue-and-recovery` into `Prod`.

---

## 2. Confirmed Defects

### P2-DEF-01 [HIGH] — Dry-Run Records Block Legitimate Live Applications
- **Evidence:**
  - `src/automation/naukri_scraper.py:359-361`: `if entry_status in ("applied", "submitted", "uncertain") or entry.get("uncertain"): continue`
  - `src/core/db/store.py:249-250` (`enqueue_job`): `if app_row is not None and (app_row.status in ("applied", "submitted", "uncertain") or app_row.uncertain): return {"enqueued": False, "reason": "already_applied_or_uncertain"}`
- **Reproduction:** Run Batch Apply or Autopilot with `dry_run=True` on job `J1`. It records `status="applied", dry_run=True` in `applications`. Next, run Live Mode (`dry_run=False`) on the same feed. Both `run_autonomous_apply_cycle` and `enqueue_job` skip `J1` as already applied.
- **Impact:** Any job tested in Dry-Run mode is permanently blocked from Live Mode application unless manually deleted from the ledger.
- **Recommended Fix:** Only treat `applied` / `submitted` as already-applied when `not dry_run` (or when the current cycle is also `dry_run=True`), allowing Live Mode (`dry_run=False`) to enqueue and apply to prior `dry_run=True` records while still blocking `uncertain` and live `applied`/`submitted` records.

### P2-DEF-02 [HIGH] — Expired-Lease Recovery Automatically Re-Queues Interrupted Submissions
- **Evidence:**
  - `src/core/db/store.py:211-225` (`_reclaim_expired_in_session`): Expired `'leased'` rows with `attempts < max_attempts` are reset to `item.status = "queued"` (`"Recovered from expired lease."`).
- **Reproduction:** Start a live apply on job `J1` (lease acquired, `attempts=1`), simulate a process crash after form submission before `complete_job_lease` executes, advance time past `lease_expires_at`, and call `recover_expired_leases()`. `J1` returns to `'queued'` and is automatically re-attempted by the next worker.
- **Impact:** Violates the requirement never to automatically retry an interrupted or uncertain submission without reconciliation, risking duplicate live applications.
- **Recommended Fix:** Transition expired `'leased'` items to `status = "uncertain"` (and upsert `applications` with `uncertain=True` if not already `applied`/`submitted`) instead of `'queued'`, requiring explicit user reconciliation before retry.

### P2-DEF-03 [HIGH] — Secondary Scrapers Bypass SQLite Job Queue & Leases
- **Evidence:**
  - `src/automation/cutshort_scraper.py`, `src/automation/indeed_scraper.py`, `src/automation/wellfound_scraper.py`, `src/automation/hirist_scraper.py`: Their `run_autonomous_apply_cycle` loops read/write `applications` via `load_ledger`/`record_ledger_entry`, but never call `enqueue_job`, `claim_specific_job`, or `complete_job_lease`.
  - `src/api/main.py:626-685` & `src/automation/hourly_apply_cron.py:35-105`: `source_workflow` is only passed to `NaukriJobScraper`.
- **Reproduction:** Run `Batch Apply` and `1-Hour Autopilot` concurrently targeting `indeed`, `cutshort`, `wellfound`, or `hirist`. Both cycles can claim and apply to the same job URL simultaneously.
- **Impact:** Duplicate application race on all secondary portals.
- **Recommended Fix:** Wire `enqueue_job` → `claim_specific_job` → `complete_job_lease` (with `try/finally` lease cleanup) into all four secondary scrapers, and propagate `source_workflow`.

### P2-DEF-04 [MEDIUM] — `HourlyApplyCron` Startup Recovery Runs Immediately Without `last_run` Cooldown
- **Evidence:**
  - `src/api/main.py:52-77` (`_startup_phase2_recovery`) calls `hourly_cron_service.start(...)` for users with `cron_state.is_running == True`.
  - `src/automation/hourly_apply_cron.py:228-262` (`_cron_loop`): Executes `run_single_cycle(dry_run=effective_dry_run)` immediately on loop entry without checking `last_run` against `DEFAULT_INTERVAL_SECONDS`.
- **Reproduction:** Enable Autopilot in Live Mode (`dry_run=False`), run a cycle, then restart the server twice within 5 minutes. Each restart immediately triggers a fresh live Autopilot cycle.
- **Impact:** Unexpected immediate live submissions on server restart.
- **Recommended Fix:** On startup recovery, compute remaining wait time from `cron_state.last_run + DEFAULT_INTERVAL_SECONDS` and sleep before the first cycle if the interval has not elapsed.

---

## 3. Potential Risks & Test Review

### Potential Risks
1. **[MEDIUM] `create_all()` vs Alembic & PostgreSQL Partial Unique Index (`src/core/db/engine.py:66-74`, `models.py:55-58`):** `init_db()` runs `Base.metadata.create_all()` without stamping `alembic_version`, so running `alembic upgrade head` against an already-initialized DB will fail with `table already exists`. Additionally, `JobQueueItem` lacks a partial unique index on `(user_id, job_id) WHERE status IN ('queued', 'leased')` for PostgreSQL concurrency.
2. **[MEDIUM] Concurrent Playwright `storage_state` Contention:** Concurrent `Batch Apply`, `1-Hour Autopilot`, and `Save & Re-Apply Now` open separate `BrowserFactory` sessions against the same `naukri_state.json`, risking concurrent cookie-file writes or portal anti-bot throttling.
3. **[MEDIUM] Dual-Write Crash Window & Cancellation Lease Cleanup (`naukri_scraper.py:428-506`):** SQLite + JSON mirror writes are not atomic together, and `asyncio.CancelledError` (`BaseException`) in `naukri_scraper.py` bypasses `except Exception:` (leaving the lease until expiration instead of releasing/marking `uncertain` in `finally`).

### Review of `tests/test_phase2_sqlite_queue.py`
- `test_01`: Instantiates `Config("alembic.ini")` without actually executing `alembic.command.upgrade(cfg, "head")` on a fresh temporary database.
- `test_03`: Mocks `_execute_scrape_and_apply` and `HourlyApplyCron.run_single_cycle` rather than running two real `NaukriJobScraper.run_autonomous_apply_cycle` instances concurrently against `job_queue` leases.
- Missing tests for `dry_run=True` → `dry_run=False` (Live Mode) non-blocking behavior (`P2-DEF-01`) and interrupted-lease `uncertain` handling (`P2-DEF-02`).

---

## 4. Independent Validation Results

Executed read-only on `feat/phase2-sqlite-queue-and-recovery`:
- `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` → **Exit code 0**
- `.\.venv\Scripts\python.exe tests/run_all_verifications.py` → **`Ran 61 tests in 53.245s` — `OK` (`OVERALL: ALL TESTS PASSED`)**
- `git diff --check` → **Exit code 0**

`Prod`, `main`, real `private/` data, and credentials remain untouched.
