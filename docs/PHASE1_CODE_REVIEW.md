# JobBlitz Phase 1 Independent Code Review

**Branch:** `feat/apply-engine-and-ledger-sync` (compared against `HEAD`, `Prod`/`main` preserved)
**Reviewer Mode:** Read-only audit of uncommitted Phase 1 changes against `docs/JOBBLITZ_TECHNICAL_AUDIT.md` and `docs/PHASE1_COMPLETION_REPORT.md`
**Date:** 2026-12-04

---

## 1. Executive Summary & Verdict

Phase 1 delivers strong foundational primitives (`src/core/secrets.py`, `src/core/locks.py`, `src/core/json_store.py`), resolves the `GET /api/settings/portals` `NameError` (`F-02`), adds Fernet encryption and API secret masking (`F-04`), introduces Naukri cookie/DOM session-health checks (`F-07`), and hardens Greenhouse/Ashby/SmartRecruiters submission checks (`F-05`). All **51 offline tests** pass.

However, independent inspection identified **4 verified defects** (1 High, 2 Medium, 1 Low) and **4 potential risks / test coverage gaps** that prevent an unconditional GO:

- **GO / NO-GO Recommendation:** **NO-GO (Conditional — fix 3 targeted defects before commit/merge)**
  1. Guard `POST /api/naukri/auto-apply` and `POST /api/auto-apply/run` with `try_user_execution` (`F-01`).
  2. Replace stale-snapshot `save_applied_ledger(ledger)` in `_execute_retry_failed_jobs` (and full-dict `{**current, **ledger}` merges in secondary scrapers) with per-entry `update_json_atomic` (`F-01`).
  3. Route `_execute_universal_multistep_flow` final submission through `_submit_and_verify` and tighten positive confirmation matching (`F-05`).

---

## 2. Verification Matrix (Requirements 1–8)

| Area | Status | Notes |
|---|---|---|
| **F-02** (`GET /api/settings/portals`) | **PASS** | `SSOManager` instantiated for all 6 portals (`src/api/main.py:353-358`); returns `200`. |
| **F-01** (Execution guards) | **PARTIAL** | Guards `scrape-and-apply`, `retry-failed`, `resolve-question`, `cron/run-now`, and `_cron_loop`, but **misses** `/api/naukri/auto-apply` and `/api/auto-apply/run`. |
| **F-01** (Atomic JSON RMW) | **PARTIAL** | `json_store` is solid, but `_execute_retry_failed_jobs` and multi-portal `save_ledger` merge stale cycle-start snapshots. |
| **F-04** (Secrets & masking) | **PASS (with Windows ACL risk)** | Fernet `enc:v1:`, idempotent migration, `••••••••` masking, explicit `""` clear, fail-closed on invalid key, no leaks in APIs/logs/frontend. |
| **F-05** (ATS confirmation) | **PARTIAL** | `_submit_and_verify` covers Greenhouse/Ashby/SmartRecruiters, but `_execute_universal_multistep_flow` bypasses it, and confirmation phrases/URL tokens are slightly permissive. |
| **F-07** (Naukri session health) | **PASS** | Distinguishes `session_missing`, `session_expired`, and `network_error`; aborts scraping/applying with actionable reconnect guidance. |
| **Compatibility & Isolation** | **PASS** | Existing routes, port `8001`, `CRON_DRY_RUN=True`, UI masked-value handling (`src/api/templates/index.html:2031-2255`), and user isolation remain intact. |
| **Regression Tests** | **PASS (with gaps)** | All 6 tests in `tests/test_phase1_hardening.py` pass, but miss the two unguarded endpoints, `_execute_universal_multistep_flow`, and portal-settings clear/preserve tests. |

---

## 3. Verified Defects

### DEF-01 [HIGH] — Unguarded Apply Endpoints Allow Concurrent Execution (`F-01`)
- **Evidence:**
  - `src/api/main.py:562-580`: `@app.post("/api/naukri/auto-apply")` (`naukri_auto_apply_api`) calls `safe_playwright_exec(_execute_naukri_apply, ...)` without `try_user_execution(user_id(), "apply_pipeline")`.
  - `src/api/main.py:1331-1339`: `@app.post("/api/auto-apply/run")` (`auto_apply_api`) calls `safe_playwright_exec(_execute_auto_apply, ...)` without `try_user_execution(user_id(), "apply_pipeline")`.
- **Reproduction:** Start a `scrape-and-apply` or `cron/run-now` cycle for user A, then invoke `POST /api/naukri/auto-apply` or `POST /api/auto-apply/run` for user A concurrently. Both execute simultaneously without `409 Conflict`.
- **Impact:** Overlapping Playwright browser sessions against the same Naukri profile and potential duplicate job submissions.
- **Recommended Fix:** Wrap both handlers in `with try_user_execution(user_id(), "apply_pipeline") as acquired:` returning `409 Conflict` when busy, matching `scrape_and_apply_api`.

### DEF-02 [MEDIUM] — Stale-Snapshot Ledger Overwrites in Retry & Secondary Scrapers (`F-01`)
- **Evidence:**
  - `src/api/main.py:854, 922-933, 945-954`: `_execute_retry_failed_jobs` loads `ledger = scraper.load_applied_ledger()` once at line 854, mutates `ledger[job_id]`, and calls `scraper.save_applied_ledger(ledger)` (`write_json_atomic`), overwriting the entire `applied_jobs.json`.
  - `src/automation/cutshort_scraper.py:61-65`, `src/automation/indeed_scraper.py:168-172`, `src/automation/wellfound_scraper.py:156-160`, `src/automation/hirist_scraper.py:211-216`: `save_ledger(self, ledger)` merges the caller's full cycle-start `ledger` dict via `{**current, **ledger}`.
