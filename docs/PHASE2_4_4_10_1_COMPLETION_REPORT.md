# Phase 2.4.4.10.1 Completion Report — Gate 2 Timestamp & Account Continuity Hardening

- **Branch**: `feat/naukri-api-confirmation-reliability` (from `af9a6af2445d9051deacd81ae1d8eb0b603ff2b5`)
- **Status**: **GO for Independent Review** (uncommitted working tree; no commits, pushes, merges, server startup, or live Apply clicks)

---

## 1. Reproduced Gate 2 Blockers (Before Fixes)

Adversarial probes on `af9a6af2445d9051deacd81ae1d8eb0b603ff2b5` reproduced all three unsafe confirmations:
- `pre_click_60s`: `ok=True reason=myapply_history_api` (due to `start_utc - timedelta(seconds=120)`).
- `near_future_2m`: `ok=True reason=myapply_history_api` (due to `now_utc + timedelta(minutes=5)`).
- `account_changed`: `ok=True reason=myapply_history_api` (due to `check_page_authenticated` checking only generic login/nav indicators without account continuity).

---

## 2. Implemented Fixes (`src/automation/naukri_apply_engine.py`)

1. **Action-Bound Strict Timestamp Window (`_verify_submission_fallback`)**:
   - Captures `job_info["submission_action_at"]` right before `apply_btn.click(force=True)` (Path 1) and right before `next_btn.click()` / `Enter` (Path 2).
   - Removed `-120s` / `+5m` slack; requires `has_time=True` (second-level `HH:MM:SS` precision converted from IST `UTC+05:30` to UTC) and enforces `action_sec <= ts_utc <= now_sec + 5s`, rejecting pre-action timestamps (`-60s`, `-1s`), near-future timestamps (`+2m`), and date-only strings while cleanly supporting IST midnight rollover (`test_66`).
2. **Hashed Authenticated Account Continuity (`_capture_authenticated_account_digest`, `_hash_account_id`, `_extract_account_id_from_payload`)**:
   - Captures SHA-256 digest of account-specific identifier (`profileId`/`resId`/`userId`/`username` from authenticated `naukri.com` state or `users/self/dashboard` JSON) before Apply and verifies continuity on JD and `myapply/historypage`.
   - Missing or changed account identity rejects with `missing_account_identity` or `account_identity_mismatch` (never logging raw account identifiers, credentials, or tokens).

---

## 3. Verification Evidence (`tests/test_phase2_4_regressions.py`)

- Added `test_66_phase244_10_1_gate2_blockers_and_ist_rollover` and updated `test_55`/`test_56`/`test_62`/`test_63`/`test_65` mocks to carry authenticated `profileId` state.
- **Focused `phase244_` Suite**: `Ran 47 tests in 138.645s — OK` (`test_66` verified rejection of `pre_click_60s`, `pre_action_1s`, `near_future_2m`, `date_only`, `account_changed`, `missing_acct`, and acceptance of `ist_rollover`).
- **Full Suite (`tests/run_all_verifications.py`)**: `Ran 141 tests in 214.781s — OK`, `DOCUMENT_ENGINE_RESULT: pdf_compiled_playwright`, `OVERALL: ALL TESTS PASSED`.
- **`compileall`, `git diff --check`, Secret/Privacy Scan**: All exited `0` (`SECRET_SCAN_HITS: []`).
- **Private DB Read-Only Fingerprint (`D:\JobBlitz\private\jobblitz.sqlite3`)**: `ef149ba74debd99a9cca66d655b94da7958d7392b7314f44811dc35f7b7f55da` (`applications=532`, `job_queue=3498`, `pending_questions=1`, unchanged).
