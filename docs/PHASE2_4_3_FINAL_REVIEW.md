# Phase 2.4.3 Final Release Review — Live Application Reliability

- **Branch Reviewed:** `feat/live-application-reliability` (based on `Prod` `99f5eb5`; `Prod` and `main` untouched)
- **Reference Docs:** `docs/PHASE2_4_LIVE_EXECUTION_DIAGNOSIS.md`, `docs/PHASE2_4_3_COMPLETION_REPORT.md`
- **Verdict:** **NO-GO** (2 confirmed blockers + 2 test/reconciliation gaps; do not commit/push until resolved)

---

## 1. Verification Command Results

| Check | Result |
| :--- | :--- |
| `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` | **Passed** (exit `0`) |
| `git diff --check` | **Passed** (exit `0`) |
| Secret Scan on `99f5eb5..HEAD` | **`Secret hits: 0`** |
| `.\.venv\Scripts\python.exe tests/run_all_verifications.py` | **Ran 89 tests in 66.471s — OK (`OVERALL: ALL TESTS PASSED`)** |

---

## 2. Confirmed Blockers

### [BLOCKER-01] `apply_cycle_helper.py` Requeues Already-Submitted Live Work on Shutdown & `main.py` Releases Process Lock Early
- **Files / Lines:**
  - `src/automation/apply_cycle_helper.py` lines `205–219`
  - `src/api/main.py` lines `82–84` (`_release_process_lock_on_shutdown`)
  - `src/core/locks.py` lines `91–107` (`release_process_lock`)
- **Details:**
  1. In `apply_cycle_helper.py:206`, `if is_shutting_down() or "cannot schedule new futures after shutdown" in raw_msg.lower():` executes **before** checking `res_status`. If `is_shutting_down()` turns `True` while `apply_fn(job)` is finishing a live Apply (`res_status == "applied"` or `"uncertain"`), `complete_job_lease(..., "queued", requeue_on_shutdown=True)` **requeues an already-submitted/ambiguous live job**, risking a duplicate application on restart. Only provably unsubmitted pre-click failures (e.g., `res_status in ("error", "failed")` due to executor shutdown before clicking Apply) should be requeued; post-click `"applied"` must record `"applied"`, and `"uncertain"` or mid-flight shutdowns must remain `"uncertain"`.
  2. In `src/api/main.py:82-84`, `@app.on_event("shutdown")` calls `release_process_lock()`, which sets `_SHUTDOWN_EVENT` **and immediately unlocks `private/.jobblitz.process.lock`** before active background Autopilot/Batch Apply tasks have drained. `mark_shutting_down()` should fire on shutdown start, while `release_process_lock()` should wait until active tasks drain (or `atexit` / final cleanup).

### [BLOCKER-02] Overly Broad `:has-text('Applied to')` Selector in `_check_easy_apply_success` & Incomplete Behavioral Coverage in `test_12`
- **Files / Lines:**
  - `src/automation/naukri_apply_engine.py` lines `463–509` (`_check_easy_apply_success`)
  - `tests/test_phase2_4_regressions.py` lines `486–556` (`test_12_phase243_easy_apply_confirmation_variants`)
- **Details:**
  1. `toast_selectors` in `_check_easy_apply_success()` begins with `":has-text('Applied to')"` and `"div:has-text('Applied to')"` without constraining to a toast/status container or excluding job descriptions (`"can be applied to"`), so arbitrary JD or sidebar text containing `"applied to"` matches `pre_click_applied` or post-click confirmation.
  2. `test_12` covers transient toast and generic false-success text, but does **not** behaviorally test pre-existing `"Applied"` state, questionnaire detection, external popup/redirect, or timeout without confirmation.

---

## 3. Additional Findings (Non-Blocking / Coverage Gaps)

### [GAP-01] `test_13` Bypasses `run_autonomous_apply_cycle` Promotion Path
- **Files / Lines:** `tests/test_phase2_4_regressions.py:558-604`
- **Details:** `test_13` sets `with patch.object(scraper, "scrape_recent_jobs", return_value=[]):` and then invokes `execute_leased_apply_cycle` directly with a hardcoded `apply_queue` instead of calling `scraper.run_autonomous_apply_cycle(dry_run=False)`, leaving `naukri_scraper.py:690-700` promotion untested end-to-end.

### [GAP-02] Historical Overwritten Dry-Run Count Uses Only New `previous_history` Field
- **Files / Lines:** `src/core/db/store.py:1115-1145` (`generate_historical_reconciliation_report`)
- **Details:** `overwritten_dry_run_count` inspects `extra_json["previous_history"]`, which did not exist prior to Phase 2.4.3 (`0` detected on the `100` historical `21:49` shutdown error rows vs `3` overwritten Dry-Run records observed during the `21:49` incident).

---

## 4. Recommended Minimal Fixes Before Re-Review
1. In `apply_cycle_helper.py:206`, only requeue on shutdown (`requeue_on_shutdown=True`) when `res_status in ("error", "failed")` AND `"cannot schedule new futures after shutdown"` / `pre_click` failure; preserve `"applied"` and `"uncertain"` results even if `is_shutting_down()` is set.
2. Separate `mark_shutting_down()` (called at start of `@app.on_event("shutdown")`) from `release_process_lock()` (called only after background tasks/executors finish draining).
3. Restrict `_check_easy_apply_success` to toast/banner/button elements (remove bare `":has-text('Applied to')"` root selector and ignore `.job-desc` / JD body text).
4. Expand `test_12` and `test_13` to behaviorally cover pre-existing `"Applied"`, questionnaire, external popup, redirect, timeout, and `run_autonomous_apply_cycle(dry_run=False)` promotion with empty scrape.
