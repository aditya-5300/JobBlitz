# Phase 2.4.4.12 Completion Report — Questionnaire Loading Reliability

- **Branch**: `feat/naukri-questionnaire-readiness` (from `Prod` `73fa0e8b9e6428e4b4f100f51566ab8aad53f2ec`)
- **RCA Evidence**: Persistent job `141226016227` (`orchestrator.log` `22:06:31–22:06:34 IST`) and `naukri_missing_answers_20261219_220622.png`
- **Verdict**: **GO** for independent review on `feat/naukri-questionnaire-readiness` (Unattended Live Automation remains **NO-GO**; no commits, pushes, or merges performed).

---

## 1. RCA Summary (`141226016227`)
- After clicking Apply on Persistent (`141226016227`), Naukri's Path 2 chatbot rendered two intro/profile-update bubbles (`"Hi Aditya! we request you to take a couple of minutes to update your profile."`, `"This helps us to recommend better jobs for you and an updated profile receives higher recruiter actions."`) followed by an active `• • • •` typing indicator above the `e.g: 1 year` text input.
- `_execute_path_2_questionnaire()` slept a fixed `1.5s` and immediately called `_get_current_question_text()`, capturing the second intro bubble instead of waiting for the typing animation to finish and the actual question to render.

---

## 2. Implemented Fixes (`src/automation/naukri_apply_engine.py`)
1. **Bounded Questionnaire Readiness (`_wait_for_questionnaire_step_ready`, lines 2173–2231)**:
   - Replaces reliance on the `1.5s` fixed sleep with a bounded `8.0s` (`0.15s` poll) readiness loop that re-resolves `_resolve_active_drawer(page)` fresh on every poll, respects `is_shutting_down()`, and detects drawer removal/context destruction.
   - Waits until `_has_visible_typing_indicator(scope)` is `False`, `_get_current_question_text(scope)` returns a non-empty genuine prompt, `_has_actionable_question_controls(scope)` is `True` (with `query_selector_all` fallback for lightweight mock scopes), and the prompt is stable across two consecutive polls.
   - On timeout (`timeout_typing`, `timeout_intro_only`, `timeout_no_controls`), captures `_capture_path2_diagnostic()` (`[NAUKRI-DIAG]` + private screenshot) and stops safely without guessing or submitting.
2. **Intro / Welcome Banner Filtering (`_is_non_question_intro_text`, `_is_typing_dots_text`, lines 2085–2120)**:
   - Skips typing-dot bubbles (`••••`) and non-question intro/profile-update banners while preserving genuine profile questions (including imperative prompts without `?` such as `"Update your current notice period"`).
   - Removes the `"Screening Question"` synthetic fallback in `_get_current_question_text()`, returning `""` when no actionable question is present.

---

## 3. Verification Evidence
- **Focused Regressions (`test_34`, `test_40`, `test_41`, `test_71`, `test_72`)**: `Ran 5 tests in 12.837s — OK` (isolated `JOB_HUNT_STORAGE_ROOT`), covering real-browser delayed questions with intro bubbles & typing dots (`test_71`), bounded timeout on typing-stuck/intro-only drawers + drawer replacement (`test_72`), and mock-scope Path 2 tests (`test_34`, `test_40`, `test_41`).
- **Full Suite (`tests/run_all_verifications.py`)**: `Ran 147 tests in 263.051s — OK`, `DOCUMENT_ENGINE_RESULT: pdf_compiled_playwright`, `OVERALL: ALL TESTS PASSED` (isolated `JOB_HUNT_STORAGE_ROOT`).
- **`compileall`, `git diff --check`, & Secret/Privacy Scan**: All exited `0` (`SECRET_SCAN_HITS=0`).
- **Private DB Read-Only Fingerprints (`D:\JobBlitz\private\jobblitz.sqlite3`)**:
  - **Before**: `5650e25209d79c4ae00516239b1d1bad7c59536d5a5e3107e1559bf97f6ce98b` (`pending_questions=1`)
  - **After**: `804bbd59c40fdeac955e38091f9f1a0bcb57d829838dd9a4a83f054e5387e640` (`pending_questions=0` due to user's own `DELETE /api/naukri/pending-questions/141226016227` from `127.0.0.1` at `22:13:55.869 IST`; `applications=533`, `job_queue=3499`, `cron_state=3`, `alembic_version=1` unchanged, zero test mutations).
