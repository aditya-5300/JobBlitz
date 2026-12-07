# Phase 2.4.3 Completion Report — Live Application Reliability & Graceful Shutdown

- **Branch:** `feat/live-application-reliability` (branched from `Prod` `99f5eb53654322158495ea39e1c5801d8d2bc700`)
- **Reference:** `docs/PHASE2_4_LIVE_EXECUTION_DIAGNOSIS.md`
- **Scope:** Naukri live Easy Apply confirmation, `uncertain` metadata fidelity, authorized Live Mode backlog promotion, graceful shutdown handling, UI telemetry/Autopilot status clarity, and read-only historical reconciliation (`REL-02` secondary portals, Screening Intelligence, RAG, and LLM activation remain **ON HOLD**).
- **Verdict:** **GO** (All `89` offline verification tests pass; ready for code review before merge and supervised `limit=1` Live verification)

---

## 1. Root Causes & Implemented Fixes

1. **`CRITICAL-01` — Naukri Easy Apply Post-Click Confirmation (`src/automation/naukri_apply_engine.py`)**
   - **Root Cause:** Blind `asyncio.sleep(3.0)` + blocking `await popup_page_task` (`timeout=6s`) delayed DOM inspection by up to `9s`, missing transient confirmation toasts and returning `uncertain` without diagnostic screenshots.
   - **Fix:** Snapshots pre-click `"Applied"` state before clicking Apply **once**, registers `popup_page_task` (`timeout=8s`) prior to click, and polls concurrently every `0.5s` (up to `8s`) for popup, external redirect, in-app questionnaire, or fresh Easy Apply confirmation (`_check_easy_apply_success(..., allow_applied_button=(not pre_click_applied))`). Never accepts generic `"success"` or pre-existing `"Applied"` text, never clicks Apply twice, and captures a diagnostic screenshot + sanitized DOM snippet when unconfirmed in Live Mode.

2. **`HIGH-01` — `uncertain` Metadata & Prior History Preservation (`src/automation/apply_cycle_helper.py`, `src/core/db/store.py`)**
   - **Root Cause:** `apply_cycle_helper.py` passed `err_msg=None` for `res_status == "uncertain"`, and `_mark_application_uncertain_in_session()` kept prior `dry_run=1` and stale `applied_at`.
   - **Fix:** Propagates actual `error_message`, `dry_run`, `applied_at`, `proof_screenshot`, and `source_workflow` from the owned lease into `complete_job_lease()` and `_mark_application_uncertain_in_session()`, while archiving the prior attempt snapshot into `extra_json["previous_history"]` (preserving confirmed-live protection and stale-worker rejection).

3. **`MEDIUM-01` — Authorized Dry-Run → Live Backlog Promotion (`src/automation/naukri_scraper.py`)**
   - **Fix:** When running in explicitly authorized Live Mode (`dry_run=False`), `run_autonomous_apply_cycle()` now includes eligible `dry_run=True` queued/deferred backlog items without requiring rediscovery, runs full pre-apply preference/age/ledger revalidation (`_revalidate_candidate`), and promotes them atomically via `allow_live_promotion=True`. Dry-Run (`dry_run=True`) remains strictly blocked from consuming `dry_run=False` live work.

4. **Graceful Shutdown Drain (`src/core/locks.py`, `src/automation/apply_cycle_helper.py`, `src/automation/naukri_scraper.py`)**
   - **Fix:** Added `is_shutting_down()` / `mark_shutting_down()` tied to `release_process_lock()`. Discovery and apply loops stop before claiming new jobs on shutdown, and `cannot schedule new futures after shutdown` errors release unsubmitted leases back to `"queued"` (`requeue_on_shutdown=True`) without incrementing retry counts or overwriting prior successful records.

5. **UI Hero `20d` Badge, `Total Ledger History`, & Autopilot Display (`src/api/templates/index.html`, `src/automation/hourly_apply_cron.py`)**
   - Updated `#hero-timeframe-badge` dynamically via `syncScrapeTimeframeLabels()`, updated `#stat-ledger-count` on every `loadAppliedJobsHistory()` refresh, and extended `HourlyApplyCron.get_status()` + `#hero-stat-autopilot` to display actual persisted running mode and limit (`Active · Dry-Run/LIVE · Limit N (Cycle #K)`).

---

## 2. Historical Recovery Plan (Read-Only Correlation — No Auto-Repairs Performed)

Isolated read-only inspection of `private/jobblitz.sqlite3` at branch creation (`22:15 IST`) observed:
- **`37`** `job_queue` rows in `status='uncertain'` (`dry_run=0`) from Cycles `#39–#40` + Batch Apply.
- **`100`** `applications` rows with `error_message` matching `cannot schedule new futures after shutdown` (including the **`71`** rows from `21:49:10–21:49:17` and **`3`** overwritten Dry-Run records).
- Added read-only helper `generate_historical_reconciliation_report(uid)` in `src/core/db/store.py` to correlate canonical `job_id`s across `job_queue` and `applications` without mutating records.
- **Recommended Approved Recovery Steps (After Explicit User Sign-Off):**
  1. Verify against live Naukri **Applied Jobs** history which of the `37` `uncertain` live attempts actually went through on Naukri; reconcile confirmed ones via `/api/jobs/reconcile` (`mark_applied`) and genuine non-submissions (`mark_failed`).
  2. Reset or clear the `21:49` shutdown `error` rows back to eligible retry status (without auto-retrying `uncertain` rows).

---

## 3. Verification Results

- `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` — **Passed** (exit `0`)
- `git diff --check` — **Passed** (exit `0`)
- `.\.venv\Scripts\python.exe tests/run_all_verifications.py` — **Ran 89 tests in 65.716s — OK (`OVERALL: ALL TESTS PASSED`)**
  - Includes new behavioral regressions `test_12_phase243_easy_apply_confirmation_variants`, `test_13_phase243_uncertain_metadata_and_authorized_live_promotion`, and `test_14_phase243_graceful_shutdown_preserves_queue_and_retries` in `tests/test_phase2_4_regressions.py`.

## 4. Remaining Risks
- Offline tests mock Naukri Easy Apply DOM transitions; live Naukri selector/toast behavior should be verified with a supervised `limit=1` Live Mode run after merge.
