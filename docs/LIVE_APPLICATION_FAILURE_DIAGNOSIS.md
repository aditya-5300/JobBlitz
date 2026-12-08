# Live Application Failure Diagnosis (Dec 8, 2026)

- **Branch / Commit:** `Prod` @ `bef7139d2402df6944f7517a4d01adfed0d5e50d`
- **Diagnosis Window:** `2026-12-08 21:24–21:36 IST` (`15:54–16:06 UTC`)
- **Mode:** Read-only forensic diagnosis (no code modified, no database records altered or deleted)
- **Primary Evidence Sources:**
  - `private/users/a795c25856b182adda16a575722b6f51/logs/orchestrator.log` (`1,460` lines in `21:20–21:39 IST`)
  - `private/jobblitz.sqlite3.bak.20261208_215711` (post-incident SQLite backup) & `private/jobblitz.sqlite3.bak.20261207_060443` (pre-incident baseline)
  - `private/users/a795c25856b182adda16a575722b6f51/data/candidate_profile.json`
  - Diagnostic screenshots in `private/users/a795c25856b182adda16a575722b6f51/logs/screenshots/`

---

## Executive Summary & Actual Counters

During the `21:24–21:36 IST` Live window (`dry_run=False`), **16 real-user (`a795c25856b182adda16a575722b6f51`) application records** were created or updated, with **0 confirmed Live successes** recorded accurately:

| Outcome Bucket | Count | Record IDs (`applications`) | Confirmed Root Cause |
|---|---:|---|---|
| Unconfirmed Apply clicks (`status='uncertain'`) | 11 | `515, 516, 518, 519, 520, 521, 522, 523, 524, 525, 526` | Text-input chatbot drawer missed by Path 2 detector + new Pro-upsell confirmation banner rejected by `_check_easy_apply_success` |
| Unconfirmed Path 2 questionnaire (`status='uncertain'`) | 1 | `517` (`091126002306`) | `div:has-text('Save')` selector + missing step-advancement check caused 15x Bengaluru relocation loop |
| Interrupted mid-flight (`status='uncertain'`, `path='error'`) | 1 | `46` (`031126028054`) | Stuck in 14x Ahmedabad relocation loop until browser closed on shutdown (`21:35:48.477`); safely preserved as `uncertain` |
| Missing Apply button (`status='failed'`, `retry_count=1`) | 1 | `231` (`3200170576761904989`) | External non-Naukri URL (`jobs.blobstation.com`) routed to `NaukriAutoApplyEngine` |
| Browser/session error on shutdown (`status='failed'`, `path='auth_required'`) | 1 | `126` (`121126033478`) | `_execute_retry_failed_jobs` lacks `is_shutting_down()` check; started job `246ms` after cron shutdown (`21:35:59.658`) |
| `listing_expired` recorded as `status='applied'` | 1 | `91` (`271126501129`) | `_execute_retry_failed_jobs` forces any status outside `["failed", "error"]` (including `"expired"`) to `"applied"` |

**Real-User Ledger Totals (`private/jobblitz.sqlite3.bak.20261208_215711`, `a795c25856b182adda16a575722b6f51` = `524` rows):**
- `applied` (`dry_run=0, uncertain=0`): **181** *(includes 1 false Live success: `id=91` / `271126501129` `listing_expired`, and `51` `already_applied`)*
- `applied` (`dry_run=1, uncertain=0`): **106**
- `failed` (`dry_run=0, uncertain=0`): **110**; (`dry_run=0, uncertain=1`): **2**; (`dry_run=1, uncertain=0`): **46**
- `uncertain` (`dry_run=0, uncertain=1`): **34**; (`dry_run=1, uncertain=1`): **37**
- `needs_user_answer` (`dry_run=1`): **1**; `skipped` (`dry_run=1`): **7**

---

## 1. Path 2 Repeated Bengaluru / Ahmedabad Relocation Questions

