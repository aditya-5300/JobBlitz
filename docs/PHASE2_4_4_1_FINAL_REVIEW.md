# Phase 2.4.4.1 Independent Release Verification

- **Branch Reviewed:** `feat/quota-and-backlog-protection` (branched from `Prod` `9b7f88ea440efdd8939d43449d6045e662c95cc3`; `Prod` and `main` untouched)
- **Reference Docs:** `docs/PHASE2_4_4_FINAL_REVIEW.md`, `docs/PHASE2_4_4_1_COMPLETION_REPORT.md`
- **Verdict:** **NO-GO** (1 critical blocker in `/api/naukri/quota/verify` single-live verification path; do not commit or push until resolved)

---

## 1. Verification Command Results

| Check | Result |
| :--- | :--- |
| `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` | **Passed** (exit `0`) |
| `git diff --check` | **Passed** (exit `0`) |
| Secret Scan (`git diff 9b7f88e` + untracked files) | **`Secret hits: 0 []`** |
| Quota Persistence Probe (`save_cron_state` + `save_discovery_state`) | **`PROBE1_PERSIST: True`** (resolved) |
| `.\.venv\Scripts\python.exe tests/run_all_verifications.py` | **Ran 101 tests in 77.574s — OK (`OVERALL: ALL TESTS PASSED`)** |

---

## 2. Confirmed Blocker

### [BLOCKER-01] `/api/naukri/quota/verify` Supervised Single-Live Probe Bypasses URL Validation, Deduplication, Atomic Leases, Shutdown Guard, Stale-Block Check & Ledger Persistence
- **Files / Lines:**
  - `src/api/main.py:1431-1467` (`QuotaVerifyRequest`, `verify_naukri_quota_api`)
  - `src/automation/naukri_apply_engine.py:525-580` (`verify_quota_available`)
- **Evidence:**
  1. **No Naukri URL / Canonical ID Validation:** `verify_naukri_quota_api` and `verify_quota_available` accept any arbitrary `probe_url` without validating it is a Naukri job listing URL (`naukri.com/...`) with a canonical `job_id`.
  2. **No Deduplication, Atomic Lease, or Concurrency Protection:** `verify_quota_available` invokes `self.apply_to_job(job_url=probe_url, dry_run=False)` directly without `claim_specific_job` / `classify_job_block_status` / `run_with_lease_heartbeat` / `complete_job_lease`. Confirmed-live, `uncertain`, `already_applied`, and concurrently leased jobs are not blocked, and concurrent `/api/naukri/quota/verify` requests can trigger duplicate live submissions.
  3. **No Ledger Persistence:** A confirmed `applied` or `uncertain` outcome from `verify_quota_available` is not persisted to `applications` (`upsert_application`) or `job_queue` (`complete_job_lease`).
  4. **No Shutdown Guard or Stale-Probe `blocked_at` Guard:** `verify_naukri_quota_api` does not check `is_shutting_down()` and calls `clear_portal_quota_blocked(uid, "naukri", ...)` without verifying that `quota_state["blocked_at"]` has not advanced since the probe began.

---

## 3. Verified Areas (Passed Inspection)

- **Quota Persistence (`store.py:1396-1424`, `test_24`):** `PROBE1_PERSIST: True` confirmed `quota_state` and `discovery_state` survive `save_cron_state`, `save_discovery_state`, and concurrent writes.
- **Read-Only Quota Verification Guards (`test_25`):** Confirmed read-only profile/listing checks without `allow_single_live_probe=True` and `operator_authorized=True` retain `quota_blocked=True`.
- **Recovery Age & Revalidation (`store.py:1171-1255`, `test_26`):** Confirmed `current_est_age = base_age + elapsed_days`, conservative unknown-age handling, and preference/canonical/lease revalidation without mutating records.
- **Timeframe Isolation, Protected Deletion & Email Hygiene (`test_20`–`test_23`):** Verified passing.

---

## 4. Required Fix Before Re-Review
1. In `src/api/main.py` (`verify_naukri_quota_api`) and `src/automation/naukri_apply_engine.py` (`verify_quota_available`):
   - When `allow_single_live_probe=True`, require a valid Naukri job URL with extractable canonical `job_id`, check `is_shutting_down()`, record `probe_blocked_at = quota_state.get("blocked_at")`, acquire an atomic lease via `claim_specific_job(..., dry_run=False)` (returning `409` / `blocked` if `already_applied`, `uncertain`, or `busy_job` via `classify_job_block_status`), run inside `run_with_lease_heartbeat` + `register_active_worker()`, persist `applied` / `uncertain` / `failed` via `complete_job_lease` + `upsert_application` using `submission_state`, and only call `clear_portal_quota_blocked(..., expected_blocked_at=probe_blocked_at)` if `status == "applied"` (`not uncertain`) and `blocked_at` has not changed!
2. Add behavioral tests for arbitrary URL rejection, confirmed-live/uncertain/concurrent-lease rejection, ledger persistence, and stale-probe `blocked_at` protection.
