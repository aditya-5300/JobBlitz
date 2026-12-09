# BP Live Submission Diagnostic Report (`031226015081`, Dec 9 03:14:27–03:15:50 IST)

**Branch / Commit**: `Prod` (`6d76fafa20c3687df690f03f15323184ecb2ba67`)
**Target Job**: `031226015081` — `Software Engineer` @ `bp` (`Pune`, `2 - 5 years`)
**Investigation Mode**: Strictly read-only (no Apply clicks, no code changes, no DB edits, PII redacted).

---

## 1. Executive Summary

- **Real-World Naukri Outcome**: **CONFIRMED APPLIED** on Naukri (`09 Dec '26`).
  - `https://www.naukri.com/myapply/historypage` confirms `Software Engineer` @ `bp`, `Applied 09 Dec '26`, `Application Sent 09 Dec '26`, `Awaiting Recruiter Action`, with `031226015081` present in the history DOM/state (`bodyHas031226015081: true`).
  - The live JD (`https://www.naukri.com/job-listings-software-engineer-bp-pune-2-to-5-years-031226015081`) now displays `<div class="styles_jhc__apply-button-container__5Bqnb"><span class="styles_already-applied__4KDhw already-applied">Applied</span></div>`.
  - Error screenshot `naukri_apply_error_20261209_031515.png` captured the green Pro-upsell confirmation screen (`Applied to "Software Engineer"`).
- **Local JobBlitz Outcome**: Marked `uncertain` (`uncertain=True`) after Path 2 crashed with `ElementHandle.query_selector_all: Protocol error (DOM.describeNode): Cannot find context with specified id` at `03:15:27.233` (`attempt_state='submission_attempted'` in JSON, `'pre_submission'` in SQLite `extra_json`), leaving 1 `pending_questions` entry in Action Center and blocking a second Save & Re-Apply click at `03:15:49.885` with **HTTP 409**.

---

## 2. Confirmed Root Causes & Timeline

### Timeline (`Dec 9 03:14:27–03:15:50 IST`)
1. **Manual Apply (`03:14:27–03:14:35`)**:
   - `POST /api/naukri/auto-apply` extracted `bp`, clicked `Apply` (`03:14:32.085`), and entered Path 2 (`03:14:32.884`).
   - Step 1 prompt `'Are you currently living in or ready to relocate to Pune ?'` (`['Yes', 'No']`) did not match saved Q&A wording (`03:14:34.500`), so JobBlitz paused cleanly as `needs_user_answer`, captured `naukri_missing_answers_20261209_031427.png`, and saved `pending_questions` (`id=1`, `status='pending_candidate_answer'`).
2. **Save & Re-Apply (`03:15:15–03:15:28`)**:
   - `POST /api/naukri/resolve-question` saved `'Yes'` via `ProfileRepository.add_qa_answer` and launched `apply_to_job` (`source_workflow='resolve_question'`).
   - Step 1 (`03:15:22.845`) selected `'Yes'` and clicked `Save` (`submitted_in_drawer=True`), which **succeeded on Naukri** and replaced the JD + drawer with the green confirmation screen (`naukri_apply_error_20261209_031515.png`).
   - Step 2 (`03:15:27.230`) failed confirmation detection (`_check_easy_apply_success` returned `False`), called `_get_current_question_text(scope)` on the **destroyed `modal_container` `ElementHandle`** (swallowing the error and returning fallback `"Screening Question"`), and then crashed at `naukri_apply_engine.py:1164` (`await scope.query_selector_all(...)`) with `DOM.describeNode: Cannot find context with specified id`.
3. **Duplicate Retry Blocked (`03:15:49.839`)**:
   - A second `POST /api/naukri/resolve-question` was rejected with **HTTP 409** because `claim_specific_job` refused to claim an `uncertain` job.

### Specific Defects Found (with Severity)
1. **Stale `ElementHandle` (`modal_container`) across Path 2 steps — HIGH (`naukri_apply_engine.py:1092–1165`)**:
   - `modal_container` is queried **once before `for step in range(max_steps):`**. When `Save` submits and Naukri removes the drawer or navigates to the confirmation screen, `scope` points to a destroyed DOM node/context.
   - `_get_current_question_text(scope)` catches the `DOM.describeNode` exception and silently returns `"Screening Question"`, masking context loss until line 1164 (`scope.query_selector_all`) crashes.
