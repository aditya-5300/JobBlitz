# Phase 2.4.4 Independent Release Verification

- **Branch Reviewed:** `feat/quota-and-backlog-protection` (branched from `Prod` `9b7f88ea440efdd8939d43449d6045e662c95cc3`; `Prod` and `main` untouched)
- **Reference Docs:** `docs/POST_RELEASE_OPERATIONAL_DIAGNOSIS.md`, `docs/PHASE2_4_4_COMPLETION_REPORT.md`
- **Verdict:** **NO-GO** (3 confirmed blockers; do not commit or push until resolved)

---

## 1. Verification Command Results

| Check | Result |
| :--- | :--- |
| `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` | **Passed** (exit `0`) |
| `git diff --check` | **Passed** (exit `0`) |
| Secret Scan (`git diff 9b7f88e` + untracked files) | **`Secret hits: 0 []`** |
| `.\.venv\Scripts\python.exe tests/run_all_verifications.py` | **Ran 98 tests in 76.456s — OK (`OVERALL: ALL TESTS PASSED`)** |

---

## 2. Confirmed Blockers

### [BLOCKER-01] `save_cron_state()` Wipes Out `quota_state` on Scheduler History Updates
- **Files / Lines:** `src/core/db/store.py:1396-1424` (`save_cron_state`)
- **Evidence (Direct Behavioral Probe):**
  - `QUOTA_BEFORE_SAVE_CRON_STATE: True`
  - `QUOTA_AFTER_SAVE_CRON_STATE: False`
  - `save_cron_state()` preserves `"discovery_state"` from `rec.latest_summary_json` when `"latest_summary"` is updated (e.g. `HourlyApplyCron._save_history()`), **but overwrites `rec.latest_summary_json` without preserving `"quota_state"`**, silently clearing `quota_blocked=True` at the end of a cron cycle!

### [BLOCKER-02] `/api/naukri/quota/verify` Clears `quota_blocked` Solely on Absence of Warning on Profile Page
- **Files / Lines:**
  - `src/automation/naukri_apply_engine.py:527-547` (`verify_quota_available`)
  - `src/api/main.py:1423-1437` (`verify_naukri_quota_api`)
- **Evidence:**
  - `verify_quota_available()` navigates to `https_www_naukri_com_mnjuser_profile` (candidate profile page, not a Naukri job listing) and returns `available: True` whenever `_detect_daily_quota_limit(page)` finds no quota warning text.
  - Because Naukri's `"Your daily quota has been expired."` banner only appears on job listing / Apply flows, probing `/mnjuser/profile` clears `quota_blocked` solely on the absence of a warning without verifying actual job-application availability or explicit operator confirmation.

### [BLOCKER-03] `generate_historical_reconciliation_report()` Ignores Elapsed Age Since `created_at`
- **Files / Lines:** `src/core/db/store.py:1171-1183`
- **Evidence:**
  - `incorrectly_expired_30d` checks `float(base_age) <= 30.0` using the static `payload_json["age_days"]` captured at discovery time without adding `(now - created_at)` elapsed days, so stale `7d`-expired rows older than `30d` today would still be counted as currently recoverable within `30d`.

---

## 3. Verified Areas (Passed Inspection)

- **7d vs 30d Timeframe Isolation & Preference Broadening (`naukri_scraper.py`, `test_21`):** Confirmed `7d` runs retain `8d–30d` jobs as `queued` (`skip_cycle`) and defer preference mismatches (`deferred`) for automatic re-promotion.
- **Protected Single/Bulk Ledger Deletion (`store.py:delete_applications_guarded`, `main.py`, `test_22`):** Confirmed `confirmed_live`, `already_applied`, `uncertain`, and `active_lease` records are protected across SQLite and JSON mirrors.
- **Overlap Email Suppression & Dynamic Digest (`main.py`, `hourly_apply_cron.py`, `index.html`, `test_23`):** Confirmed `skipped_overlap` suppresses email dispatch and hardcoded `20d` / `Pune & Dubai GenAI` strings are removed.

---

## 4. Required Fixes Before Re-Review
1. Preserve `quota_state` alongside `discovery_state` in `save_cron_state()` (`src/core/db/store.py`), and add a behavioral regression verifying `quota_state` survives `save_cron_state()` and `save_discovery_state()`.
2. Require explicit operator confirmation + job-listing Apply-button/no-quota verification (never profile-page warning absence alone) in `verify_quota_available()` / `/api/naukri/quota/verify`.
3. Recalculate current estimated age (`base_age + elapsed_days`) in `generate_historical_reconciliation_report()` so only genuinely `<= 30d` expired rows are classified as currently recoverable.
