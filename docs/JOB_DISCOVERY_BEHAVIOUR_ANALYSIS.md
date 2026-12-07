# JobBlitz Naukri Job Discovery Behaviour Analysis

**Branch:** `Prod` (`8423f9c`)
**Date:** 2026-12-07
**Scope:** Read-only analysis of **Autonomous Scraper & Batch Apply** and **1-Hour Autopilot** for Naukri (no code or configuration changes).

---

## 1. Executive Summary & Requirement-Wise Verdict

| # | Requirement | Verdict | Summary |
|---|---|---|---|
| 1 | Discovery flow & execution frequency | **PASS** | Batch Apply runs on-demand (`POST /api/naukri/scrape-and-apply`); 1-Hour Autopilot runs every `3600s` (`HourlyApplyCron._cron_loop`). |
| 2 | Filtering basis (relative age vs startup/`last_run`/calendar) | **PASS** | Filters by Naukri relative posting age (`age_days <= max_age_days`, default `20d`), **not** startup time, `last_run`, or calendar day. |
| 3 | Effective limits, search URLs & user overrides | **PASS** | `MAX_JOB_AGE_DAYS=20`, `APPLY_LIMIT=5`, `max_pages=2`, `max_results=80`, `CRON_INTERVAL_SECONDS=3600`; per-user `preferences` override keywords/locations/exclusions. |
| 4 | 7 PM IST startup discovers 12 AM–7 PM & prior-day jobs | **PASS (with cap note)** | Midnight, morning, afternoon (`age_days=0`), and prior-day (`1d`–`20d`) jobs are all eligible on the 7 PM run, subject to `max_pages=2`, `max_results=80`, and `APPLY_LIMIT=5`/cycle. |
| 5 | Pagination, sorting, queue persistence & missed-job risk | **PARTIAL** | Pagination (`-2`) works, but search URLs omit `sort=date`/`jobAge`, `max_results=80` is shared across all keyword×location feeds, and unapplied jobs beyond `limit=5` wait for the next hourly re-scrape. |
| 6 | IST midnight rollover & date parsing | **PASS** | Discovery uses relative `age_days` (no midnight drop-off); UI `Today` Live Applied counter (`updateLiveAppliedTodayCounter`) resets at `00:00 IST`. |
| 7 | Concurrent Batch/Autopilot, canonical IDs & safety | **PASS** | Independent execution via SQLite `uq_job_queue_active_user_job`, canonical Naukri IDs (`\d{10,}`), lease heartbeat, dry-run→live separation, and `uncertain` protection. |
| 8 | Offline 7 PM & midnight rollover simulation | **PASS** | Simulated 12:05 AM, 9 AM, 3 PM, 8 PM, 1d, 3d, 25d, dry-run, live, `uncertain`, and `failed` cases in isolated SQLite. |

---

## 2. Current Behaviour & File/Line Evidence

1. **Execution Entry Points & Frequency:**
   - **Batch Apply:** `POST /api/naukri/scrape-and-apply` → `_execute_scrape_and_apply()` (`src/api/main.py:806-830`) → `NaukriJobScraper.run_autonomous_apply_cycle(..., source_workflow="batch_apply")`.
   - **1-Hour Autopilot:** `HourlyApplyCron._cron_loop()` (`src/automation/hourly_apply_cron.py:135, 250-298`) runs every `DEFAULT_INTERVAL_SECONDS = max(60, settings.CRON_INTERVAL_SECONDS)` (`3600s` default) → `_execute_scraper_cycle(..., source_workflow="autopilot")` → `NaukriJobScraper.run_autonomous_apply_cycle(..., source_workflow="autopilot")`.
2. **Search URLs & Limits (Non-Sensitive):**
   - `src/core/search_preferences.py:19-25`: Builds `https://www.naukri.com/<keyword>-jobs-in-<location>` for every `(keyword, target_location)` pair in `ProfileRepository` (no `jobAge` or date-sort query parameter).
   - `config/settings.py:18-21`: `CRON_INTERVAL_SECONDS=3600`, `CRON_DRY_RUN=True`, `APPLY_LIMIT=5`, `MAX_JOB_AGE_DAYS=20`.
   - `src/api/main.py:195-201` & `src/api/templates/index.html:784-795`: UI/API expose `max_age_days` (`20`, `14`, `7`) and `limit` (`5`, `3`, `10`).
   - `src/automation/naukri_scraper.py:183-214`: `scrape_recent_jobs()` defaults to `max_pages=2`, `max_results=80`, appending `-2` via `_build_paginated_url()` (`naukri_scraper.py:134-141`).
