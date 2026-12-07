# Phase 2.4.3.2 Independent Release Verification

- **Branch Reviewed:** `feat/live-application-reliability` (based on `Prod` `99f5eb53654322158495ea39e1c5801d8d2bc700`; `Prod` and `main` untouched)
- **Reference Docs:** `docs/PHASE2_4_3_1_FINAL_REVIEW.md`
- **Verdict:** **NO-GO** (2 remaining blockers confirmed by behavioral probes; do not commit or push until resolved)

---

## 1. Verification Command Results

| Check | Result |
| :--- | :--- |
| `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` | **Passed** (exit `0`) |
| `git diff --check` | **Passed** (exit `0`) |
| Secret Scan (`git diff 99f5eb5` + untracked files) | **`Secret hits: 0 []`** |
| `.\.venv\Scripts\python.exe tests/run_all_verifications.py` | **Ran 92 tests in 76.097s — OK (`OVERALL: ALL TESTS PASSED`)** |

---

## 2. Before / After Evidence on Previous Blockers

1. **Previous BLOCKER-01 (Shutdown Lock Timeout & Worker Tracking) — RESOLVED:**
   - **Before:** `LOCK_STILL_HELD_AFTER_TIMEOUT: False` (`_release_process_lock_on_shutdown` unlocked `.jobblitz.process.lock` even when `wait_for_active_workers(8.0)` returned `False`).
   - **After (Probe 1):** `PROBE1_HELD_ON_TIMEOUT: True RELEASED_AFTER_WORKER: True`. `safe_playwright_exec` (`src/automation/browser_factory.py:72-103`), `run_autonomous_apply_cycle` (`src/automation/naukri_scraper.py:520-547`), `resolve_and_reapply` (`src/automation/pending_questions_manager.py:216-310`), and `execute_leased_apply_cycle` (`src/automation/apply_cycle_helper.py:158-376`) all register active workers and hold the lock until executor/browser/DB cleanup completes, including across `asyncio.CancelledError`.
2. **Previous BLOCKER-02 (Negative Phrases & Wrong-Job Toast) — PARTIALLY RESOLVED (New Blocker Found):**
   - **Before:** `negative_phrase -> True`, `wrong_job -> True`.
   - **After (Probe 2):** `negative_phrase -> False`, `wrong_job -> False`, **but** `overlapping_title -> True` and `overlapping_company_diff_role -> True` (details below).
3. **Previous BLOCKER-03 (Unified Submission State) — PARTIALLY RESOLVED (Exception Path Gap Found):**
   - `src/automation/submission_state.py` enforces explicit `pre_submission` / `submission_attempted` / `confirmed` / `unknown` across Path 1, Path 2, Path 3, `ats_engine.py`, `apply_cycle_helper.py`, and `pending_questions_manager.py`, and missing state defaults to `unknown` (never requeued on shutdown). However, an unhandled exception inside Path 2/3 can still fall back to `result["attempt_state"] = ATTEMPT_PRE_SUBMISSION` in `apply_to_job`.

---

## 3. Remaining Confirmed Blockers

### [BLOCKER-01] `_check_easy_apply_success` Confirms Overlapping But Different Job Titles & Mismatched Roles Sharing Company Name
- **Files / Lines:** `src/automation/naukri_apply_engine.py:471-548` (`_check_easy_apply_success`)
- **Evidence (Direct Behavioral Probe):**
  - Target job: `job_info = {'job_id': '100000000123', 'title': 'Senior GenAI Python Engineer', 'company': 'Acme AI'}`
  - `Applied to Senior Python Backend Role` -> **`True`** (false positive due to single-token overlap on `"senior"` / `"python"`)
  - `Applied to Java Architect at Acme AI` -> **`True`** (false positive due to company-token overlap on `"acme"` despite completely different role `"Java Architect"`)
- **Root Cause:** `_check_easy_apply_success` uses `any(tok in txt for tok in identity_tokens)` where a single overlapping word from `title` or `company` confirms the toast, without verifying full normalized title containment or token coverage / rejecting mismatched role phrases.

### [BLOCKER-02] Unhandled Exceptions Inside Path 2 / Path 3 Fall Back to `attempt_state="pre_submission"` in `apply_to_job`
- **Files / Lines:** `src/automation/naukri_apply_engine.py:128`, `210-221`, `263`, `272`, `296`, `338-355`
- **Evidence:**
  - `apply_to_job` initializes `result["attempt_state"] = ATTEMPT_PRE_SUBMISSION` at line `128`.
  - When `is_external_button=True` (`line 210`), `result["clicked_apply"]` remains `False` and `result["attempt_state"]` remains `ATTEMPT_PRE_SUBMISSION` when entering `_execute_path_3_external`.
  - If an unhandled exception escapes `_execute_path_3_external` (after an inner ATS submit click) or `_execute_path_2_questionnaire` back to `apply_to_job`'s `except Exception` (`line 338`), `result.get("clicked_apply")` is `False` (for `is_external_button`) so `apply_to_job` returns `status="error"` with `attempt_state="pre_submission"` — which `should_requeue_on_shutdown()` would treat as proven unsubmitted and requeue during shutdown.

---

## 4. Required Fixes Before Commit / Push
1. Strengthen `_check_easy_apply_success` job-identity binding in `src/automation/naukri_apply_engine.py` so token overlap alone cannot confirm a different job title (require full normalized title match or strict majority/all distinctive title tokens + no conflicting role mismatch, and if `"applied to <role>"` is present, verify the role portion matches the target title rather than only company name).
2. In `src/automation/naukri_apply_engine.py`, set `result["attempt_state"] = ATTEMPT_UNKNOWN` before invoking `_execute_path_2_questionnaire` or `_execute_path_3_external` (or mark `result` with inner submission state before raising) so an unhandled exception inside Path 2/3 never falls back to `ATTEMPT_PRE_SUBMISSION`.
3. Add behavioral regressions in `tests/test_phase2_4_regressions.py` for overlapping-title / company-only-overlap rejection and unhandled Path 2/3 exception `attempt_state == "unknown"` during shutdown.
