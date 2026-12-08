# Phase 2.4.4 Completion Report — Quota Protection, Backlog Retention & Digest Hygiene

- **Branch:** `feat/quota-and-backlog-protection` (branched from `Prod` `9b7f88ea440efdd8939d43449d6045e662c95cc3`)
- **Reference:** `docs/POST_RELEASE_OPERATIONAL_DIAGNOSIS.md`
- **Verdict:** **GO** — Ready for independent review (uncommitted)

---

## 1. Root Causes & Fixes Implemented

### 1.1 Persistent Account-Level Naukri Daily-Quota Protection
- **Root Cause:** Naukri displayed `"Your daily quota has been expired."` after Apply clicks, causing repeated `uncertain` attempts across Batch Apply and Autopilot Cycle #41 without pausing live submissions.
- **Fix:**
  - `src/core/db/store.py`: Added `load_portal_quota_state()`, `set_portal_quota_blocked()`, `mark_portal_quota_notified()`, and `clear_portal_quota_blocked()` persisted in `CronStateRecord.latest_summary_json["quota_state"]` and surfaced in `get_queue_summary()`.
  - `src/automation/naukri_apply_engine.py`: Added `_detect_daily_quota_limit()` (pre-click and post-click) returning `status="quota_blocked"`, `attempt_state="pre_submission"` on explicit quota rejection, and `verify_quota_available()` requiring live verification before resuming (no midnight assumption).
  - `src/automation/apply_cycle_helper.py`, `src/automation/naukri_scraper.py`, `src/automation/pending_questions_manager.py`, `src/api/main.py`: Enforced shared stop across Batch Apply, Autopilot, Retry Failed, and Save & Re-Apply; preserved queued jobs, retry counts, and prior history; added `POST /api/naukri/quota/verify`.

### 1.2 Workflow Timeframe Isolation vs Permanent Backlog Expiry
- **Root Cause:** Running Batch Apply with `max_age_days=7` invoked `expire_stale_queued_jobs(uid, max_age_days=7)` and `_revalidate_candidate`, permanently expiring `336` valid `7d`–`21d` queued jobs.
- **Fix (`src/automation/naukri_scraper.py`):**
  - Permanent expiry (`expire_stale_queued_jobs` and `_revalidate_candidate`) now enforces `retention_days = max(30, max_age_days)`.
  - Jobs within `max_age_days < est_age <= retention_days` are skipped for the shorter cycle only (`skip_cycle`) without mutating `job_queue.status` to `expired`, remaining immediately eligible for `30d` workflows.
  - Temporary preference mismatches (keywords, location, experience) are marked `deferred` without retry burn so `requeue_deferred_jobs` reconsiders them automatically when preferences broaden.

### 1.3 Read-Only Recovery Report & Protected Ledger Deletion
- **Read-Only Recovery Report (`src/core/db/store.py:generate_historical_reconciliation_report`):**
  - Reconciles `incorrectly_expired_within_30d_count`, `uncertain_total_queue_count`, `uncertain_quota_banner_count`, `uncertain_other_count`, `shutdown_failed_count`, `verified_overwritten_dry_run_count`, `potential_untracked_overwrites_count`, and `recovery_candidates` without mutating any records.
- **Deletion Protection (`src/core/db/store.py:delete_applications_guarded`, `src/api/main.py`, `src/api/templates/index.html`):**
  - Protects `confirmed_live`, `already_applied`, `uncertain`, and `active_lease` records from single/bulk SQLite and JSON ledger deletion; returns `409` on single delete or `protected_count` / `protected` breakdown on bulk delete.

### 1.4 Overlap Email Suppression & Dynamic Digest / UI Labels
- **Fix (`src/api/main.py:1412`, `src/automation/hourly_apply_cron.py`, `src/api/templates/index.html:2852`):**
  - Suppressed `_send_email_report` on `status == "skipped_overlap"`.
  - Digest now distinguishes `Completed`, `Empty`, `Quota-Blocked`, `Failed`, and `Interrupted`, and uses actual `mode_label`, `max_age_days`, `target_location`, `roles`, and `Applied / Uncertain / Failed` counters.
  - Removed hardcoded `20d`, `Pune & Dubai GenAI Targets`, and `(&le; 20d)` cycle progress text.

---

## 2. Verification Results

| Check | Result |
| :--- | :--- |
| `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` | **Passed** (exit `0`) |
| `git diff --check` | **Passed** (exit `0`) |
| Secret Scan (`git diff 9b7f88e` + untracked files) | **`Secret hits: 0 []`** |
| Focused Regressions (`unittest tests.test_phase2_4_regressions -v`) | **Ran 23 tests (`test_01`–`test_23`) — OK** |
| Full Verification Suite (`tests/run_all_verifications.py`) | **Ran 98 tests in 76.456s — OK (`OVERALL: ALL TESTS PASSED`)** |

---

## 3. Recommended Recovery Plan (Read-Only Until Approved)
1. Requeue only the `336` `job_queue` rows identified by `incorrectly_expired_within_30d_count` (`age_days <= 30` and `> 7d limit` in `last_error`) back to `queued` once approved.
2. Review the `uncertain` rows (distinguishing `uncertain_quota_banner_count` from `uncertain_other_count`) via `/api/jobs/reconcile` using captured diagnostic screenshots before any retry.
3. Keep `quota_blocked` active until `POST /api/naukri/quota/verify` confirms Naukri's daily quota has reset.

**Verdict:** **GO** — Ready for independent review before commit/merge.