### Confirmed Defects
1. **Over-broad `div:has-text('Save')` selector prevents drawer submission (`src/automation/naukri_apply_engine.py:938-945`):**
   - `_execute_path_2_questionnaire` queries:
     `div.sendMsg, .sendMsgbtn_container, div:has-text('Save'), button:has-text('Save'), ...`
   - Playwright's `query_selector()` returns the **first matching element in DOM order**. `div:has-text('Save')` matches an outer ancestor `div` inside `scope` whose subtree contains the `Save` button, rather than the actual `<button>` or `.sendMsg` control. Clicking that wrapper `div` does not trigger submission.
2. **Unconditional `submitted_in_drawer = True` and no step-advancement detection (`src/automation/naukri_apply_engine.py:818-951`):**
   - The loop sleeps `1.5s` and re-reads `_get_current_question_text(scope)` without verifying whether the prompt changed, whether a new bot message appeared, or whether the `Save` button was enabled.
   - `submitted_in_drawer = True` is set unconditionally on every iteration (`lines 944, 948`), so when Step 1 fails to advance, the engine answers the exact same question 15 times (`091126002306`, Bengaluru, `21:32:21–21:33:25`) or 14 times (`031126028054`, Ahmedabad, `21:34:50–21:35:47`) and reports `"Completed 15 screening questions, but portal submission confirmation could not be verified."`

### Candidate Preference Verification
- **Confirmed Accurate:** `candidate_profile.json` explicitly stores `"are you currently residing in bengaluru or willing to relocate to bengaluru?": "Yes"` (`line 79`) and `"are you currently residing in ahmedabad or willing to relocate to ahmedabad?": "yes"` (`line 81`), and `preferences.target_locations` (`lines 117-124`) includes both `Bangalore` and `Ahmedabad`. Selecting `'Yes'` matched candidate preferences; the failure was purely non-advancement of the modal.

---

## 2. Root-Cause Trace of All 16 Updated Real-User Records

### A. 11 Unconfirmed Apply Clicks (`status='uncertain'`, `path='unknown'`, `dry_run=0`)
IDs: `515` (`081226909714`), `516` (`081226910094`), `518` (`081226910764`), `519` (`081226909664`), `520` (`081226909718`), `521` (`081226909699`), `522` (`081226908222`), `523` (`081226048502`), `524` (`081226049246`), `525` (`081226036237`), `526` (`081226910247`).

Two confirmed defects caused all 11 records:
1. **Text-input Naukri chatbot drawers missed by `_detect_in_app_questionnaire` (`src/automation/naukri_apply_engine.py:763-775`):**
   - Screenshot evidence: `naukri_uncertain_20261208_213225.png` (`081226909714`) shows Naukri's right-side chatbot drawer open with `"How much experience do you have in ASP.NET Core?"`, a text input (`e.g: 1 year`), and a disabled `Save` button.
   - `_detect_in_app_questionnaire` requires one of `interactive_selectors` inside the container, which **omits** `input[type='text']`, `input[class*='input']`, `.botMsg`, and `div[class*='botMsg']`. Thus detection returned `False`, Path 1 timed out after `8.0s`, and recorded `uncertain`.
2. **Naukri Pro-upsell confirmation banner rejected by `_check_easy_apply_success` (`src/automation/naukri_apply_engine.py:687-717`):**
   - Screenshot evidence: `naukri_uncertain_20261208_213530.png` (`081226036237`, `Dot Net Developer (Location: Mumbai) @ Worldline`) visibly displays `"Applied to \"Dot Net Developer (Location: Mumbai)\""` inside a green confirmation card alongside Pro-upsell text (`"Power up your applies with Pro..."`).
   - `_check_easy_apply_success` skips any matched container with `len(txt) > 160` (`line 692`) and rejects `"applied to "` text when trailing upsell text causes `_norm_text(role_part) != target_title` (`line 713`).

