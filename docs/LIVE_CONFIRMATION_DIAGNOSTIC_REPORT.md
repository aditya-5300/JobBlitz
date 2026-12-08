# Live Confirmation Diagnostic Report — Senwell Solutions (`031225011725`, Dec 9 02:38:56–02:39:13 IST)

**Branch / Commit**: `Prod` (`b4c52a68bf90ed3f4a848673b14d69e7731ab033`)
**Target Job**: `031225011725` — `ASP.NET + Angular Developer | .NET Full Stack Developer` @ `Senwell Solutions` (`Pune`, `1 - 3 years`)
**Investigation Mode**: Strictly read-only (no code changes, no Apply clicks, no DB edits).

---

## 1. Executive Summary & Outcome Verification

- **Company Extraction Succeeded**: `_extract_jd_company_name` extracted `Senwell Solutions` without triggering `missing_company_metadata`; `apply_to_job` located and clicked `Apply` at `02:39:00.857`, then entered Path 2 (`02:39:01.681`).
- **Actual Submission Outcome**: **NOT SUBMITTED on Naukri**.
  - Read-only check of `https://www.naukri.com/myapply/historypage` confirmed `SENWELL_IN_HISTORY: False`.
  - Read-only check of the live JD confirmed `JD_ALREADY_APPLIED: not_applied` and `JD_APPLY_BTN: Apply`.
- **Local Durable Ledger State (`031225011725`)**:
  - **SQLite `applications` (`id=528`)**: `status='uncertain'`, `uncertain=1`, `dry_run=0`, `path='unknown'`, `company='Senwell Solutions'`, `proof_screenshot=None`, `error_message="Questionnaire stalled on repeated prompt 'Are you currently residing in Pune, Maharashtra or willing to relocate to Pune, Maharashtra?' without advancing."`.
  - **SQLite `job_queue` (`id=2527`)**: `status='uncertain'`, `attempts=1`, `lease_owner=None`, `last_error="Questionnaire stalled on repeated prompt ... without advancing."`.
  - **JSON `applied_jobs.json`**: `status='uncertain'`, `uncertain=True`, `path='path_2_in_app_questionnaire'`, `attempt_state='submission_attempted'`, `proof_screenshot=None`.
  - **SQLite `pending_questions`**: `0` rows (`ALL_PQ: []`).
  - **Diagnostic Capture**: No `naukri_*.png` screenshot or `[NAUKRI-DIAG]` DOM dump was captured during `02:38:56–02:39:13` because Path 2 returned early on stall (`lines 1135–1144`) without taking a diagnostic screenshot or reaching `_check_easy_apply_success`.

---

## 2. Root Cause 1 — Frontend `"Cannot set properties of null (setting 'innerText')"` (HIGH)

