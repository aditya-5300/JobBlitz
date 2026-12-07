# Phase 2.4.3.1 Independent Release Verification

- **Branch Reviewed:** `feat/live-application-reliability` (based on `Prod` `99f5eb53654322158495ea39e1c5801d8d2bc700`; `Prod` and `main` untouched)
- **Reference Docs:** `docs/PHASE2_4_3_FINAL_REVIEW.md`, `docs/PHASE2_4_3_1_COMPLETION_REPORT.md`
- **Verdict:** **NO-GO** (3 confirmed release blockers; do not commit or push until resolved)

---

## 1. Verification Command Results

| Check | Result |
| :--- | :--- |
| `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` | **Passed** (exit `0`) |
| `git diff --check` | **Passed** (exit `0`) |
| Secret Scan (`git diff 99f5eb5` + untracked `docs/*.md`) | **`Secret hits: 0 []`** |
| `.\.venv\Scripts\python.exe tests/run_all_verifications.py` | **Ran 89 tests in 76.086s — OK (`OVERALL: ALL TESTS PASSED`)** |

---

## 2. Confirmed Blockers

### [BLOCKER-01] `wait_for_active_workers(timeout=8.0)` Timeout Still Releases Process Lock While Workers Remain Active
- **Files / Lines:**
  - `src/api/main.py:82-100` (`_release_process_lock_on_shutdown`)
  - `src/core/locks.py:40-67`, `122-149` (`wait_for_active_workers`, `release_process_lock`, `atexit.register`)
- **Evidence:**
  1. `_release_process_lock_on_shutdown()` awaits `asyncio.to_thread(wait_for_active_workers, 8.0)`, ignores the boolean return value (`False` on timeout), and unconditionally calls `release_process_lock()` at line 100.
  2. Direct behavioral reproduction with an active worker registered (`register_active_worker()`) and `wait_for_active_workers` returning `False`:
     - `LOCK_STILL_HELD_AFTER_TIMEOUT: False` — `private/.jobblitz.process.lock` (`_PROCESS_LOCK_HANDLE`) was unlocked and closed while the worker was still active.
  3. Additionally, `register_active_worker()` is only wrapped around `execute_leased_apply_cycle` (`src/automation/apply_cycle_helper.py:158-376`), not around `run_autonomous_apply_cycle` discovery (`scrape_recent_jobs` Playwright browser work) or `resolve_and_reapply` browser sessions, and `test_14` Subcase C (`tests/test_phase2_4_regressions.py:758-762`) never exercised `_release_process_lock_on_shutdown()` or timeout behavior.
- **Impact:** A second server process can acquire `.jobblitz.process.lock` and run concurrently while browser automation, executor futures, or SQLite lease persistence from the shutting-down process is still running.

### [BLOCKER-02] `_check_easy_apply_success` Accepts Negative Confirmation Text and Unscoped Wrong-Job Text
- **Files / Lines:**
  - `src/automation/naukri_apply_engine.py:465-510` (`_check_easy_apply_success`)
- **Evidence:**
  1. `confirm_phrases` checks substring `"successfully applied"` (`line 486`) without rejecting negations (`"unsuccessfully applied"`, `"not applied"`, `"failed"`, `"could not"`, `"unable to"`).
  2. `_check_easy_apply_success` does not receive or validate `job_info` (job title / company / job ID) against `"applied to <role>"` toast text.
  3. Direct behavioral reproduction against `_check_easy_apply_success`:
     - `negative_phrase -> True` for `.apply-message` text `"Unsuccessfully applied to this job"`
     - `wrong_job -> True` for `.apply-message` text `"Applied to Java Developer"` on `https://www.naukri.com/job-listings-genai-100000000123`

### [BLOCKER-03] Pre/Post-Click Tracking Missing Across Path 2 (Questionnaire) and Path 3 (External ATS)
- **Files / Lines:**
  - `src/automation/naukri_apply_engine.py:209-221` (External button click before `_execute_path_3_external`)
  - `src/automation/naukri_apply_engine.py:565-741` (`_execute_path_2_questionnaire`)
  - `src/automation/naukri_apply_engine.py:933-945` (`_execute_path_3_external`)
  - `src/automation/apply_cycle_helper.py:212-227`
- **Evidence:**
  1. When `is_external_button` is `True` (`naukri_apply_engine.py:215`), `external_btn.click()` executes without setting `result["clicked_apply"] = True`, and `_execute_path_3_external` returns `out` (`lines 933-945`) with no `"clicked_apply"` key.
  2. `_execute_path_2_questionnaire` returns new dicts (`lines 609, 721, 734`) without `"clicked_apply"` even after clicking `apply_btn` (`line 240`) and/or `next_btn` (`line 714`).
  3. In `apply_cycle_helper.py:212-216`, if a Path 2 or Path 3 attempt returns `status in ("error", "failed")` during shutdown, `res.get("clicked_apply", False)` evaluates to `False` and requeues the job (`requeue_on_shutdown=True`), even if submission/click already occurred.

---

## 3. Verified Areas (Passed Inspection)

- **Dry-Run -> Live Promotion (`naukri_scraper.py:640-730`, `store.py:511-520`, `test_13`):** Verified end-to-end `run_autonomous_apply_cycle(dry_run=True)` preserves live-queued items, and `run_autonomous_apply_cycle(dry_run=False)` with empty scrape promotes eligible Dry-Run backlog while revalidating preferences, posting age, ledger exclusions, and `previous_history`.
- **Historical Reconciliation (`store.py:1121-1160`):** Verified read-only `generate_historical_reconciliation_report(uid)` separates `verified_overwritten_dry_run_count` (`extra_json["previous_history"]`) from `potential_untracked_overwrites_count` and documents `recovery_limitations` without mutating records.
- **Pre-Click vs Post-Click in Path 1 (`apply_cycle_helper.py:216-232`, `test_14`):** Confirmed Path 1 `applied` and `uncertain` results are preserved during shutdown, and pre-click Path 1 shutdown errors requeue without consuming retries.

---

## 4. Required Fixes Before Re-Review
1. In `src/api/main.py:_release_process_lock_on_shutdown()`, do **not** call `release_process_lock()` if `wait_for_active_workers()` returns `False` (let `atexit` / OS process exit release the handle only after active workers finish, or wait/drain until `_ACTIVE_WORKERS == 0`); also register active workers around discovery (`scrape_recent_jobs`) and `resolve_and_reapply` browser/DB work.
2. In `src/automation/naukri_apply_engine.py:_check_easy_apply_success()`, reject negative/failure phrases before matching positive phrases, and pass/validate `job_info` so `"applied to <other job>"` cannot confirm a mismatched job.
3. Propagate explicit `clicked_apply` (and Path 2/Path 3 submit-click state) through `_execute_path_2_questionnaire` and `_execute_path_3_external` (including `is_external_button` click), and add behavioral tests for Path 2/3 shutdown, negative/wrong-job confirmation rejection, and `wait_for_active_workers` timeout lock preservation.
