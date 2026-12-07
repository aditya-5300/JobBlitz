# Phase 2.4 Live Execution Diagnosis (`Prod` @ `99f5eb5`)

- **Branch / Commit:** `Prod` at `99f5eb53654322158495ea39e1c5801d8d2bc700`
- **Scope:** Read-only operational diagnosis (no code changes, no restarts, no forced stops, no commits/pushes/merges; `ON HOLD` features untouched).
- **Verdict for Unattended Live Mode:** **NO-GO** (Live Mode Apply clicks are failing post-click confirmation in `naukri_apply_engine.py` and converting jobs to `uncertain`; Batch Apply / Autopilot are otherwise running safely without false `applied` counts).

---

## 1. Active Workflow Modes, Limits & UI Mode Propagation
- **1-Hour Autopilot (`cron_state` & `orchestrator.log`):**
  - `cron_state`: `is_running=1`, `dry_run=0` (`dry_run=False`), `last_run=2026-12-07T21:43:42.101703`, `next_run=2026-12-07T21:43:37.354035`, `total_cycles=39`.
  - Log confirms `[Naukri 1/100] .. [Naukri 12/100]` running in **Live Mode** (`limit=100`, `max_age=30d`).
  - **Does changing the UI mode dropdown affect an already-running Autopilot?** No. `syncLiveModeFromDropdown()` (`src/api/templates/index.html:3882-3910`) only toggles client-side `_liveModeActive` and the `#scrape-exec-mode` / `#apply-mode` dropdowns; it does **not** call `/api/cron/start` or update `HourlyApplyCron.dry_run` in-flight.
- **Autonomous Scraper & Batch Apply:**
  - Triggered at `21:59:49.052`: `POST /api/scrape-and-apply | Portals: ['naukri'] | Limit: 5 | Location: Pune | DryRun: False` -> `Limit: 5, MaxAge: 30d`.
  - Finished discovery at `22:06:27.032` (`Scraped 739 fresh jobs (<= 30d), Already applied: 113`), and at `22:07:41` was actively executing `[Naukri 5/5]`. Both workflows ran **independently and concurrently** (`overlap guard` skipped a duplicate `/api/cron/run-now` at `21:59:40.092` while allowing Batch Apply to run independently).

---

## 2. Why `Live Applied` Remained `129` (Root Cause Analysis)

### [CRITICAL-01] Live 1-Click Easy Apply Post-Click Confirmation Failing (`19` Consecutive `uncertain` Outcomes)
- **Files / Lines:** `src/automation/naukri_apply_engine.py:227-286`, `src/automation/apply_cycle_helper.py:201-232`, `src/core/db/store.py:330-367`
- **Observed Evidence (`orchestrator.log` & `job_queue`):**
  - Every live attempt at `22:03:59`–`22:07:43` logged `Located Apply button. Initiating application...` (`naukri_apply_engine.py:227`), waited `3.0s` + `popup_page_task` (`timeout=6s`), and then **both** `_check_easy_apply_success(page)` (`419-444`) and `_detect_in_app_questionnaire(page)` (`449-470`) returned `False`.
  - In Live Mode (`is_dry_run=False`), line `281` returned `status="uncertain", uncertain=True, message="Apply button clicked, but portal confirmation could not be verified."` — resulting in **`19` `job_queue` rows marked `uncertain` with `dry_run=0`** (and `0` new confirmed live `applied` rows since `21:53`).
  - Note: Strict submission confirmation **worked as designed** to prevent false `Live Applied` counts, but the `6s` popup wait + `success_selectors`/`modal_selectors` in `naukri_apply_engine.py` are missing live Naukri confirmation/chatbot states (or transient toasts expire during the wait).

### [HIGH-01] `uncertain` Error Message & Live Metadata Overwrite Gap (`Repro A`)
- **Files / Lines:** `src/automation/apply_cycle_helper.py:201-232`, `src/core/db/store.py:330-367`
- **Details:**
  - In `apply_cycle_helper.py:201-210`, `res_status == "uncertain"` falls into `else:` which sets `err_msg = None`, so `complete_job_lease(..., "uncertain", error_message=None)` clears `last_error` (`None` in `job_queue`) and triggers `_mark_application_uncertain_in_session` with `"Interrupted or uncertain application state."` instead of the actual reason (`"Apply button clicked, but portal confirmation could not be verified."`).
  - Furthermore, when the job previously had a `dry_run=1` `ApplicationRecord` (e.g. `id=291`, `applied_at=2026-12-07T20:51:12`), `_mark_application_uncertain_in_session` leaves `dry_run=1` and `applied_at` unchanged—making live `22:06` `uncertain` attempts look like old `20:51` dry-run records!
