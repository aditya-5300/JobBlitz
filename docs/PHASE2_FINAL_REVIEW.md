# JobBlitz Phase 2 / 2.1 Final Independent Read-Only Review

**Branch:** `feat/phase2-sqlite-queue-and-recovery` (based on `Prod` `aff2205`)
**Date:** 2026-12-04
**Mode:** Read-only independent review (no implementation edits made)
**References:** `docs/PHASE2_CODE_REVIEW.md`, `docs/PHASE2_1_COMPLETION_REPORT.md`

---

## 1. Executive Summary & Verdict

All **69 offline tests** pass (`Ran 69 tests in 62.997s`), Alembic migrations (`0001_phase2_initial` → `0002_phase2_1_active_claim_uniqueness`) with partial unique index `uq_job_queue_active_user_job` work cleanly, and `P2-DEF-01` through `P2-DEF-04` are largely resolved across the primary and secondary scraper loops.

However, this final read-only audit identified **3 confirmed defects** (1 Critical/High, 2 Medium) and **4 potential risks / limitations** that should be addressed before merging `feat/phase2-sqlite-queue-and-recovery` into `Prod`:

- **GO / NO-GO Verdict:** **NO-GO (Conditional)** — Fix **F2-01** (`NameError` in `_execute_scrape_and_apply` cancellation handlers), **F2-02** (active lease renewal + actionable API/UI reconciliation for `uncertain` records), and **F2-03** (recording failed Live Mode attempts after prior dry-run success) before committing/merging.

---

## 2. Confirmed Defects

### F2-01 [HIGH] — `NameError` in `_execute_scrape_and_apply` `CancelledError` Handlers
- **Evidence:**
  - `src/api/main.py:713-736` (Indeed), `759-782` (Cutshort), `805-827` (Wellfound), `851-873` (Hirist): `except asyncio.CancelledError:` blocks inside `_execute_scrape_and_apply()` reference undefined local variables `uid`, `claim`, `worker_id`, `job_id`, `job`, `portal`, and `complete_job_lease` / `upsert_application`.
- **Reproduction (Isolated Offline Check):**
  - Mocked `IndeedJobScraper.run_autonomous_apply_cycle` to raise `asyncio.CancelledError()` and invoked `_execute_scrape_and_apply(1, 20, 'Pune', True, portals=['indeed'])`.
  - **Observed:** `REPRO_1_EXCEPTION: NameError name 'complete_job_lease' is not defined` (masking `CancelledError` with `NameError`).
- **Impact:** Cancelling a multi-portal Batch Apply run on Indeed, Cutshort, Wellfound, or Hirist raises `NameError` instead of cleanly propagating `CancelledError` (per-job lease cleanup is already handled inside `execute_leased_apply_cycle()`).
- **Recommended Fix:** Remove the misplaced `except asyncio.CancelledError:` blocks from `_execute_scrape_and_apply()` in `src/api/main.py` (letting `execute_leased_apply_cycle()` handle per-job lease `uncertain` marking and re-raising `CancelledError`).

### F2-02 [MEDIUM] — `renew_job_lease` Unused at Runtime & No User-Facing Reconciliation Endpoint/UI
- **Evidence:**
  - `Select-String` across `src/` for `renew_job_lease|reconcile_uncertain_job` returned **0 callers** outside `src/core/db/store.py` (tested only directly in `tests/test_phase2_1_regressions.py`).
  - `src/automation/apply_cycle_helper.py:118-127`: Acquires a static 300s lease with no background heartbeat calling `renew_job_lease()`.
  - `src/api/main.py`: Exposes no API endpoint (e.g. `POST /api/jobs/reconcile`) calling `reconcile_uncertain_job()`, and `src/api/templates/index.html` provides no UI action to reconcile `uncertain` records other than deleting them.
- **Impact:**
  1. Long-running external ATS / Workday flows exceeding 300s can expire mid-flight and be marked `uncertain` even while the worker is still healthy.
  2. Once a job is marked `uncertain` (after crash/cancellation), the user has no API/UI reconciliation action to mark it `applied` or `failed` so it can be closed or retried.
- **Recommended Fix:** Add a periodic lease-renewal heartbeat (e.g., every 60s via `renew_job_lease`) around `apply_fn` in `execute_leased_apply_cycle()`, and expose `POST /api/jobs/reconcile` (backed by `reconcile_uncertain_job`) with a dashboard action button.

### F2-03 [MEDIUM] — Failed Live Mode Attempt After Prior Dry-Run Success Is Not Recorded
- **Evidence:**
  - `src/core/db/store.py:224-228` (`upsert_application`):
    ```python
    elif rec.status in ("applied", "submitted") and rec.dry_run:
        if entry_dry or entry_status not in ("applied", "submitted", "uncertain"):
            return False
    ```
- **Reproduction (Isolated Offline Check):**
  - Inserted `dry_run=True, status="applied"` for `j_dry`, then called `upsert_application('u_rev', 'j_dry', {'job_id': 'j_dry', 'status': 'failed', 'dry_run': False, 'retry_count': 1})`.
  - **Observed:** `REPRO_2_FAILED_WRITE_ACCEPTED: False STATUS: applied DRY_RUN: True RETRY_COUNT: 0`.
