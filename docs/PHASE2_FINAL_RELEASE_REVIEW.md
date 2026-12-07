# JobBlitz Phase 2 Final Release Review

**Branch:** `feat/phase2-sqlite-queue-and-recovery` (based on `Prod` `aff2205`)
**Date:** 2026-12-07
**Mode:** Read-only release review (no implementation edits made)
**References:** `docs/PHASE2_2_COMPLETION_REPORT.md`, `docs/PHASE2_FINAL_REVIEW.md`, `docs/PHASE2_1_COMPLETION_REPORT.md`, `docs/PHASE2_CODE_REVIEW.md`

---

## 1. Executive Summary & Verdict

All **74 offline verification tests** pass (`Ran 74 tests in 57.151s`), `compileall` and `git diff --check` exit cleanly, `classifyLedgerJob` and `updateLiveAppliedTodayCounter` accurately isolate confirmed live applications, `strict_post_submit_verify` is wired across Workday and all secondary portals, `POST /api/jobs/reconcile` enforces user isolation, and SQLite/Action Center auto-cleanup is working.

However, this read-only release review identified **3 actionable findings** (2 Medium, 1 Low) that should be resolved before merging into `Prod`:

- **GO / NO-GO Verdict:** **NO-GO (Conditional)** — Resolve **REL-01** (`_execute_retry_failed_jobs` lease heartbeat) and **REL-02** (secondary scraper `_make_job_id` vs `canonicalize_job_id` parity), plus **REL-03** (`reconcile_uncertain_job` uncertain-state guard), before committing/merging to `Prod`.

---

## 2. Actionable Findings

### REL-01 [MEDIUM] — `_execute_retry_failed_jobs` Missing `run_with_lease_heartbeat`
- **Evidence:**
  - `src/api/main.py:929-1122` (`_execute_retry_failed_jobs`): Acquires a static 300s lease via `claim_specific_job()` and calls `await engine.apply_to_job(...)` directly without `run_with_lease_heartbeat()`.
  - By contrast, `execute_leased_apply_cycle()`, `PendingQuestionsManager.resolve_and_reapply()`, `/api/naukri/auto-apply`, and `/api/auto-apply/run` all use `run_with_lease_heartbeat()`.
- **Impact:** A long-running (>300s) Retry Failed application on an external ATS can lose its lease mid-flight without heartbeat renewal or `LeaseLostError` cancellation.
- **Recommended Fix:** Wrap `engine.apply_to_job(...)` inside `_execute_retry_failed_jobs()` with `run_with_lease_heartbeat()`, catching `LeaseLostError` to mark the record `uncertain`.

### REL-02 [MEDIUM] — Secondary Scrapers (`_make_job_id`) Diverge from `canonicalize_job_id()`
- **Evidence:**
  - `src/automation/indeed_scraper.py:33-35`, `cutshort_scraper.py:30-32`, `wellfound_scraper.py:32-34`, `hirist_scraper.py:41-43`: Compute `md5(f"{title}_{company}_{url}")[:12]` instead of calling `canonicalize_job_id(url=url, portal=...)` (`src/core/job_identity.py:42-72`).
- **Reproduction (Isolated Offline Check):**
  - `indeed_scraper._make_job_id('AI Eng', 'Co', 'https://in.indeed.com/viewjob?jk=abc123')` → `ind_34fbd1785597` vs `canonicalize_job_id('https://in.indeed.com/viewjob?jk=abc123', 'indeed')` → `ind_abc123`.
  - `cutshort_scraper._make_job_id('AI Eng', 'Co', 'https://cutshort.io/job/123')` → `cs_6ee0702a023a` vs `canonicalize_job_id('https://cutshort.io/job/123', 'cutshort')` → `cs_fd7c1a248aba`.
- **Impact:** Submitting an Indeed/Cutshort/Wellfound/Hirist URL via `/api/auto-apply/run` produces a different `job_id` than the corresponding portal scraper, bypassing single-portal deduplication between direct apply and scraper cycles (Naukri numeric IDs match across both).
- **Recommended Fix:** Update `_make_job_id()` in all four secondary scrapers to delegate to `canonicalize_job_id(url=url, portal=...)` (with alias migration for historical `ind_`/`cs_`/`wf_`/`hirist_` MD5 keys).

### REL-03 [LOW] — `reconcile_uncertain_job` Accepts Non-Uncertain Records
- **Evidence:** `src/core/db/store.py:702-735`: `reconcile_uncertain_job()` does not check `if not (rec.uncertain or rec.status == "uncertain"): return False` before transitioning `status` to `"applied"` or `"failed"`.
- **Impact:** Calling `POST /api/jobs/reconcile` on a plain `"failed"` record could mark it `"applied"` without it ever having been `"uncertain"`.
- **Recommended Fix:** Guard `reconcile_uncertain_job()` to require `rec.uncertain or rec.status == "uncertain"`.

---

## 3. Release Checklist Verification (Items 1–7)

| Item | Status | Notes |
|---|---|---|
| 1. Live Applied, Daily Stats & Filters | **Pass** | `classifyLedgerJob` and `updateLiveAppliedTodayCounter` in `src/api/templates/index.html:2932-2960` count only confirmed live `applied`/`submitted` records (`!isUncertain`, `!dry_run`, excluding `processing`/`failed`/`skipped`/`pending`/unknown). |
| 2. Strict Submission Verification | **Pass** | `strict_post_submit_verify` in `src/automation/ats_engine.py:18-173` is wired into Workday (`naukri_apply_engine.py:829-842`) and Indeed/Cutshort/Wellfound/Hirist (`portal_apply_engine.py`). |
| 3. Lease Heartbeat Across All Workflows | **Partial (`REL-01`)** | Covered in Batch Apply, Autopilot, direct apply (`/api/naukri/auto-apply`, `/api/auto-apply/run`), and Save & Re-Apply Now; missing in `_execute_retry_failed_jobs`. |
| 4. Reconciliation Auth & Isolation | **Pass (with `REL-03`)** | `POST /api/jobs/reconcile` enforces auth (401) and user isolation (404 for other users); UI requires `confirm(...)`. |
| 5. Canonical Job IDs & Alias Migration | **Partial (`REL-02`)** | Naukri canonical IDs and `direct_`/`auto_` alias migration work; secondary scrapers still use `md5(title_company_url)`. |
| 6. Dry-Run→Live, SQLite Authority & Sync | **Pass** | `F2-03` resolved, `pending_questions.json` synced strictly from SQLite, Action Center auto-cleans on confirmed live writes, and UI polls/refreshes automatically. |
| 7. Concurrent Batch/Autopilot & Recovery | **Pass** | Independent concurrent execution, Alembic `0001`→`0002`, scheduler cooldown, and Phase 1/2 protections pass. |

---

## 4. Actual Validation Results

Executed read-only on `feat/phase2-sqlite-queue-and-recovery`:
- `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` → **Exit code 0**
- `.\.venv\Scripts\python.exe tests/run_all_verifications.py` → **`Ran 74 tests in 57.151s` — `OK` (`OVERALL: ALL TESTS PASSED`)**
- `git diff --check` → **Exit code 0**

`Prod`, `main`, real `private/` data, and credentials remain untouched.