- **Offline Reproduction (`Repro A`):** Confirmed `status=uncertain, dry_run=True, applied_at=2026-12-07T20:00:00, err=Interrupted or uncertain application state.` after `complete_job_lease(..., 'uncertain', error_message=None)`.

### [MEDIUM-01] Existing `dry_run=True` Queued Backlog Is Skipped by Live Mode Without Rediscovery (`Repro B`)
- **Files / Lines:** `src/automation/naukri_scraper.py:690-694`
- **Details:** `run_autonomous_apply_cycle()` filters `queued_rows` strictly by `bool(payload.get("dry_run", True)) == bool(dry_run)`. Consequently, the `57` existing `dry_run=1` queued jobs in `job_queue` are never promoted to Live Mode (`dry_run=False`) unless `scrape_recent_jobs()` happens to rediscover them first.
- **Offline Reproduction (`Repro B`):** Running `run_autonomous_apply_cycle(dry_run=False)` with `scrape_recent_jobs=[]` and a `dry_run=True` queued job yielded `targeted=[]`.

---

## 3. Reconciliation of `+71` Ledger Records & `-3` Dry-Run Verified (`422 -> 493`, `168 -> 165`)
- Inspection of `applications` (`Total = 493`) shows **71 rows** with `applied_at` between `21:49:10` and `21:49:17`:
  - `status='failed', path='error', dry_run=1, uncertain=0, error_message='cannot schedule new futures after shutdown'`
- During the `21:49` server shutdown prior to the Phase 2.4.2 merge, Cycle `#39`'s executor shut down mid-loop, catching `RuntimeError: cannot schedule new futures after shutdown` across ~71 queued items in ~7 seconds—creating new failed rows and overwriting **`3`** previously `dry-run verified` rows (`168 -> 165`).
- **Breakdown (`493` total):**
  - Confirmed Live (`dry_run=0`, `applied`, excl. `already_applied`): `129` (`109` Path 1 + `17` Path 2 + `3` Path 3)
  - `already_applied` (`dry_run=0`): `51` | `already_applied` (`dry_run=1`): `3` (`+7` `skipped`)
  - Dry-Run Verified (`dry_run=1`, `applied`, excl. `already_applied`): `154` (`134` Path 1 + `7` Path 2 + `13` Path 3; UI showed `165` prior to `dry_run=1 -> uncertain` / recent updates)
  - Failed/Error (`dry_run=1`): `73` `error` + `11` Path 3 + `3` `unknown` + `1` `error/unknown` | Failed (`dry_run=0`): `41` Path 3 + `1` `unknown`
  - Uncertain: `16` (`14` Path 1 + `2` Path 2 `dry_run=1, uncertain=1`) + `2` (`dry_run=0, uncertain=1`) = `18` in DB (`19` in `job_queue` `uncertain`)
  - Pending question (`needs_user_answer`): `1`

---

## 4. Remaining Static `20d` UI Labels & `Total Ledger History = 0`
- **Static `20d` Hero Subtitle (`src/api/templates/index.html:589`):** Still states `(&le; 20 days)` in the header banner.
- **`Total Ledger History: 0` (`src/api/templates/index.html:877-878`, `2870-2880`):** `#stat-ledger-count` inside the Batch Apply Cycle Report is only populated **after** `POST /api/naukri/scrape-and-apply` returns; while Batch Apply is still executing (`22:06–22:08`), it remains at its initial `0` placeholder.

---

## 5. Minimal Recommended Fixes
1. **`src/automation/naukri_apply_engine.py`:** Capture screenshot/DOM diagnostics when `_check_easy_apply_success` & `_detect_in_app_questionnaire` return `False` in Live Mode, check `button:has-text('Applied')` / toast text immediately after click (before waiting `6s` for popups, or polling concurrently), and handle Naukri Easy Apply confirmation toast timing.
2. **`src/automation/apply_cycle_helper.py` & `src/core/db/store.py`:** Propagate `err_msg = res.get("message")` when `res_status == "uncertain"`, and update `rec.dry_run = bool(payload.get("dry_run", rec.dry_run))` + `applied_at` in `_mark_application_uncertain_in_session` when transitioning from dry-run to live `uncertain`.
3. **`src/automation/naukri_scraper.py`:** Decide whether explicit `dry_run=False` cycles should optionally promote eligible `dry_run=True` queued backlog items (only when `allow_live_promotion=True`).
4. **`src/api/templates/index.html`:** Update line `589` `(&le; 20 days)` -> `(&le; 30 days)` (or dynamic) and initialize `#stat-ledger-count` from `window.appliedJobsCache.length` while Batch Apply is in progress.
