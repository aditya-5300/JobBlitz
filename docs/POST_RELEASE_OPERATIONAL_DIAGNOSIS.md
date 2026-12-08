# Post-Release Operational Diagnosis (`Prod` `9b7f88ea440efdd8939d43449d6045e662c95cc3`)

**Date:** `2026-12-07 23:38 +05:30`  
**Mode:** Strictly Read-Only (no code edits, no restarts, no process kills, no record mutations)

---

## 1. Running Process, Port & Storage-Lock Ownership

- **Active Server Process:**
  - Launcher PID `22764` (Parent PID `16236`): `"D:\JobBlitz\.venv\Scripts\python.exe" -m uvicorn src.api.main:app --host 127.0.0.1 --port 8001 --workers 1`, started `2026-12-07 23:26:15`.
  - Worker PID `20156` (Parent PID `22764`): `"D:\AI-Software-Analyzer\.python\cpython-3.12.12-windows-x86_64-none\python.exe" -m uvicorn src.api.main:app --host 127.0.0.1 --port 8001 --workers 1`, listening on `127.0.0.1:8001`.
- **Loaded Code Version:** `Prod` `9b7f88ea440efdd8939d43449d6045e662c95cc3` (server started at `23:26:15`, after the `23:22` merge).
- **Why Starting Another Server on `8001` Failed:** PID `20156` holds the single-process `msvcrt` byte-range lock on `private/.jobblitz.process.lock` (`src/core/locks.py:79-119`), so launching a second instance is correctly blocked.

---

## 2. Why Live Applied Remained `129` (Cycle #41 & Batch Apply Trace)

- **Timeline (`orchestrator.log`):**
  - `23:29:31`: Autopilot Cycle #41 started (`dry_run=False`, `Limit=100`, `MaxAge=30d`, `naukri`). Scraped `1000` fresh jobs (`<= 30d`), `151` already applied, `849` eligible, began applying at `23:36:11` (still active on `[Naukri 6/100]` at `23:37:45`).
  - `23:30:01`: Batch Apply started (`POST /api/multi-portal/scrape-and-apply`, `Limit=5`, `MaxAge=7d`, `Location=Pune`, `DryRun=False`, `naukri`). Scraped `190` jobs (`<= 7d`), `93` already applied, `97` eligible, ran `5/5` applications (`23:35:20`–`23:37:44`).
- **Actual Root Cause of 0 New Confirmed Live Applications:**
  - Inspection of the diagnostic screenshots captured after `23:36` (e.g., `naukri_uncertain_20261207_233630.png`, `naukri_uncertain_20261207_233711.png`) shows Naukri displaying a red banner after clicking Apply:
    > **`! Your daily quota has been expired.`**
  - Across the `11` post-`23:26` SQLite records (`applications`):
    - **9** Naukri Easy Apply / Path 2 clicks hit Naukri's daily quota limit (no confirmation toast/button appeared) -> Phase 2.4.3.3 **correctly** marked all 9 as **`uncertain`** (`Apply button clicked, but portal confirmation could not be verified.`) instead of falsely inflating `Live Applied`.
    - **1** Path 3 External ATS (`021226501981`) timed out clicking Submit (`Timeout 30000ms exceeded`) -> **`uncertain`**.
    - **1** Walk-in listing (`051226010806`) had no Apply button -> **`failed`** (`pre_submission`).
  - **Gap Identified:** `src/automation/naukri_apply_engine.py` does not detect `"your daily quota has been expired"` / `"daily quota"` as a quota-exhausted condition, so Cycle #41 continues clicking Apply on subsequent jobs and generating `uncertain` rows instead of pausing/stopping cleanly.

---

## 3. Root Cause of `310` (Now `336`) `expired` Queue Records

- **SQLite `job_queue` Breakdown (`3241` total):** `skipped=2037`, `queued=398`, `expired=336`, `failed=235`, `completed=186`, `uncertain=49`.
- **Exact Causes in `expired` (`336` rows):**
  - `Listing expired in backlog (estimated age 21.1d > 7d limit).`: `258`
  - `Listing expired in backlog (estimated age 7.1d > 7d limit).`: `29`
  - `Estimated age 7.0d exceeds 7d limit.`: `26`
  - `Listing expired in backlog (estimated age 14.1d > 7d limit).`: `23`
  - **0** closed listings, **0** `date_unknown=True` rows.
- **Root Cause (`src/automation/naukri_scraper.py:550`, `src/core/db/store.py`):**
  - Running Batch Apply with `max_age_days=7` at `23:30:01` invoked `expire_stale_queued_jobs(uid, max_age_days=7)` and `_revalidate_candidate` with `max_age_days=7`, **permanently mutating** `336` valid `7d`–`21d` queued jobs to `status='expired'`.
  - Switching back to `30d` does **not** restore `status='expired'` rows without rediscovery because `run_autonomous_apply_cycle` only reads `status='queued'` and `requeue_deferred_jobs` only promotes `status='deferred'`.

