# Phase 2.4.4.13 Independent Final Review

**Branch:** `feat/naukri-confirmation-and-retry` (against `Prod` `586b3cb0f949b830fe6ab1943297202869467638`)  
**Decision:** **GO**

---

## 1. Review Findings & Verification

### 1.1 Post-Submission Profile-Update Chatbots vs Genuine Screening Questionnaires
- Verified in `src/automation/naukri_apply_engine.py`:
  - `apply_to_job()` snapshots `pre_apply_verified = (not pre_click_applied)` and `submission_action_at` before clicking `#apply-button`, and checks `_check_easy_apply_success(...)` **before** `_detect_in_app_questionnaire(...)`.
  - `_execute_path_2_questionnaire()` checks `_verify_post_apply_with_trusted_evidence()` at `step == 0` (`not dry_run`) when `readiness_state.startswith("timeout_")` or `_has_profile_update_intro_banner(scope)` is true.
  - Confirmation requires strict same-account, exact-job, current-attempt evidence (`_check_easy_apply_success` or `_verify_submission_fallback`). Generic intro/profile-update text never infers `applied`.

### 1.2 Persistent `141226016227` Timestamp Discrepancy (`22:06:27–28` vs `22:06:30.805 IST`)
- Verified in `private/users/*/logs/orchestrator.log`:
  - `POST /api/naukri/auto-apply` received at `2026-12-19 22:06:22.769 +05:30`.
  - `Located Apply button. Initiating application...` logged at `2026-12-19 22:06:30.805 +05:30` (`apply_btn.click()` immediately thereafter).
  - Naukri `v3/history-description` recorded `2026-12-19 22:06:27` (`Applied`) and `2026-12-19 22:06:28` (`Application Sent`) for `jobId: 141226016227` on the same authenticated account.
- **Explanation:** A ~3–4 second host clock skew (local Windows host clock ahead of Naukri's server clock) explains why Naukri's server timestamp (`22:06:27–28`) preceded the local client log (`22:06:30.805`).
- **Safeguard Preserved:** Existing `_verify_submission_fallback()` lower-bound timestamp checks (`action_sec`) and bounded upper-bound (`now_sec + 5s`) were **not weakened**. Checking `_check_easy_apply_success()` before Path 2 and inside `_verify_post_apply_with_trusted_evidence()` catches immediate `#already-applied` DOM transitions directly without relaxing cross-host timestamp bounds.

### 1.3 Ambiguous Post-Click Outcomes Hardened to `uncertain`
- **Review Fix Applied:** During independent review, `_execute_path_2_questionnaire()` was found to return `status="failed"`, `attempt_state=ATTEMPT_PRE_SUBMISSION`, `uncertain=False` when `step == 0` hit `context_destroyed`, `timeout_*`, `empty_prompt_context_lost`, or an unconfirmed post-Apply profile-update banner even when `submission_action_at` was set (post-click without proof of non-submission).
- Updated `_execute_path_2_questionnaire()` so any ambiguous post-click outcome (`submitted_in_drawer` or `not dry_run and job_info.get("submission_action_at")` on `context_destroyed`, `timeout_*`, `empty_prompt_context_lost`, or unconfirmed `is_profile_update_banner`) returns `status="uncertain"`, `uncertain=True`, `attempt_state=ATTEMPT_SUBMITTED_UNCONFIRMED`, `clicked_apply=True` — preserving duplicate protection.
- Updated `test_74` Scenario B to assert `status == "uncertain"`, `uncertain is True`, and `attempt_state == ATTEMPT_SUBMITTED_UNCONFIRMED`.

### 1.4 Block Reasons, Atomic Manual Retries, and Batch/Autopilot Protections
- `classify_job_block_status()` (`src/core/db/store.py`) returns truthful codes: `shutdown`, `busy_job` (only for active `leased` queue rows), `uncertain`, `already_applied`, `needs_user_answer` (pending vs dismissed), `retry_limit_reached`, `skipped`, and `blocked` fallback.
- `naukri_auto_apply_api()` (`src/api/main.py`) permits explicit Manual Single URL retry only for dismissed (`job_key not in load_pending_questions(uid)`), non-uncertain, `pre_submission` `needs_user_answer` records with `retry_count < 3`, backed by atomic `claim_specific_job()` and live Naukri `#already-applied` verification before clicking Apply.
- `filter_unapplied_jobs()` remains unchanged, preserving Batch Apply and 1-Hour Autopilot protections.
- Verified compatibility across existing Naukri workflows (Easy Apply, Path 2 questionnaire, Manual Apply, Batch Apply, Autopilot, Save & Re-Apply).

---

## 2. Verification & Integrity Checks

- `.\.venv\Scripts\python.exe -m compileall -q src tests`: **PASS**
- `git diff --check`: **PASS**
- Secret & Privacy Scan (changed files + completion/final review reports): **PASS** (0 matches)
- Full Verification Suite (`.\.venv\Scripts\python.exe tests/run_all_verifications.py` in isolated `JOB_HUNT_STORAGE_ROOT`): **PASS — 150 tests in 293.570s (`OVERALL: ALL TESTS PASSED`)**
- Private DB & Ledger Fingerprints:
  - `BEFORE_LOGICAL_DB_SHA256 = AFTER_LOGICAL_DB_SHA256 = 4d7551f09a9d6c488aa81d95eba0c628afe6418fc617a0d0fcc687787e43aaa1`
  - `BEFORE_LEDGER_SHA256 = AFTER_LEDGER_SHA256 = 0b19af07edbe97dc3d54057aaddd0480866d7de021a2f9c2dcf71b469558c6c3`
- Phase 2.4.5 and all ON HOLD features remain paused; no live applications, retries, historical reconciliations, or `Prod`/`main` merges performed.

**Final Decision:** **GO** — commit and push `feat/naukri-confirmation-and-retry` only.
