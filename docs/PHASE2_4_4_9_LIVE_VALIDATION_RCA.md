# Phase 2.4.4.9 Live Validation RCA (`251126034129` — Dec 9, 15:51:32–15:55:14 IST)

- **Branch / Commit**: `Prod` at `818b785dd3cbdea77b9b0c07274605b84177a843`
- **Target Job**: `251126034129` (`Dot Net Developer` — `MNC Group` / `Posted by Meera Hr Verticals`)
- **Mode**: Strictly Read-Only RCA (no Apply clicks, retries, DB/JSON edits, or code changes)
- **Private DB Integrity**: `BEFORE_SHA256 == AFTER_SHA256 == ef149ba74debd99a9cca66d655b94da7958d7392b7314f44811dc35f7b7f55da` (`applications=532`, `job_queue=3498`, `pending_questions=1`)

---

## 1. Execution Timeline (`orchestrator.log` & DB/JSON)

1. **Execution 1 (`15:51:32`–`15:51:41`, Manual Single URL Tester)**: Paused on `'Are you currently residing in Pune ? where in pune?'` (`naukri_missing_answers_20261209_155132.png`).
2. **Execution 2 (`15:52:41`–`15:52:54`, `Save & Re-Apply Now`)**: Answered Pune locality, then paused on Step 2 `'Any PF Deduction in your current organisation?'` (`naukri_missing_answers_20261209_155241.png`).
3. **Execution 3 (`15:53:55`–`15:54:14`, `Save & Re-Apply Now`)**:
   - Answered `'Any PF Deduction in your current organisation?'` -> `'No. My employer was a startup and did not offer PF.'` and clicked Save (`15:54:04`).
   - Naukri accepted the submission at `2026-12-09 15:54:07` (`statusValue: "Applied"`) and `15:54:08` (`statusValue: "Application Sent"`), confirmed via authenticated `applyapi/v3/history-description?jobId=251126034129` and live JD (`Applied`, no Apply button).
   - `_execute_path_2_questionnaire` detected drawer removal, invoked `_verify_submission_fallback` (evidenced by `naukri_path2_diag_20261209_155355_s2.png` showing `myapply/historypage` at `15:54:14`), failed to match, persisted `applications.status='uncertain'` (`attempt_state='submission_attempted'`), `job_queue.status='uncertain'`, `pending_questions.status='needs_review'`, and returned **HTTP 409** at `15:54:14.576`.
4. **Attempt 4 (`15:55:14.025`, `Save & Re-Apply Now`)**: Because the UI did not re-render `Needs Review`, the user clicked `Save & Re-Apply Now` again; `PendingQuestionsManager.resolve_and_reapply` blocked it in `8.75ms` with **HTTP 409**.

---

## 2. Confirmed Root Causes

### A. `_verify_submission_fallback` Missed Real Naukri History API & DOM (`src/automation/naukri_apply_engine.py:1130-1275`)
1. **Wrong API URL Filter (`line 1176`)**: `_on_response` filtered `if "myapply" in (resp.url or "").lower()`, whereas Naukri's real history XHR endpoints are:
   - `https://www.naukri.com/cloudgateway-apply/whtma-services/v0/applyapi/v5/history?pageSize=10&days=90&filterInfo=2&pageNumber=1`
   - `https://www.naukri.com/cloudgateway-apply/whtma-services/v0/applyapi/v3/history-description?jobId=251126034129&applyType=normal`
   Neither URL contains `"myapply"`, so `_on_response` never captured the JSON payload.