- **Impact:** When a previously dry-run-verified job fails in Live Mode, `retry_count` is not incremented and `status` remains `"applied"` (`dry_run=True`), so it never hits the `retry_count >= 3` cap and does not appear in `/api/jobs/retry-failed`.
- **Recommended Fix:** Allow `dry_run=False` (`not entry_dry`) writes to update a prior `dry_run=True` record regardless of whether the live outcome is `"applied"`, `"submitted"`, `"uncertain"`, or `"failed"` (while still protecting confirmed live records from `"failed"` or `dry_run=True` overwrites). To preserve Phase 1 test expectations (`test_08` / `test_10` in `tests/test_phase1_hardening.py`), ensure Phase 1 tests or callers specify `dry_run=False` when testing live `"applied"` protection.

---

## 3. Potential / Hypothetical Risks & Limitations

1. **[MEDIUM] Direct-Apply Entry Points Use URL-Hash IDs & `/api/auto-apply/run` Lacks `dry_run`/`CancelledError` Parity (`src/api/main.py:611, 1543-1577`):**
   - `/api/naukri/auto-apply` uses `"direct_" + md5(job_url)[:12]` and `/api/auto-apply/run` uses `"auto_" + md5(url)[:12]`, which do not match scraped portal `job_id`s (`"150926505579"`, `"cs_..."`, `"ind_..."`, `"wf_..."`, `"hirist_..."`). Additionally, `/api/auto-apply/run` omits `dry_run=req.dry_run` in `claim_specific_job()` and lacks `except asyncio.CancelledError:`.
2. **[LOW] Cross-Portal Deduplication Limitation:**
   - Deduplication is enforced per `(user_id, job_id)` within SQLite `applications` and `job_queue` (`uq_job_queue_active_user_job`). There is **no** cross-portal canonical URL or `(company, title)` deduplication; the same job listed on both Naukri and Indeed has distinct `job_id`s and is treated as two separate jobs.
3. **[LOW] Remaining Unwrapped JSON Mirror Writes (`src/api/main.py:1134, 1189`, `pending_questions_manager.py:46, 72, 88`, `hourly_apply_cron.py:198`, `naukri_scraper.py:56`):**
   - SQLite is authoritative for all reads, and `mirror_ledger_entry_best_effort()` is wrapped in `try/except`, but the remaining `write_json_atomic` / `update_json_atomic` calls listed above are not wrapped as best-effort exports; in `_execute_retry_failed_jobs`, `_apply_retry_update` also still lacks the `dry_run` check in its JSON mutator.
4. **[LOW] Manual Cron Stop/Start Cooldown (`src/automation/hourly_apply_cron.py:173-189, 250-258`):**
   - Because `next_run` persists across `stop()`/`start()`, manually stopping and restarting Autopilot before `next_run` elapses will sleep until the old `next_run` rather than running immediately (desired on server restart recovery, potentially surprising on manual UI toggle).

---

## 4. Verification Summary (Items 1–9)

| Area | Status | Notes |
|---|---|---|
| 1–2. `P2-DEF-01`–`04` & Concurrent Claims | Partial | Batch Apply, Autopilot, Retry Failed, Save & Re-Apply Now, and all 5 portal scrapers use SQLite leases; `F2-01` (`CancelledError` `NameError` in `_execute_scrape_and_apply`) needs fix. |
| 3. Lease Renewal, Ownership & Cancellation | Partial | Ownership & expiry checks work in `store.py`, `CancelledError` works in `apply_cycle_helper.py`, but `renew_job_lease` has 0 runtime callers (`F2-02`). |
| 4. Uncertain Persistence & Reconciliation | Partial | `uncertain` persists across restarts and blocks auto-retry, but no API/UI reconciliation endpoint exists (`F2-02`). |
| 5. Dry-Run vs Live Separation | Partial | `dry_run=True` never blocks live runs or overwrites live `applied`, but failed live attempts on prior dry-run records are dropped (`F2-03`). |
| 6. Alembic, Backups, Uniqueness & SQLite Authority | Pass (with minor JSON note) | Authoritative Alembic `0001`→`0002`, `.bak.*` backups, `uq_job_queue_active_user_job`, rollback, and SQLite reads verified. |
| 7. Scheduler Recovery & Cooldown | Pass | `next_run`, `dry_run`, `is_running=False`, and single catch-up behavior verified. |
| 8. Browser Session Locking & Isolation | Pass | Per-file `RLock` + Windows retry + `threading.Semaphore(2)` + user isolation verified. |
| 9. Cross-Portal Deduplication | Verified Limitation | Deduplication is per `(user_id, job_id)` only; no cross-portal URL/title deduplication. |

---

## 5. Actual Validation Results

Executed read-only on `feat/phase2-sqlite-queue-and-recovery`:
- `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` → **Exit code 0**
- `.\.venv\Scripts\python.exe tests/run_all_verifications.py` → **`Ran 69 tests in 62.997s` — `OK` (`OVERALL: ALL TESTS PASSED`)**
- `git diff --check` → **Exit code 0**

`Prod`, `main`, real `private/` data, and credentials remain untouched.