3. **Age Parsing, Relevance & Deduplication:**
   - `parse_job_age_days()` (`naukri_scraper.py:107-122`): `"just now"`, `"today"`, `"few hours"`, `"hour"` → `0`; `"week"` → `weeks * 7`; `"month"` → `30`; integer digits → `int(nums[0])`; unrecognized non-numeric text → `0`.
   - `_is_job_relevant()` (`naukri_scraper.py:144-181`): Skips jobs requiring `> cand_years + 2` years or cities outside `target_locations` (remote/hybrid/WFH/Pan India always pass).
   - `filter_unapplied_jobs()` (`src/automation/apply_cycle_helper.py:33-78`): Excludes `uncertain` and confirmed live `applied`/`submitted` jobs, retries `failed`/`error` up to `retry_count < 3`, and allows `dry_run=True` records to be attempted in Live Mode (`dry_run=False`).
   - `execute_leased_apply_cycle()` (`apply_cycle_helper.py:118-265`): Acquires per-job SQLite leases (`uq_job_queue_active_user_job`) with 60s `run_with_lease_heartbeat()` renewal, preventing duplicate claims between concurrent Batch Apply and Autopilot.
4. **IST Midnight Handling:**
   - Scraper discovery does **not** depend on IST midnight (`00:00 IST`), so jobs posted shortly before midnight continue to qualify seamlessly (`0d` → `1d`) across midnight.
   - Dashboard daily counter `updateLiveAppliedTodayCounter()` (`src/api/templates/index.html:2932-2946`) uses `Asia/Kolkata` (`getIstDateKey`) and resets automatically at `00:00 IST`.

---

## 3. Practical 7:00 PM IST Example & Offline Simulation

**Scenario:** User starts JobBlitz at **7:00 PM IST** in Live Mode (`dry_run=False`, `max_age_days=20`, `limit=5`) and enables 1-Hour Autopilot:
1. **7:00 PM Cycle:** Scrapes Naukri feeds. Jobs posted at **12:05 AM IST** (`"Today"` → `0d`), **9:00 AM IST** (`"10 hours ago"` → `0d`), **3:00 PM IST** (`"4 hours ago"` → `0d`), and **yesterday** (`"1 day ago"` → `1d`) are **all discovered**.
   - Confirmed live-applied jobs (`1000000001`) and `uncertain` jobs (`1000000003`) are **skipped**.
   - Prior `dry_run=True` job (`1000000002`) and retryable `failed` job (`1000000005`, `retry_count=1`) are **eligible**.
   - `apply_queue = unapplied_jobs[:5]` applies to the top 5 eligible jobs.
2. **8:00 PM Autopilot Cycle:** A new job posted at **7:30 PM IST** (`"Just now"` → `0d`) plus any remaining unapplied jobs from 7:00 PM are discovered, while the 5 jobs applied at 7:00 PM are skipped via SQLite `applications`.
3. **Batch Apply + Autopilot Overlap:** If the user triggers Batch Apply while 8:00 PM Autopilot is mid-cycle, both run independently; `claim_specific_job()` ensures neither submits a duplicate for the same Naukri `job_id`.
4. **Offline Simulation Output (Verified on `Prod` `8423f9c`):**
   - `LIVE_UNAPPLIED_IDS`: `['1000000002', '1000000004', '1000000005', '1000000006', '1000000008']` (`SKIPPED: 2`)
   - `DRY_UNAPPLIED_IDS`: `['1000000004', '1000000005', '1000000006', '1000000008']` (`SKIPPED: 3`)
   - `25 days ago` → `age_days=25` (`eligible_20d=False`).

---

## 4. Known Limitations & Optional Future Improvements (No Changes Made)

1. **No `sort=date` / `jobAge` in Naukri Search URLs (`search_preferences.py:25`):** Naukri's default sort order (often Relevance) combined with `max_pages=2` means high-volume queries can leave newer jobs on page 3+ unscraped.
2. **Shared `max_results=80` Budget Across Multiple Feeds (`naukri_scraper.py:228, 294`):** Earlier `(keyword, location)` pairs can exhaust the 80-card cap before later pairs are visited.
3. **Excess Unapplied Jobs Are Not Pre-Enqueued (`naukri_scraper.py:356`):** Only `unapplied_jobs[:max_jobs_to_apply]` (`5` per cycle) are enqueued/applied per cycle; remaining eligible jobs rely on re-discovery in later hourly cycles.
4. **Optional Future Enhancements (Only if Needed Later):** Append Naukri's freshness/date-sort query parameter (`?sort=date` / `jobAge`) and distribute `max_results` per `(keyword, location)` feed rather than globally.