### B. Remaining 5 Records
- **`id=517` (`091126002306`):** Path 2 Bengaluru relocation loop x15 (`naukri_apply_engine.py:938-966`).
- **`id=46` (`031126028054`):** Retried by `retry_failed`, stuck in Path 2 Ahmedabad loop x14 (`21:34:50–21:35:47`), hit browser close at `21:35:48.477` (`naukri_apply_engine.py:416-431`). `retry_failed` (`main.py:1141-1165`) passed `err_msg=None` to `complete_job_lease`, which wrote `store.py:1142` `"Interrupted or uncertain application state."`.
- **`id=231` (`3200170576761904989`):** External form `https://jobs.blobstation.com/?current_job_designation=Software-Developer-(.NET-Core)` (`naukri_apply_error_20261208_213432.png`) routed to `NaukriAutoApplyEngine`, failing at `naukri_apply_engine.py:280-281` (`"Could not identify an active Apply button on the job listing."`).
- **`id=126` (`121126033478`):** Started by `_execute_retry_failed_jobs` at `21:35:59.904` after cron shutdown (`21:35:59.658`), failed at `naukri_apply_engine.py:149` (`Target page, context or browser has been closed`, `path='auth_required'`).
- **`id=91` (`271126501129`):** Expired listing recorded as `status='applied'` (Section 3).

---

## 3. Job `271126501129` (`id=91`) False Live Success & History Overwrite

### Confirmed Defect (`src/api/main.py:1138-1178`)
- **Pre-incident State (`jobblitz.sqlite3.bak.20261207_060443` & `job_queue.id=3494`):**
  `status='failed'`, `path='path_3_external_ats'`, `dry_run=0`, `retry_count=2`, `applied_at='2026-12-04T00:10:22.045742'`, `message='External ATS application not submitted (no final Submit button reached across 1 step(s)).'`
- **Execution Trace (`21:35:50.937–21:35:57.838 IST`):**
  1. `_execute_retry_failed_jobs` claimed `271126501129` (`source_workflow='retry_failed'`, attempt 3).
  2. `apply_to_job` detected an expired listing (`naukri_apply_engine.py:192-197`) and returned `status='expired'`, `path='listing_expired'`, `message='Job listing is expired or closed on Naukri.'`.
  3. `_execute_retry_failed_jobs` (`src/api/main.py:1138-1143`) checked only `if res_status in ["failed", "error"]:`. Because `"expired"` is neither, execution fell into `else: final_status = "applied"; err_msg = None`.
  4. `upsert_application` (`main.py:1166`) and `_apply_retry_update` (`main.py:1168-1177`) overwrote the valid Dec 4 `failed` (`path_3_external_ats`) history with `status='applied'`, `dry_run=False`, `path='listing_expired'`, `retry_count=3`, inflating the Live `applied` count (`181`).
  5. Note: `main.py:1089` also omits `job_info=job` when calling `engine.apply_to_job(...)`.

### Status Inconsistency Audit
- Across all `526` rows in `applications`, `id=91` (`271126501129`) is the **only** non-applied/error path recorded as `status='applied'`. (`54` rows have `status='applied'` with `path='already_applied'`: `51` Live, `3` Dry-Run.)

---

## 4. Shutdown Errors & Interrupted Submissions

- **Interrupted Submissions Protected (Confirmed):** `031126028054` (`id=46`) failed mid-Path 2 on browser close (`21:35:48.477`) and was correctly marked `status='uncertain'`, `uncertain=1` (`naukri_apply_engine.py:427-431` + `store.py:1142`), protecting it from automatic `retry_failed` (`main.py:991`).
- **New Work Started After Shutdown (Confirmed Defect):**
  - `[CRON] Hourly cron loop cancelled.` occurred at `21:35:59.658`.
  - `_execute_retry_failed_jobs` (`src/api/main.py:1033-1186`) has **no `is_shutting_down()` check** in its `for job in failed_jobs:` loop and started `121126033478` (`id=126`) at `21:35:59.904`, which crashed at `21:36:05.099` during session check (`naukri_apply_engine.py:149`). (No Apply click occurred on `121126033478`.)