2. **Wrong JSON Payload Key (`line 1187`)**: `applyapi/v5/history` stores records under `"applyDetails"`, not `("jobs", "data", "applies", "jobList", "history")`, and puts the exact timestamp (`"2026-12-09 15:54:07"`) in `applyapi/v3/history-description` (`status[].dateTime` + `statusValue: "Applied"` / `"Application Sent"`).
3. **DOM Cards Lack `data-job-id` / `href` (`lines 1232-1252`)**: `myapply/historypage` left-pane cards render title/company/`Application sent today` without `251126034129` in `data-job-id`, `data-id`, or `<a href>` (`BODY_HAS_JID=False` in DOM).
4. **Agency / Recruiter vs. Display Company Mismatch**:
   - The JD header displays `"MNC Group"` with `"Posted by Meera Hr Verticals"` and URL slug `...-meera-hr-verticals-...-251126034129`.
   - `applyapi/v5/history` records `"company": "Meera Hr Verticals"`. Matching `target_comp` (`"mnc group"`) against `"meera hr verticals"` fails even when `jobId` and `jobTitle` match.
5. **Missing Fallback Decision & `NAUKRI-DIAG` Logs**: `_verify_submission_fallback` returns `reason` silently without logging why it rejected, and `_capture_path2_diagnostic` does not emit `[NAUKRI-DIAG]` summary logs on `drawer_removed_or_navigated`.

### B. UI Kept `Save & Re-Apply Now` After `needs_review` Transition (`src/api/templates/index.html`)
1. **Stale `renderedSignature` (`lines 3661-3664`)**:
   `const signature = JSON.stringify(questions.map(q => [q.job_id, q.question, q.choices || []]));` omits `q.status` and `q.proof_screenshot_url`. When `251126034129` transitioned from `pending_candidate_answer` to `needs_review`, `loadPendingQuestions()` saw the identical signature and `input[id^="answer-input-"]` still in the DOM, so it returned early without re-rendering!
2. **Missing Refresh on HTTP 409 (`lines 3799-3801`)**:
   `resolvePendingQuestion()` only calls `loadPendingQuestions()` / `loadAppliedJobsHistory()` / `loadCandidateProfile()` for `resolved_and_applied` and `already_applied`, NOT for `data.status === 'uncertain'` or `'busy_job'` (HTTP 409).

### C. Why `test_55`–`test_61` Missed These
- `test_55`/`test_56` mocked `myapply/historypage` with `"myapply"` in URL, `"jobs"` JSON key, `data-job-id` in DOM, and identical company strings (`"BP"`), not Naukri's `applyapi/v5/history` (`applyDetails`) + `v3/history-description` + recruiter-vs-display company (`"MNC Group"` vs `"Posted by Meera Hr Verticals"`).
- `test_57` called `loadPendingQuestions()` on a blank page rather than transitioning an already-rendered `pending_candidate_answer` card to `needs_review` via HTTP 409.

---

## 3. Consolidated Repair Plan (For Next Implementation Phase)

1. **`src/automation/naukri_apply_engine.py`**:
   - Capture `applyapi/v5/history` (`applyDetails`) and `applyapi/v3/history-description` JSON responses in `_verify_submission_fallback`, extracting `status[].dateTime` & `statusValue` bound to exact `jobId`.
   - Extract `posted_by` / recruiter company alias from the JD alongside `company` (`allowed_companies = {company, posted_by}` when both come from the same JD URL/page) while still requiring exact `jobId`, `title`, positive `Applied`/`Application Sent` status, and today's timestamp.
   - Log structured fallback decisions and `[NAUKRI-DIAG]` drawer/page diagnostics cleanly (redacted).
2. **`src/api/templates/index.html`**:
   - Include `q.status` and `q.proof_screenshot_url` in `loadPendingQuestions()` `signature`.
   - Trigger `loadPendingQuestions()`, `loadAppliedJobsHistory()`, and `loadCandidateProfile()` on HTTP 409 (`uncertain` / `busy_job`) in `resolvePendingQuestion()`.
3. **`tests/test_phase2_4_regressions.py`**:
   - Add real-browser regressions for `applyapi/v5/history` + `v3/history-description` interception, recruiter/display company alias (`MNC Group` / `Meera Hr Verticals`), and `pending_candidate_answer` -> HTTP 409 `needs_review` live UI re-render.
