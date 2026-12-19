# Phase 2.4.4.13 Completion Report

**Branch:** `feat/naukri-confirmation-and-retry` (branched from `Prod` `586b3cb0f949b830fe6ab1943297202869467638`)  
**Status:** **GO** (for independent review; no commits, pushes, merges, or private data edits performed)

---

## 1. Root Cause Summary (Persistent `141226016227`)

Read-only verification against authenticated Naukri history confirmed:
- `job_id`: `141226016227` (Software developer @ Persistent)
- Same-account continuity verified (`ACCT_DIGEST_OK: True`, 64-char digest match).
- Naukri `v3/history-description` returned `jobId: 141226016227` with:
  - `2026-12-19 22:06:27` (`statusValue: "Applied"`)
  - `2026-12-19 22:06:28` (`statusValue: "Application Sent"`)
- JobBlitz's Easy Apply click at `2026-12-19 22:06:30.805 IST` (client/server clock within bounded window) **actually submitted** the application on Naukri, and Naukri immediately opened its post-submission `"update your profile"` chatbot (`"This helps us to recommend better jobs for you..."`).
- Because Path 2 ran before re-checking `#already-applied` / trusted submission evidence, it captured the post-submission profile-update text as an unanswered screening question (`needs_user_answer`, `pre_submission`).
- After the user dismissed the pending question (`22:13:55 IST`) and attempted Manual Single URL retry, `POST /api/naukri/auto-apply` returned HTTP `409` with a misleading `busy_job` status because `filter_unapplied_jobs` blocked `needs_user_answer` and `classify_job_block_status()` defaulted non-applied/non-uncertain blocks to `busy_job`.

---

## 2. Implemented Changes

### 2.1 Post-Apply Classification (`src/automation/naukri_apply_engine.py`)
- Recorded `job_info["pre_apply_verified"] = (not pre_click_applied)` before clicking `#apply-button`.
- Checked `_check_easy_apply_success(...)` **before** `_detect_in_app_questionnaire(...)` in `apply_to_job()` so an immediate `#already-applied` / confirmation transition is not misclassified as a pre-submission questionnaire when a post-Apply profile-update drawer opens simultaneously.
- Added `_has_profile_update_intro_banner()` and `_verify_post_apply_with_trusted_evidence()` and wired them into `_execute_path_2_questionnaire()` at `step == 0` (`not dry_run`) when `readiness_state.startswith("timeout_")` or `_has_profile_update_intro_banner(scope)` is true.
- Preserved strict confirmation safeguards: generic intro text **never** infers `applied` without trusted same-account, exact-job confirmation (`_check_easy_apply_success` or `_verify_submission_fallback`).

### 2.2 Truthful Block Classification (`src/core/db/store.py`)
- Updated `classify_job_block_status()` to return truthful status codes:
  - `shutdown` (during server shutdown)
  - `busy_job` (only when an active `leased` queue row exists)
  - `uncertain` (when `uncertain=True`)
  - `already_applied` (when `status` is `applied` or `already_applied`)
  - `needs_user_answer` (distinguishing active pending Action Center items from dismissed pre-submission records)
  - `retry_limit_reached` (when `retry_count >= 3`)
  - `skipped` (when `status == "skipped"`)
  - `blocked` (fallback; never misleadingly returns `busy_job`)

### 2.3 Explicit Manual Single URL Retry (`src/api/main.py`)
- Updated `naukri_auto_apply_api()` (`POST /api/naukri/auto-apply`) to permit explicit Manual Single URL retry **only** when:
  - `status == "needs_user_answer"`
  - `not uncertain`
  - `attempt_state == "pre_submission"`
  - `retry_count < 3`
  - `job_key not in load_pending_questions(uid)` (explicitly dismissed)
- Engine still performs fresh live Naukri duplicate verification (`#already-applied` / history) before any Apply click.
- Batch Apply and 1-Hour Autopilot (`filter_unapplied_jobs`) continue to block `needs_user_answer` records automatically.

### 2.4 Real-Browser & API Regressions (`tests/test_phase2_4_regressions.py`)
- Added `test_74_phase244_13_profile_update_chatbot_vs_pre_submission_questionnaire`:
  - Verifies Easy Apply + simultaneous profile-update chatbot classifies as `applied` (`ATTEMPT_CONFIRMED`).
  - Verifies profile-update drawer without `#already-applied` but with trusted fallback confirmation classifies as `applied` (`ATTEMPT_CONFIRMED`).
  - Verifies generic profile-update intro **without** trusted confirmation never infers `applied` (`failed` / `pre_submission`).
  - Verifies genuine pre-submission questionnaire still enters Path 2 and pauses with `needs_user_answer`.
- Added `test_75_phase244_13_block_classification_and_manual_dismissed_retry`:
  - Verifies `classify_job_block_status()` across all 9 states (`shutdown`, `busy_job`, `uncertain`, `already_applied`, `needs_user_answer` pending & dismissed, `retry_limit_reached`, `skipped`, `blocked`).
  - Verifies `POST /api/naukri/auto-apply` blocks active pending questions (`409 needs_user_answer`), permits dismissed pre-submission `needs_user_answer` retry while live `#already-applied` prevents duplicate submission (`200 already_applied`), keeps `filter_unapplied_jobs` blocking Batch/Autopilot, and blocks `uncertain` records (`409 uncertain`).

---

## 3. Read-Only Reconciliation Recommendation for Persistent (`141226016227`)

- **Confirmed Origin:** JobBlitz live Easy Apply submission on `2026-12-19 22:06:27–28 IST` (verified via same-account `v3/history-description` for `jobId=141226016227`, `statusValue="Applied"` / `"Application Sent"`), **not** a previously applied job.
- **Current Local State:** `applications` row `533` (`status="needs_user_answer"`, `uncertain=0`, `dry_run=0`, `retry_count=0`, `attempt_state="pre_submission"`), `job_queue` row `3499` (`deferred`), `pending_questions=0`, `applied_jobs.json` (`needs_user_answer`).
- **Recommended Approved Reconciliation (Out of Scope for Phase 2.4.4.13):**
  - Update `applications` row `533`, `applied_jobs.json` (`141226016227`), and `job_queue` row `3499` to `status="applied"` / `completed`, `attempt_state="confirmed"`, preserving original `applied_at`, `path="path_1_easy_apply"`, and recording reconciliation audit metadata (`naukri_history_description` `2026-12-19 22:06:27–28 IST`).
  - Do **not** retry Persistent or modify historical records during this phase.

---

## 4. Verification Results

- `.\.venv\Scripts\python.exe -m compileall -q src tests`: **PASS**
- `git diff --check`: **PASS** (0 whitespace errors)
- Secret & Privacy Scan (`src/api/main.py`, `src/automation/naukri_apply_engine.py`, `src/core/db/store.py`, `tests/test_phase2_4_regressions.py`): **PASS** (0 matches)
- Full Verification Suite (`.\.venv\Scripts\python.exe tests/run_all_verifications.py` in isolated `JOB_HUNT_STORAGE_ROOT`): **PASS — 150 tests in 297.120s (`OVERALL: ALL TESTS PASSED`)**
- Private Data Integrity:
  - `private/users/*/data/applied_jobs.json` SHA-256 unchanged: `0b19af07edbe97dc3d54057aaddd0480866d7de021a2f9c2dcf71b469558c6c3`
  - `private/jobblitz.sqlite3` untouched (`LastWriteTime: 2026-12-19 22:14:09`, `-wal` size `0` bytes)
- Phase 2.4.5 and all ON HOLD features remain paused.

**Recommendation:** **GO** for independent Phase 2.4.4.13 review.
