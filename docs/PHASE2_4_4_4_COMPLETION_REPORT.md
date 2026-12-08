# Phase 2.4.4.4 Completion Report — Targeted Naukri Live Submission Fixes

- **Branch:** `feat/naukri-live-submission-fixes` (branched from `Prod` `bef7139d2402df6944f7517a4d01adfed0d5e50d`)
- **Date:** `2026-12-08 22:30 +05:30`
- **Reference:** `docs/LIVE_APPLICATION_FAILURE_DIAGNOSIS.md`
- **Status / Recommendation:** **GO** (ready for independent review; no commits, pushes, or merges performed)

---

## 1. Summary of Targeted Fixes (Before / After)

1. **`retry_failed` Status Mapping & `job_info` Pass-Through (`src/api/main.py`):**
   - **Before:** Any `res_status` not in `["failed", "error"]` (including `"expired"` / `listing_expired`, `"skipped"`, `"needs_user_answer"`, or unconfirmed/unknown statuses) fell into `else: final_status = "applied"`, overwriting prior `failed` history (e.g., `271126501129`). `job_info` was also omitted from `apply_to_job(...)`.
   - **After:** Explicit status mapping handles `uncertain` / unconfirmed / shutdown-interrupted -> `"uncertain"`, `"expired"` / `listing_expired` -> `"expired"`, `"skipped"` -> `"skipped"`, `"needs_user_answer"` -> `"needs_user_answer"`, `already_applied` -> `"applied"` (`path="already_applied"` kept distinct), fresh `"applied"`/`"submitted"` requiring `ATTEMPT_CONFIRMED` in Live mode, and unknown statuses -> `"failed"`. `job_info=job`, `error_message`, and `attempt_state` are preserved.
2. **Shutdown Guards & Worker Tracking in `retry_failed` and `apply_to_job` (`src/api/main.py`, `src/automation/naukri_apply_engine.py`):**
   - **Before:** `_execute_retry_failed_jobs` lacked `is_shutting_down()` checks and active worker registration, starting new work (`121126033478`) after cron shutdown (`21:35:59.658`).
   - **After:** Registers/unregisters active worker, checks `is_shutting_down()` before claiming and before executing each job (requeueing pre-submission leases cleanly on shutdown without touching history), and checks `is_shutting_down()` in `apply_to_job` before browser launch, before Apply click, and before each Path 2 step while keeping post-click interruptions `uncertain`.
3. **Path 2 Text-Input Chatbot Detection (`src/automation/naukri_apply_engine.py`):**
   - **Before:** `_detect_in_app_questionnaire` omitted `input[type='text']`, `input[type='number']`, `input[class*='input']`, `.botMsg`, and `div[class*='botMsg']`, causing text-input chatbot drawers (e.g. `081226909714`) to time out as `uncertain`.
   - **After:** Added those selectors strictly scoped to the active chatbot drawer container (`container.query_selector(...)`), preventing false positives from page search/login inputs. Unknown answers continue to route to `needs_user_answer`.
4. **Path 2 Actionable Controls & Step Advancement Stop (`src/automation/naukri_apply_engine.py`):**
   - **Before:** `div:has-text('Save')` matched outer wrapper `div`s and clicked blindly for 15 iterations without checking disabled state or prompt advancement (`091126002306`, `031126028054`).
   - **After:** Removed broad `div:has-text('Save')`; checks visible, non-disabled actionable controls (`div.sendMsg`, `.sendMsgbtn_container button`, `button:has-text('Save')`, etc.), dispatches `input`/`change` events on text inputs, tracks `(last_prompt, unchanged_prompt_count)` to abort cleanly after 2 repeated prompts, and counts only completed steps.
5. **Naukri Pro-Upsell Confirmation Card Recognition (`src/automation/naukri_apply_engine.py`):**
   - **Before:** `_check_easy_apply_success` skipped containers with `len(txt) > 160` and matched trailing Pro-upsell copy against `target_title`, rejecting valid confirmations (`081226036237`).
   - **After:** Extracts the scoped confirmation heading line before promotional Pro-upsell markers while preserving `len <= 160` heading bounds, `negative_phrases` rejection, exact normalized `target_title`/`company` matching, and job-ID URL checks.
6. **Experience Field Resolution (`src/automation/naukri_scraper.py`):**
   - **Before:** `_is_job_relevant` checked `experience.total_years` or `personal.experience_years`, ignoring `personal.years_of_experience` (`2`) and treating `0` as falsy.
   - **After:** Resolves `total_years`, `personal.years_of_experience`, `personal.experience_years`, and `personal.total_experience` with explicit `is not None` handling (preserving `0`) in both discovery and pre-submission revalidation.
7. **Batch Apply `target_location` Isolation (`src/automation/naukri_scraper.py`):**
   - **Before:** `target_location="Pune"` in `run_autonomous_apply_cycle` was ignored during scraping and backlog revalidation, searching all 36 `preferences.target_locations` feeds.
   - **After:** Explicit `target_location` builds location-scoped feeds and filters candidates without deferring or expiring out-of-scope cities in `job_queue` (preserving them as `queued` for Autopilot).
8. **Misrouted External URL Rejection (`src/automation/naukri_apply_engine.py`):**
   - **Before:** Non-Naukri URLs (e.g., `https://jobs.blobstation.com/...`) launched the Naukri browser and failed looking for a Naukri Apply button (`id=231`).
   - **After:** Rejects non-HTTPS or non-`naukri.com`/`www.naukri.com` entry URLs before launching `BrowserFactory`, returning `path="external_unverified"`, `status="failed"`, `attempt_state="pre_submission"` for manual review.

---

## 2. Verification Results (Isolated Storage)

- `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic`: **Passed** (exit `0`).
- `git diff --check`: **Passed** (exit `0`).
- Secret scan on `git diff`: **Passed** (`SECRET_HITS: 0 []`).
- Focused regressions (`test_31`–`test_38` in `tests/test_phase2_4_regressions.py`): **Passed** (`Ran 8 tests in 1.247s — OK`).
- Full verification suite (`tests/run_all_verifications.py` with temp `JOB_HUNT_STORAGE_ROOT`): **Passed** (`Ran 113 tests in 94.024s — OK`, `OVERALL: ALL TESTS PASSED`).

---

## 3. Remaining Runtime Uncertainties & Deferred Scope

- **Runtime Uncertainties:** Live Naukri DOM class wrappers for the Pro-upsell confirmation card and chatbot drawer could vary across A/B experiments; if `.apply-message` or `.chatbot_Drawer` is replaced by an unrecognized container class, ambiguous outcomes conservatively remain `uncertain`.
- **Explicitly Deferred (Unchanged):** Discovery deduplication/cooldown optimization, historical ledger reconciliation, synthetic `u_probe`/`u_restart`/`u1` cleanup, Phase 2.4.5, and all ON HOLD secondary portals.
