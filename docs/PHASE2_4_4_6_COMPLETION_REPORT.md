# Phase 2.4.4.6 Completion Report — Manual Single URL Apply Safety & Scoped `already_applied` Detection

**Branch**: `feat/manual-apply-safety` (branched from `Prod` `e8514430c58684167daa16001a23b8baaa062395`)
**Date**: 2026-12-09
**Status**: **GO (for independent review)**

## 1. Summary of Changes

1. **Shared Leased Pipeline for Manual Single URL Apply (`src/api/main.py` — `naukri_auto_apply_api`)**:
   - Removed duplicated `_execute_naukri_apply` + manual lease completion logic.
   - Reused `_validate_naukri_probe_url` to reject non-Naukri or non-`/job-listings-*` URLs (`400 invalid_naukri_url`) before Playwright launch.
   - Added `is_shutting_down()` pre-check (`503 shutdown`).
   - Enforced persisted quota pre-block in Live mode (`load_portal_quota_state` -> `mark_portal_quota_notified` + `409 quota_blocked`) without launching a browser.
   - Enforced duplicate/uncertain/leased protection (`filter_unapplied_jobs` + `list_queue_items(statuses=("leased",))` + `classify_job_block_status` -> `409`) before Playwright launch.
   - Routed execution through `safe_playwright_exec` -> `execute_leased_apply_cycle(..., portal="naukri", source_workflow="direct_apply", record_fn=scraper._record_ledger_entry, delay_seconds=0.0)`, guaranteeing identical `applications`, `job_queue`, `applied_jobs.json`, `proof_screenshot`, `attempt_state`, `pending_questions`, quota-block, shutdown, and `uncertain` persistence as Batch Apply.
   - Preserved `private_asset_url` formatting on returned `proof_screenshot`.

2. **Target-Bound Identity, Eligibility & Scoped `already_applied` Detection (`src/automation/naukri_apply_engine.py`)**:
   - Added `_assess_already_applied` and `_evaluate_already_applied_dom`:
     - Scoped `already_applied` checks to JD header/apply controls, rejecting elements with text >80 chars or inside `.similar-jobs`, `.sim-jobs`, `.srp-jobtuple-wrapper`, `[class*="similar"]`, `[class*="recommend"]`, `[class*="sidebar"]`.
     - Updated `_locate_apply_button` to skip buttons containing `"already applied"` while remaining resilient when mock buttons omit `inner_text()`.
     - When an already-applied indicator is present alongside an active `Apply` button, classifies the state as `"ambiguous"` (`status="failed"`, `error_type="ambiguous_already_applied"`, `attempt_state=ATTEMPT_PRE_SUBMISSION`, `clicked_apply=False`) — neither submitting nor permanently excluding the job.
   - Enforced target-bound title/company identity checks (`identity_mismatch`, `ATTEMPT_PRE_SUBMISSION`, `clicked_apply=False`) when `job_info` supplies non-generic metadata.
   - Added scoped JD eligibility validation (`NaukriJobScraper._is_job_relevant` using scoped `.jhc__loc` / `.jhc__exp` and `ProfileRepository.load()`) before clicking Apply (`ineligible_jd`).
   - Preserved `[NAUKRI-DIAG]` capture and privacy safeguards; no confirmation selectors were guessed.

3. **Isolated Regressions (`tests/test_phase2_4_regressions.py`)**:
   - Added `test_44_phase244_6_manual_apply_quota_preblock_and_postclick_quota_block`
   - Added `test_45_phase244_6_manual_apply_durable_persistence_and_pending_questions`
   - Added `test_46_phase244_6_manual_apply_uncertain_protection_and_shutdown`
   - Added `test_47_phase244_6_manual_apply_url_and_identity_validation`
   - Added `test_48_phase244_6_already_applied_scoped_vs_sidebar_and_ambiguous`

## 2. Verification Evidence

- **`compileall`**: `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` -> Exit 0.
- **`git diff --check`**: Exit 0 (clean whitespace/EOL).
- **Secret/Privacy Scan**: `git diff` scanned for API keys, private keys, passwords, and personal email patterns -> 0 matches.
- **Full Verification Suite (isolated `JOB_HUNT_STORAGE_ROOT=%TEMP%\jb_p2446_full2`)**:
  - Command: `.\.venv\Scripts\python.exe tests/run_all_verifications.py`
  - Result: **123 tests ran in 80.561s — OK (`OVERALL: ALL TESTS PASSED`)**.

## 3. Release Readiness

- **Recommendation**: **GO** for independent review on `feat/manual-apply-safety`.
- No server was started, no real applications were submitted, and no private data or `Prod`/`main` branches were modified.