- **Exact JS Statements**: [index.html](file:///D:/JobBlitz/src/api/templates/index.html#L2502) and [index.html](file:///D:/JobBlitz/src/api/templates/index.html#L2530):
  ```js
  document.getElementById('autoapply-status-text').innerText = `Status: ${data.status}`;
  ```
- **Missing / Mismatched DOM ID**: `autoapply-status-text` does **not** exist anywhere in `src/api/templates/index.html`. The actual status element in the Manual Single URL Tester card is `id="apply-execution-status"` (`const statusText = document.getElementById('apply-execution-status')` at line 2475).
- **Impact**:
  - **Every** Manual Single URL Apply response (`busy_job`/`uncertain`/`already_applied` at line 2502, and normal responses at line 2530) throws `TypeError: Cannot set properties of null (setting 'innerText')`.
  - Execution jumps directly to `catch (err)` (line 2541), skipping `alert(data.message)` (line 2503), `autoapply-screenshot-container` proof rendering (lines 2532–2538, where `autoapply-screenshot-container` *does* exist at line 1099), `loadPendingQuestions()` (line 2539), and `loadAppliedJobsHistory(true)` (line 2540).
  - The `finally` block (lines 2544–2547) still resets `btn.disabled = false` and restores the button label.

---

## 3. Root Cause 2 — Path 2 Questionnaire Stall on Radio Selection / Save Advancement (HIGH)

- **Observed Log Evidence (`orchestrator.log`, `02:39:03–02:39:11`)**:
  - `02:39:03.245`: `Questionnaire Step 1 Prompt: 'Are you currently residing in Pune, Maharashtra or willing to relocate to Pune, Maharashtra?'`
  - `02:39:03.288`: `Available options: ['Yes', 'No'] -> Selected: 'Yes'`
  - `02:39:07.490`: `Questionnaire Step 2 Prompt: 'Are you currently residing in Pune, Maharashtra or willing to relocate to Pune, Maharashtra?'`
  - `02:39:07.528`: `Available options: ['Yes', 'No'] -> Selected: 'Yes'`
  - `02:39:11.739`: `Questionnaire stalled on unchanged prompt '...' (2 retries); aborting loop safely.`
- **Confirmed Code Defects (`naukri_apply_engine.py`)**:
  1. **No screenshot or scoped DOM dump on Path 2 stall** (`lines 1133–1144`): Path 2 returns `uncertain` with `proof_screenshot=None` and no `[NAUKRI-DIAG]` snapshot of the drawer's radio/Save controls.
  2. **`is_disabled()` ineffective on `div` Save controls** (`lines 1323–1343`): `save_selectors` includes `div.sendMsg` and `.sendMsgbtn_container`. Playwright's `cand_btn.is_disabled()` only evaluates native form disabled attributes and always returns `False` on `<div>` elements (even with `disabled` / `aria-disabled="true"` / `.disabled` classes), causing blind clicks (`submitted_in_drawer = True`) on non-interactive/disabled containers.
  3. **Container click vs. `<input type="radio">` selection** (`lines 1164–1270`): `chips` includes outer `.ssrc__radio-btn-container` before `label.ssrc__label` / `input[type='radio']`, and clicks without verifying whether the underlying radio input actually became `checked`.
- **Distinction (Confirmed vs. Hypothesis)**:
  - *Confirmed*: The prompt did not advance after two iterations (`02:39:03` -> `02:39:07` -> `02:39:11`), `submitted_in_drawer` was set to `True` (marking the job `uncertain`), and no screenshot/DOM artifact was saved.
  - *Hypothesis (unverified without live drawer DOM)*: Either clicking `.ssrc__radio-btn-container` did not check the underlying `<input type="radio">` (keeping Save disabled), or `save_selectors` clicked an outer/disabled `.sendMsgbtn_container` / `div.sendMsg` control.

---

## 4. Why Existing 125 Tests Missed These Issues & DB Discrepancy Note

- **Why 125 Tests Missed Them**:
  1. **Frontend JS**: `tests/` uses FastAPI `TestClient` against API endpoints only; no Playwright browser test loads `index.html` and executes `runAutoApply()` against mocked/real JSON responses.
  2. **Path 2 Drawer Radio/Save**: `test_phase2_4_regressions.py` mocks `_Page` / `_Scope` with simple Python objects where `click()` unconditionally increments `step_idx` and `is_disabled()` returns `False`, rather than testing real HTML `<div class="ssrc__radio-btn-container"><input type="radio"><label class="ssrc__label">` + `<div class="sendMsgbtn_container">` DOM behavior in Playwright.
- **DB Checkpoint / Pending-Question Discrepancy**:
  - During the Phase 2.4.4.7 release precondition check (`02:29:47`), `private/jobblitz.sqlite3` WAL-checkpointed and showed `pq: 1`. By `02:35:57` (server startup) and `02:38:56` (`GET /api/naukri/pending-questions` returning `0`), and in post-run read-only SQLite inspection (`ALL_PQ: []`), `pending_questions` had `0` rows.

---

## 5. Recommended Targeted Fixes & Regressions (Next Phase)

1. **Frontend (`src/api/templates/index.html`)**:
   - Remove/replace nonexistent `document.getElementById('autoapply-status-text')` references at lines 2502 and 2530 (status is already rendered to `apply-execution-status`), null-guard `autoapply-screenshot-container`, and ensure `loadPendingQuestions()` + `loadAppliedJobsHistory(true)` run even on `uncertain` / `busy_job` / `already_applied` responses.
2. **Path 2 Questionnaire (`src/automation/naukri_apply_engine.py`)**:
   - Prefer `input[type='radio']` / `label.ssrc__label` / `.ssrc__radio-btn-container input` and verify `is_checked()` (with `check(force=True)` / label click fallback) before clicking Save.
   - Check `aria-disabled="true"`, `.disabled` class, and `button:disabled` on `div.sendMsg` / `.sendMsgbtn_container` instead of relying solely on `is_disabled()`.
   - Capture a screenshot + sanitized `[NAUKRI-DIAG]` drawer DOM snippet on Path 2 stall (`lines 1133–1144` and `1361–1371`).
3. **Browser-Level Regressions**:
   - Add a Playwright-rendered `index.html` `runAutoApply()` test verifying `uncertain`, `applied` (with `proof_screenshot`), and `busy_job` render without console/JS errors and refresh history.
   - Add a Playwright-rendered HTML Path 2 drawer test with `<input type="radio">` + `<label>` + `<div class="sendMsgbtn_container">` verifying radio `checked` state, disabled-div detection, and diagnostic screenshot capture on stall.