---

## 5. Experience & Location Filtering

### Confirmed Defects
1. **Experience Filter Completely Inactive (`src/automation/naukri_scraper.py:200-202`):**
   - `_is_job_relevant` reads `exp_cfg.get("total_years") or profile.get("personal", {}).get("experience_years")`.
   - `candidate_profile.json:8` stores **`personal.years_of_experience: 2`**, and `experience` has no `total_years` key.
   - Consequently `raw_years` is always `None`, disabling the `min_req > cand_years + 2` filter and allowing `5–10`, `6–9`, `6–11`, `7–9`, and `9–14` year listings through for a 2-year candidate.
2. **Batch Apply `Location: Pune` Ignored (`src/automation/naukri_scraper.py:556, 619-626, 714-719`):**
   - `POST /api/multi-portal/scrape-and-apply` (`main.py:727, 849`) passed `Location: Pune` (`target_location="Pune"`) to `run_autonomous_apply_cycle`.
   - `_run_autonomous_apply_cycle_impl` never passes location-filtered `search_urls` to `scrape_recent_jobs` (falling back to all `36` feeds from `profile.preferences.target_locations`: Pune, Mumbai, Bangalore, Hyderabad, Ahmedabad, Remote) and `_revalidate_candidate` filters against `profile.preferences.target_locations`, ignoring `target_location`.

---

## 6. Redundant Discovery Across Batch Apply & Autopilot

- **Confirmed Overlap (`21:27:00–21:32:22 IST`):**
  - Autopilot cycle #42 (`dry_run=False`, `Limit=100`) started discovery at `21:27:00.433` across all `36` feeds.
  - Batch Apply (`dry_run=False`, `Limit=5`) started discovery 9 seconds later at `21:27:09.589` across the same `36` feeds in a second headless browser.
  - Logs show concurrent duplicate scrapes of the same feeds (`feed#9` at `21:27:02` and `21:27:12`; `feed#10` at `21:27:09` and `21:27:22`).
- **Mechanism:** `run_autonomous_apply_cycle` has no discovery cooldown/single-flight discovery lease, so concurrent Batch Apply and Autopilot cycles independently scrape identical feeds and race on `save_discovery_state`.

---

## 7. Synthetic `u_probe` / `u_restart` / `u1` Contamination

| Table / Path | Synthetic User ID | Count / State in Backup (`20261208_215711`) | Origin |
|---|---:|---|---|
| `applications` | `u_probe` | `1` row (`id=514`, `job_id='100000000999'`, `applied`, `dry_run=0`) | Ad-hoc verification probe (`2026-12-07 18:34 UTC`) |
| `applications` | `u1` | `1` row (`id=513`, `job_id='promo_1'`, `applied`, `dry_run=1`) | Ad-hoc verification probe (`2026-12-07 17:03 UTC`) |
| `cron_state` | `u_probe` | `1` row (`is_running=1` before pre-merge disable, `dry_run=1`, `cycles=42`, `quota_state.blocked=True`) | Ad-hoc verification probe (`2026-12-07 18:34 UTC`) |
| `cron_state` | `u_restart` | `1` row (`is_running=0`, `dry_run=1`, `cycles=0`, `quota_state.blocked=True`, `verify_in_progress=True`) | Restart verification probe (`2026-12-08 16:09 UTC`) |
| `private/users/u_probe` | `u_probe` | Directory on disk | Ad-hoc verification probe |
| `job_queue` / `pending_questions` | — | `0` synthetic rows (`3494` and `1` are 100% real user) | — |