- **Reproduction:** While `_execute_retry_failed_jobs` is retrying multiple failed jobs, delete another job via `DELETE /api/applied-jobs/{other_job_id}`. When the next retry finishes, `save_applied_ledger(ledger)` restores the deleted job.
- **Impact:** Lost deletions and resurrection of cleared ledger entries.
- **Recommended Fix:** Use `update_json_atomic(scraper.APPLIED_LEDGER_PATH, lambda cur: {**cur, job_id: updated_entry})` per job in `_execute_retry_failed_jobs` (matching `naukri_scraper.py:415`), and pass only delta entries to secondary scraper ledger updates.

### DEF-03 [MEDIUM] — `_execute_universal_multistep_flow` Bypasses Positive Confirmation & Broad Substring Checks in `_submit_and_verify` (`F-05`)
- **Evidence:**
  - `src/automation/ats_engine.py:242-254`: `_execute_universal_multistep_flow` checks only `form :invalid` and immediately returns `report["status"] = "applied"` on line 252 without calling `_submit_and_verify` or checking confirmation indicators.
  - `src/automation/ats_engine.py:666-677`: `_submit_and_verify` treats `"you have applied"` / `"application submitted"` anywhere in `document.body.innerText` or `"complete"` / `"success"` in `post_url` (when `post_url != pre_url`) as confirmed.
- **Reproduction:** Submit a custom/universal ATS form that silently fails server-side without `:invalid` HTML5 states (returns `"applied"`), or a Greenhouse/Ashby page whose job description text contains `"Once you have applied..."` or redirects to a generic `/jobs?status=complete` URL.
- **Impact:** False-positive `"applied"` status for unsubmitted applications.
- **Recommended Fix:** Route `_execute_universal_multistep_flow` final submission through `_submit_and_verify`, narrow `confirmation_phrases` to unambiguous post-submit confirmations, and verify the submit button/form is no longer present or a confirmation container is visible.

### DEF-04 [LOW] — Unprotected JSON Writes in `_ensure_ledger_file` and `ProfileRepository.save` (`F-01`)
- **Evidence:**
  - `src/automation/naukri_scraper.py:34-40`: `_ensure_ledger_file()` uses `with open(self.APPLIED_LEDGER_PATH, "w") as f: json.dump({}, f, indent=2)` instead of `write_json_atomic`.
  - `src/core/profile_repository.py:23-37`: `ProfileRepository.save()` uses `tempfile.mkstemp` + `os.replace` without `get_path_lock` or Windows `PermissionError` retry.
- **Impact:** Rare race on first-run initialization or concurrent profile saves on Windows.
- **Recommended Fix:** Use `write_json_atomic` in `_ensure_ledger_file` and `get_path_lock` + `write_json_atomic` in `ProfileRepository.save()`.

---

## 4. Potential Risks & Test Review

### Potential Risks
1. **[MEDIUM] Single-Process Lock Limitation (`src/core/locks.py:3-7`):** `threading.Lock` does not coordinate across multiple Uvicorn worker processes (`--workers > 1`). Documented accurately; must be replaced by DB leases in Phase 2.
2. **[MEDIUM] Windows `.secret.key` Permissions (`src/core/secrets.py:65-68`):** `os.chmod(key_path, 0o600)` is a no-op for NTFS ACLs on Windows. Deployments should set `JOBBLITZ_MASTER_KEY` via environment/secret manager or restrict directory ACLs.
3. **[LOW] Chrome Error Pages (`src/automation/naukri_apply_engine.py:36-59`):** If a browser lands on `chrome-error://` without raising, `check_page_authenticated` returns `healthy: True` (mitigated in practice because `page.goto` raises on navigation failures).

### Review of `tests/test_phase1_hardening.py`
The 6 tests provide meaningful verification of core behaviors, with the following gaps:
- `test_02`: Calls `_submit_and_verify` directly rather than `_apply_greenhouse_flow` / `_apply_ashby_flow` / `_apply_smartrecruiters_flow` / `_execute_universal_multistep_flow`, so it did not catch `DEF-03`.
- `test_03`: Verifies `409` on 4 endpoints using a pre-held lock, but omits `/api/naukri/auto-apply` and `/api/auto-apply/run` (`DEF-01`) and does not test two concurrent HTTP requests racing.
- `test_05`: Thoroughly tests `Settings` migration, masking, `"••••••••"` preservation, `""` clear, and bad `JOBBLITZ_MASTER_KEY`, but does not test `None`/omitted fields or corrupt `.secret.key` on disk, nor `POST /api/settings/portals` password preservation/clearing.

---

## 5. Independent Validation Results

Executed read-only on `feat/apply-engine-and-ledger-sync`:
- `.\.venv\Scripts\python.exe -m compileall -q config src tests` → **Exit code 0**
- `.\.venv\Scripts\python.exe tests/run_all_verifications.py` → **`Ran 51 tests in 37.526s` — `OK` (`OVERALL: ALL TESTS PASSED`)**
- `git diff --check` → **Exit code 0**

`Prod`, `main`, real `private/` data, and credentials remain untouched.