2. **Green Pro-upsell confirmation screen missed by `_check_easy_apply_success` — HIGH (`naukri_apply_engine.py:917–995`)**:
   - As seen in `naukri_apply_error_20261209_031515.png`, Naukri renders `Applied to "Software Engineer"` inside the green Pro-upsell container (not matching `.apply-message`, `.success-message`, `.naukri-toast`, etc.), so `_check_easy_apply_success` returned `False` right after submission.
   - In addition, after `Save` is clicked in Path 2, if the drawer is gone (`not await drawer.is_visible()` / context destroyed) AND `submitted_in_drawer` is `True`, the engine has no target-bound confirmation fallback on the confirmation page or read-only `myapply/historypage` / JD `Applied` indicator (`031226015081`).
3. **Stale Action Center `pending_questions` & `attempt_state` inconsistency — MEDIUM (`pending_questions_manager.py:217–260`, `store.py`)**:
   - `pending_questions` row `id=1` remained `pending_candidate_answer` even after `031226015081` transitioned to `uncertain` (where `resolve_question` returns `409`), leaving an unresolvable entry in Action Center.
   - SQLite `applications.extra_json` recorded `attempt_state='pre_submission'` while `applied_jobs.json` recorded `attempt_state='submission_attempted'` because `resolve_and_reapply` completed the lease from the `apply_to_job` exception dict (`status='error'`, `clicked_apply=True` -> `uncertain`) differently from `execute_leased_apply_cycle`.
4. **Relocation wording mismatch — LOW (`ProfileRepository`)**:
   - `'Are you currently living in or ready to relocate to Pune ?'` did not match existing relocation Q&A rules until answered via Save & Re-Apply.

---

## 3. Why Existing 129 Tests Missed Context Destruction After Submission

- `test_52` and `test_54` keep the `.chatbot_Drawer` and page DOM alive when transitioning to `#doneBanner` (`style.display = 'block'` inside the same drawer), rather than removing `.chatbot_Drawer` from the DOM or navigating the page to a separate confirmation view after `Save`.
- No existing test asserts `pending_questions` cleanup or `attempt_state` alignment when `resolve_and_reapply` hits a post-click `uncertain` transition.

---

## 4. Consolidated Repair Plan (Next Phase)

1. **Re-acquire active drawer per step & handle post-submit drawer removal safely (`naukri_apply_engine.py`)**:
   - Re-query the active drawer at the start of each Path 2 iteration instead of holding a stale pre-loop `ElementHandle`.
   - When `submitted_in_drawer` is `True` and the drawer disappears or throws a `DOM.describeNode` / detached-context error, re-check `_check_easy_apply_success` (including the green Pro-upsell container verified from `naukri_apply_error_20261209_031515.png`) and, if still unconfirmed, perform a **target-bound read-only fallback** (re-visiting the target JD URL to verify `<span class="...already-applied...">Applied</span>` with canonical job ID `031226015081`, or checking `myapply/historypage` with exact job ID `031226015081` + date/title/company match — never relying on title/company alone).
   - Never treat `"Screening Question"` fallback on a destroyed `scope` as a real prompt.
2. **Route `resolve_and_reapply` through shared outcome/pending-question cleanup (`pending_questions_manager.py`)**:
   - Persist consistent `attempt_state='submission_attempted'` in both SQLite and JSON when `clicked_apply=True` exceptions occur.
   - Clean up or mark resolved `pending_questions` when a job is `applied`, `already_applied`, or `uncertain` (so Action Center does not retain unactionable `409` entries).
3. **Normalize relocation wording in `ProfileRepository`** (targeted relocation alias `'living in or ready to relocate to'` only; no Autonomous Screening Intelligence expansion).
4. **Add Real-Browser Regressions**:
   - Drawer removal / full-page navigation after `Save` click in Playwright (reproducing `DOM.describeNode` context loss).
   - Green Pro-upsell confirmation (`Applied to "<title>"`) and target-bound JD/history confirmation fallback vs. ambiguous title/company rejection.
   - `resolve_and_reapply` `pending_questions` cleanup and `attempt_state` SQLite/JSON parity.
