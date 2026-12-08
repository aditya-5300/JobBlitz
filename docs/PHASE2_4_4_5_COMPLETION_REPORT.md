# Phase 2.4.4.5 Completion Report — Naukri Outcome Integrity & Path 2/Location Fixes

- **Branch:** `feat/naukri-outcome-integrity` (from `Prod` `d2a784c8ddd04ea040ad03327118db4c3ed48a8a`)
- **Date:** `2026-12-09 01:22 +05:30`
- **Reference:** `docs/SUPERVISED_LIVE_TEST_REPORT.md`
- **Status / Recommendation:** **GO** for independent review (no commits, pushes, merges, or DB mutations performed)

---

## 1. Before / After Changes

1. **Centralized Outcome Classification (`src/automation/submission_state.py`, `apply_cycle_helper.py`, `pending_questions_manager.py`, `src/api/main.py`):**
   - **Before:** `execute_leased_apply_cycle` (`apply_cycle_helper.py`) fell back to `status = "applied"` for `needs_user_answer` and unknown statuses; Manual Apply (`main.py`), `retry_failed`, and `Save & Re-Apply` had duplicated outcome logic.
   - **After:** Added `classify_outcome(result, dry_run=..., is_shutdown=...)` in `submission_state.py` shared across Batch Apply, Autopilot, Quota Verify, Manual Apply, Retry Failed, and Save & Re-Apply. `needs_user_answer` maps to `status="needs_user_answer"`, `queue_status="deferred"` (never `"applied"` or `"completed"`), preserving `pending_questions` in SQLite/Action Center and duplicate protection. Live `"applied"` requires `ATTEMPT_CONFIRMED`.
2. **Company Metadata Integrity (`src/automation/naukri_apply_engine.py`, `pending_questions_manager.py`):**
   - **Before:** Broad `.comp-info a` / `[class*='company-name']` selectors matched sidebar/promo cards (recording `"LeadSquared"` in `pending_questions.json` for `251126026846` instead of `"Vy Systems"`).
   - **After:** Scoped company extraction to JD header selectors and prioritized verified `passed_job_info["company"]` (`"Vy Systems"`), with `job_info` passed consistently from `resolve_and_reapply`.
3. **Confirmation Detection & Sanitized DOM Capture (`src/automation/naukri_apply_engine.py`):**
   - **Missing Evidence Identified:** Existing artifacts contain 4 PNG screenshots (`naukri_uncertain_20261209_010003.png`, `010023.png`, `010109.png`, `010131.png`) showing the green `Applied to "..."` Pro-upsell card, plus 4 `myapply/historypage` verification screenshots, but **no saved HTML/DOM dump** identifying the live wrapper CSS class.
   - **Fix:** Avoided guessing unverified selectors or weakening guards; added sanitized `[NAUKRI-DIAG]` capture (`url`, `"Applied to"` banner `tag`/`id`/`className`/`parentClassName`, redacted body snippet) on unconfirmed Live clicks so future authorized tests record the exact selector.
4. **Path 2 Controls & Checkbox Extraction (`src/automation/naukri_apply_engine.py`):**
   - **Before:** `chips` ignored `<input type="checkbox">` labels (`Choices: []` on `251126026846`) and `text_input` missed `contenteditable` / untyped inputs (`301026026204`).
   - **After:** Extracts visible checkbox labels into `choices`, checks only matching truthful saved options, and supports `div[contenteditable='true']` / `[role='textbox']` / `input:not([type])` with `input`/`change` event dispatch and keyboard fallback.
5. **Hybrid Location Filter (`src/automation/naukri_scraper.py`):**
   - **Before:** `flexible_tokens` included `"hybrid"`, allowing `"Hybrid - Bengaluru"` / `"Hybrid - Hyderabad"` to bypass `target_location="Pune"`.
   - **After:** Removed `"hybrid"` from flexible tokens (hybrid jobs must match an actual target city); `"remote"`/`"wfh"` follow explicit `target_locations` preferences. Out-of-scope jobs remain `queued` for Autopilot (`skip_cycle`).
6. **Batch Limit = 1 Support (`src/api/templates/index.html`, `src/api/main.py`):**
   - Added `<option value="1">Apply to Top 1 Job</option>` to `#scrape-batch-limit` and verified API `limit=1` enforcement via `/api/multi-portal/scrape-and-apply` independent of Autopilot `APPLY_LIMIT`.

---

## 2. Read-Only Reconciliation Recommendations (Do Not Execute Automatically)

After independent `https://www.naukri.com/myapply/historypage` verification (including the 4 uploaded screenshots from `09 Dec '26`):
1. **Promote 4 Portal-Confirmed `uncertain` Jobs to `applied`:**
   - `071226034922` (`.NET Developer` @ Maxnet Technologies, `id=527`) -> `status='applied'`, `uncertain=0`, `path='path_1_easy_apply'`
   - `291026012797` (`.Net Kubernetes with Python Full Stack Developer` @ Intellics Global Services, `id=396`) -> `status='applied'`, `uncertain=0`, `path='path_1_easy_apply'`
   - `070926013503` (`C# Developer` @ Biesse, `id=64`) -> `status='applied'`, `uncertain=0`, `path='path_1_easy_apply'`
   - `241126026976` (`.NET Full Stack Developers | In Person Drive` @ Rocket India, `id=407`) -> `status='applied'`, `uncertain=0`, `path='path_1_easy_apply'`
   *(Note: `Forward Eye Technologies` / `081226910247` is **unverified** and excluded from the promotion list pending dedicated portal ID verification.)*
2. **Correct `Vy Systems` False Success (`251126026846`, `id=420`):**
   - Only if absent from `myapply/historypage`, update `applications.id=420` from `applied` to `needs_user_answer`, `job_queue.id=2519` from `completed` to `deferred`, and restore the pending question in SQLite `pending_questions` with `company='Vy Systems'` and `choices=['Hyderabad', 'Bengaluru', 'Pune']`.
3. **Correct Historical `listing_expired` False Success (`271126501129`, `id=91`):**
   - Update `applications.id=91` (`path='listing_expired'`) from `status='applied'` to `status='expired'`.

---

## 3. Verification Results (Isolated Storage)

- `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic`: **Passed** (`exit 0`)
- `git diff --check`: **Passed** (`exit 0`)
- Secret scan on `git diff`: **Passed** (`SECRET_HITS: 0 []`)
- Focused regressions (`test_39`–`test_43` in `tests/test_phase2_4_regressions.py`): **Passed** (`Ran 5 tests in 0.397s — OK`)
- Full verification suite (`tests/run_all_verifications.py` in temp `JOB_HUNT_STORAGE_ROOT`): **Passed** (`Ran 118 tests in 80.570s — OK`, `OVERALL: ALL TESTS PASSED`)

## 4. Remaining Runtime Uncertainties

- Exact CSS class/tag of Naukri's live Pro-upsell confirmation card wrapper remains uncaptured until the next authorized Live run triggers `[NAUKRI-DIAG]`.
- Until then, confirmed Naukri Easy Apply submissions rendering that card will continue to fail safely as `uncertain` (preventing duplicate retries).
