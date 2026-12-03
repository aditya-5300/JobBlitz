# JobBlitz Phase 1 / 1.1 Final Read-Only Review

**Branch:** `feat/apply-engine-and-ledger-sync` (`Prod` and `main` preserved)
**Date:** 2026-12-04
**Mode:** Read-only final verification against `docs/PHASE1_CODE_REVIEW.md` and `docs/PHASE1_1_COMPLETION_REPORT.md`

---

## 1. Executive Summary & Verdict

Phase 1.1 successfully closed the core `DEF-01`–`DEF-04` items in the tested paths: all 6 API apply/retry/cron/resolve endpoints use `try_user_execution`, `safe_playwright_exec` waits for worker-thread completion on `CancelledError`, `_execute_retry_failed_jobs` preserves concurrent deletions, `_submit_and_verify` covers Lever and universal multistep flows with preexisting-text rejection, `ProfileRepository` uses `json_store`, and `chrome-error://` is classified as `network_error`. All **54 offline tests** pass.

However, cross-caller verification identified **3 remaining actionable findings** (1 High, 1 Medium, 1 Low):

- **GO / NO-GO Verdict:** **NO-GO (Conditional)** — Fix **DEF-F1** (`uncertain` propagation across Path 3 / multi-portal callers and secondary scrapers) and **DEF-F2** (`uvicorn --workers 2` detection) before committing `feat/apply-engine-and-ledger-sync`.

---

## 2. Actionable Findings (Verified Defects)

### DEF-F1 [HIGH] — `uncertain` Flag Dropped by Path 3, `MultiPortalApplyEngine`, and Secondary Scrapers
- **Evidence:**
  - `src/automation/naukri_apply_engine.py:755-805`: `_execute_path_3_external` calls `adaptive_engine.apply_adaptively(...)` (`fill_rep`) and copies `status` and `message`, but never propagates `fill_rep.get("uncertain")` into its returned `result` dict.
  - `src/automation/portal_apply_engine.py:192-217` (and the other `apply_adaptively` call sites in `portal_apply_engine.py`): `ats_res = await ats.apply_adaptively(...)` copies `status` and `message`, but drops `ats_res.get("uncertain")`.
  - `src/automation/cutshort_scraper.py`, `src/automation/indeed_scraper.py`, `src/automation/wellfound_scraper.py`, `src/automation/hirist_scraper.py`: none of these scrapers record `result.get("uncertain")` or skip `uncertain` entries during deduplication (only `naukri_scraper.py` checks `uncertain`).
- **Reproduction:** Trigger an ambiguous/unconfirmed live ATS submission through `NaukriAutoApplyEngine._execute_path_3_external` or `MultiPortalApplyEngine`. `AdaptiveExternalApplyEngine._submit_and_verify` returns `{"status": "failed", "uncertain": True}`, but the caller strips `"uncertain"`, writes a plain `"failed"` entry to `applied_jobs.json`, and allows automatic retry on the next cycle.
- **Impact:** Uncertain external submissions are retried automatically, risking duplicate applications.
- **Recommended Fix:** Propagate `"uncertain": True` when `fill_rep.get("uncertain")` / `ats_res.get("uncertain")` is truthy in `naukri_apply_engine.py` and `portal_apply_engine.py`, and persist/skip `uncertain` entries in all four secondary scrapers (`cutshort`, `indeed`, `wellfound`, `hirist`).

### DEF-F2 [MEDIUM] — `enforce_single_process()` Does Not Catch `uvicorn --workers 2`
- **Evidence:**
  - `src/core/locks.py:12-26`: `enforce_single_process()` only inspects `os.environ` (`WEB_CONCURRENCY`, `UVICORN_WORKERS`).
  - `uvicorn.supervisors.multiprocess.Multiprocess` (`__init__` / `run`) spawns worker subprocesses using `config.workers` directly without setting `WEB_CONCURRENCY` or `UVICORN_WORKERS` in `os.environ`.
- **Reproduction:** Start the server via `uvicorn src.api.main:app --workers 2`. Both worker processes start without triggering `enforce_single_process()`.
- **Impact:** Multi-worker startup is not actually blocked, allowing uncoordinated in-process locks across workers.
- **Recommended Fix:** Acquire a non-blocking OS process lockfile (e.g. `msvcrt.locking` / `fcntl.flock` on `STORAGE_ROOT / ".jobblitz.pid.lock"`) in `enforce_single_process()` at startup (and/or check `sys.argv` for `--workers > 1`), failing fast if another worker process already holds it.

### DEF-F3 [LOW] — `naukri_scraper.py` Exception Handler Overwrite & Silent `icacls` Failure
- **Evidence:**
  - `src/automation/naukri_scraper.py:455`: The `except Exception as e:` block uses `lambda cur: {**cur, job["job_id"]: err_entry}` instead of `_record_naukri`, allowing an exception to overwrite a concurrent `"applied"`/`"submitted"` entry.
  - `src/core/secrets.py:46-52`: `_restrict_key_permissions` runs `icacls` with `check=False` and swallows exceptions (`except Exception: pass`) without logging a warning if ACL restriction fails.
- **Recommended Fix:** Reuse `_record_naukri` in `naukri_scraper.py:455`, and log a security warning in `secrets.py` if `icacls` returns a non-zero exit code or raises.

---

## 3. Hypothetical Risks & Accepted Phase 2 Limitations

- **Accepted Phase 2 Limitations:** In-process `threading.Lock` (`src/core/locks.py`) does not coordinate across multiple worker processes; cron/queue crash recovery is deferred to Phase 2 SQLite (WAL) + SQLAlchemy + Alembic.
- **Hypothetical Risk (`naukri_apply_engine.py:62`):** `network_error_markers` includes `"502 bad gateway"` and `"503 service unavailable"` checked against the first 600 chars of `document.body.innerText`. An ordinary Naukri page is unlikely to contain those strings in the top 600 characters (navigation/header), though scoping error-page checks to `chrome-error://`, `document.title`, or short-body error pages further reduces any theoretical false positive.
- **Minor Non-Critical JSON Calls:** `src/integrations/gmail_client.py:134` (`meta_data` write) and `src/automation/browser_factory.py:90` (`has_saved_session` read) were outside the core ledger/profile scope.

---

## 4. Independent Validation Results

Executed read-only on `feat/apply-engine-and-ledger-sync`:
- `.\.venv\Scripts\python.exe -m compileall -q config src tests` → **Exit code 0**
- `.\.venv\Scripts\python.exe tests/run_all_verifications.py` → **`Ran 54 tests in 48.056s` — `OK` (`OVERALL: ALL TESTS PASSED`)**
- `git diff --check` → **Exit code 0**

No implementation files, `private/` data, credentials, `Prod`, or `main` were modified.