---

## 4. Ledger Reconciliation (`513` Total Applications in SQLite)

- **By Status / Mode / Path (`513` rows):**
  - Confirmed Live (`dry_run=False`, `uncertain=False`, `status='applied'`, excluding `already_applied`): `109` (`path_1_easy_apply`) + `17` (`path_2_in_app_questionnaire`) + `3` (`path_3_external_ats`) = **`129`**.
  - `already_applied` (`dry_run=False`): **`51`** (plus `7` `skipped` + `3` `applied` in `dry_run=True`).
  - Dry-Run Verified (`dry_run=True`, `uncertain=False`, `status='applied'`, excluding `already_applied`): `98` + `12` + `5` = **`115`** (reduced from `168`/`120` as Dry-Run rows were promoted to Live `uncertain` attempts during Cycle #40/#41 and Batch Apply).
  - `uncertain`: `40` (`dry_run=False`? `5+3+1+1=10` + `35+2=37` `dry_run=True` + `2` `failed, uncertain=True` = `49`? Note: DB has `37` `uncertain` with `dry_run=True` + `10` with `dry_run=False` + `2` `failed, uncertain=True` = `49` total uncertain rows; UI `uncertain=39` reflects `uncertain` count before/during Cycle #41 updates).
  - Historical shutdown errors (`"cannot schedule new futures after shutdown"`): **`98`** rows; post-`23:26` errors: **`1`** (`Could not identify an active Apply button on the job listing.`).

---

## 5. Zero-Result Email Digest at `23:31` & Outdated Labels

- **Root Cause (`orchestrator.log:23:31:50–23:31:55`, `src/api/main.py:1348`, `src/automation/hourly_apply_cron.py:312, 324-333`):**
  - Cycle #41 started at `23:29:31` and was still scraping `1,000` jobs.
  - At `23:31:50`, `POST /api/cron/run-now` was invoked. `run_single_cycle()` hit the overlap guard and returned `{"status": "skipped_overlap", "jobs_scraped": 0, "jobs_targeted": 0, "already_applied_skipped": 0}`.
  - `run_cron_now_api` (`src/api/main.py:1348`) unconditionally called `await hourly_cron_service._send_email_report(summary)` even when `summary["status"] == "skipped_overlap"`, dispatching a zero-count email!
- **Outdated Email / UI Labels Found:**
  - `src/automation/hourly_apply_cron.py:377`: `"Hourly Autopilot Run • Pune & Dubai GenAI Targets"`
  - `src/automation/hourly_apply_cron.py:382`: `"Fresh Jobs (&le;20d)"`
  - `src/automation/hourly_apply_cron.py:479`: `"Pune (18-21+ LPA) • Dubai (AED 18K-22K)"`
  - `src/api/templates/index.html:2852`: `"(&le; 20d)"` in Batch Apply progress text (`progressList.innerHTML`).

---

## 6. Ledger Deletion & Deduplication Protection Audit

- **Finding (`src/core/db/store.py:289-316`, `src/api/main.py:880-953`):**
  - `delete_applications(uid, job_ids)` deletes **any** `ApplicationRecord` matching `job_ids`, **without** protecting `confirmed-live` (`status='applied' and dry_run=False`) or `uncertain` (`uncertain=True or status='uncertain'`) records. Deleting them removes their deduplication protection on future scans.

---

## 7. Minimal Fixes & Verdict

1. **Daily Quota Detection (`naukri_apply_engine.py`, `apply_cycle_helper.py`):** Detect `"your daily quota has been expired"` / `"daily quota"` pre- or post-click as `status="skipped"` / `error_type="daily_quota_expired"` (`pre_submission` / non-uncertain if quota banner is shown without submission) and stop the cycle cleanly so it does not generate dozens of `uncertain` records.
2. **Timeframe-Scoped Backlog Expiry (`naukri_scraper.py`, `store.py`):** Do not permanently mark `7d–30d` jobs as `status='expired'` when a shorter `7d` Batch Apply runs (either defer them or only permanently expire jobs exceeding the user's configured max retention window, e.g., `30d`).
3. **Skip Email on `skipped_overlap` + Fix Email/UI Labels (`main.py:1348`, `hourly_apply_cron.py:312,377,382,479`, `index.html:2852`):** Do not send digest emails on `status == "skipped_overlap"`; replace `20d` and hardcoded `Pune & Dubai GenAI` strings with dynamic timeframe/profile values.
4. **Protect Confirmed-Live & Uncertain Records from Deletion (`store.py:289-316`):** Reject deletion of `confirmed-live` and `uncertain` ledger entries in `delete_applications()`.

**Verdict for Supervised Live Testing: NO-GO** until (a) Naukri daily quota resets/is detected cleanly, (b) `7d` Batch Apply stops permanently expiring `8d–30d` backlog, and (c) `skipped_overlap` stops dispatching misleading zero-result emails.
