# Phase 2.4.4.6 Independent Final Review

**Branch**: `feat/manual-apply-safety` (base `Prod` `e8514430c58684167daa16001a23b8baaa062395`)
**Date**: 2026-12-09
**Verdict**: **GO**

## 1. Independent Audit & Hardening Applied During Review

During adversarial code review and isolated probing of `feat/manual-apply-safety`, the following edge cases were identified and hardened prior to sign-off:

1. **Blacklist & Location Metadata Bypass Prevention (`src/api/main.py`)**:
   - Fixed `ProfileRepository().load()` instantiation when resolving default `excluded_companies` for Manual Apply requests that omit `excluded_companies` (such as `index.html`).
   - Changed `job_entry["location"]` from `req.location` to `""` so missing JD location on the target page cannot be masked by the user's target location parameter.

2. **Identity-First Ordering & Missing Company Blacklist Guard (`src/automation/naukri_apply_engine.py`)**:
   - Moved target-bound title/company identity verification (`identity_mismatch`) ahead of `_assess_already_applied(page)` so a wrong-identity page showing an `Already Applied` badge cannot permanently exclude the requested job ID.
   - Added `missing_company_metadata` pre-submission rejection when `excluded_companies` is active and company metadata is absent from both `job_info` and the target JD DOM.
   - Updated `_locate_apply_button` to skip visible-but-disabled Apply buttons (`is_disabled()`).

## 2. Verification Matrix

- **Shared Leased Pipeline & Persistence**: Verified `POST /api/naukri/auto-apply` delegates to `execute_leased_apply_cycle(..., portal="naukri", source_workflow="direct_apply")` with atomic SQLite leases, quota pre-block & post-click quota block, `is_shutting_down()` (`503`), duplicate/uncertain `409` protection, `pending_questions`, `private_asset_url` proof URLs, `attempt_state`, and SQLite/JSON/queue parity.
- **Adversarial Probes (isolated `JOB_HUNT_STORAGE_ROOT`)**:
  - Concurrent active Autopilot lease blocks Manual Apply (`409`).
  - Hidden `Already Applied` indicator + disabled Apply button -> `not_applied`, `_locate_apply_button` returns `None`.
  - Missing company metadata with active blacklist -> `missing_company_metadata`, `clicked_apply=False`.
  - Wrong job identity with `Already Applied` badge -> `identity_mismatch`, `clicked_apply=False`.
  - Frontend/API compatibility: `GET /demo/ats` returns `200`; `/api/auto-apply/run` (Workday tester) and `/api/naukri/auto-apply` preserved.
- **Static & Hygiene Checks**:
  - `compileall -q config src tests alembic`: Exit `0`.
  - `git diff --check`: Exit `0`.
  - Secret/privacy scan across `git diff` and untracked docs: `0` matches.
- **Full Verification Suite (isolated `JOB_HUNT_STORAGE_ROOT`)**:
  - `.\.venv\Scripts\python.exe tests/run_all_verifications.py` -> **Ran 123 tests in 81.017s — OK (`OVERALL: ALL TESTS PASSED`)**.

## 3. Release Decision

**GO** — Approved to commit on `feat/manual-apply-safety` (`"Unify manual application safety and improve duplicate detection"`) and push `feat/manual-apply-safety` only (`Prod` and `main` unchanged).