- **Counter Impact:** Per-user queries (`WHERE user_id = ...`) are unaffected, but global cross-user queries (e.g., total `applications` = `526` vs `524`, or `cron_state WHERE is_running=1` blocking pre-merge checks) are polluted.
- **Safe Cleanup Recommendation (when authorized):** Take a SQLite backup, then delete `WHERE user_id IN ('u_probe', 'u_restart', 'u1')` from `applications` and `cron_state`, and remove `private/users/u_probe` inside an exclusive process lock.

---

## 8. Quota State Verification

- **Real User (`a795c25856b182adda16a575722b6f51`):** `quota_state` is `None` in `cron_state.latest_summary_json`, and `0` quota banners or quota log warnings appeared in the `21:24–21:36 IST` logs. There is no local quota block.
- **Synthetic Users Only:** `quota_state.naukri.blocked = True` exists only on `u_probe` and `u_restart`. Portal quota availability is not assumed without verified submission or explicit portal evidence.

---

## Confirmed Defects Summary, Severity & Recommended Implementation Order

| Priority | Severity | Defect & Location | Minimal Fix |
|---|---|---|---|
| **1** | **Critical** | `retry_failed` marks `"expired"` / non-applied statuses as `applied` (`src/api/main.py:1138-1143`) | Explicitly handle `"expired"` -> `"expired"` (or `"skipped"`), `"needs_user_answer"`, `"disabled_on_hold"`; only mark `"applied"` when `res_status in ("applied", "submitted", "already_applied")`. Pass `job_info=job` at `main.py:1089`. |
| **2** | **High** | `_execute_retry_failed_jobs` starts work after shutdown (`src/api/main.py:1033`) | Add `if is_shutting_down(): break` at the top of the `for job in failed_jobs:` loop. |
| **3** | **High** | Text-input chatbot missed by `_detect_in_app_questionnaire` (`src/automation/naukri_apply_engine.py:763-775`) | Add `"input[type='text']"`, `"input[class*='input']"`, `".botMsg"`, `"div[class*='botMsg']"` to `interactive_selectors`. |
| **4** | **High** | Path 2 `div:has-text('Save')` click-stall & missing advancement check (`src/automation/naukri_apply_engine.py:938-951`) | Remove bare `div:has-text('Save')` (prefer `button:has-text('Save'):not([disabled])`, `.sendMsg`, `button[type='submit']`); track `(last_prompt, bot_msg_count)` and abort cleanly if unchanged after retry instead of looping 15x. |
| **5** | **High** | `_check_easy_apply_success` rejects Pro-upsell confirmation card (`src/automation/naukri_apply_engine.py:687-717`) | Check first line / heading of confirmation banner before `len > 160` truncation and match `target_title` cleanly when quoted/followed by upsell text. |
| **6** | **Medium** | Experience filter dead (`src/automation/naukri_scraper.py:200-202`) | Include `profile.get("personal", {}).get("years_of_experience")` fallback when reading `raw_years`. |
| **7** | **Medium** | Batch Apply `target_location` ignored (`src/automation/naukri_scraper.py:556, 619, 714`) | When `target_location` is non-empty, build `search_urls` and filter `_revalidate_candidate` for `target_location` rather than all `profile.preferences.target_locations`. |
| **8** | **Low** | Redundant concurrent discovery across Batch Apply & Autopilot (`src/automation/naukri_scraper.py:619`) | Add a short discovery cooldown / single-flight lock (e.g., skip full rescrape if a scan completed within N minutes and backlog is non-empty) while keeping apply execution independent. |

### Hypotheses Requiring Separate Runtime Verification (Not Yet Observed in Code/Logs)
- Exact DOM class hierarchy of the Dec 8 Naukri Pro-upsell card in `naukri_uncertain_20261208_213530.png` (whether `.apply-message` wraps the entire upsell card or a child node).
- Whether `3200170576761904989` (`jobs.blobstation.com`) originated from a Naukri card link or an earlier Phase 1/legacy scrape before URL validation.
