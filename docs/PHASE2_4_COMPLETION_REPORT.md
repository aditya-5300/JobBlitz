# Phase 2.4 Completion Report — Job Discovery, Adaptive Pagination, Fair Round-Robin & Persistent Backlog

- **Branch:** `feat/job-discovery-and-backlog` (branched from `Prod` `8423f9c`)
- **Scope:** Naukri discovery, backlog persistence, scheduler overlap safety, and dashboard telemetry (`REL-02` secondary portals, Autonomous Screening Intelligence, RAG, and LLM activation remain **ON HOLD**).
- **Status:** Implemented and verified locally; ready for review before commit/merge.

---

## Summary of Implemented Changes

1. **Configurable Limits & Existing User Safety (`config/settings.py`, `src/api/main.py`)**
   - Updated defaults in `Settings`: `MAX_JOB_AGE_DAYS = 30`, `APPLY_LIMIT = 100`, `CRON_INTERVAL_SECONDS = 3600`, `MAX_PAGES_PER_FEED = 50`, `MAX_DISCOVERED_JOBS = 1000`, `MAX_QUEUE_BACKLOG = 1000` (configurable expansion up to `MAX_QUEUE_BACKLOG_LIMIT = 5000`), and `CRON_DRY_RUN = True`.
   - Updated `load_user_settings()` so saved user preferences are preserved and existing live automation users (`CRON_DRY_RUN: False` without an explicit `APPLY_LIMIT`) keep `APPLY_LIMIT = 5` rather than being silently bumped to `100`.
   - Updated `ScrapeAndApplyRequest` (`limit: 1..100`, `max_age_days: 1..30`) and `/api/settings/worker` (`GET`/`POST`) validation for all new limits.

2. **Naukri Search Filters, Adaptive Pagination & Fair Round-Robin (`src/core/search_preferences.py`, `src/automation/naukri_scraper.py`)**
   - Added `apply_naukri_search_filters()` (`?sort=date&jobAge=<1..30>`) while preserving `-<page>` before query parameters in `_build_paginated_url()`.
   - Added `parse_job_age_days_with_meta()` to distinguish confirmed relative dates (`0d..30d`, `yesterday`, `30+`, `1 month`) from `date_unknown=True` listings.
   - Rewrote `NaukriJobScraper.scrape_recent_jobs()` to rotate fairly across all configured feeds one page per round starting from `start_feed_index`, up to `50` pages/feed and `1000` unique jobs per scan.
   - Added safe stop conditions: empty pages, repeated page signatures, `2` consecutive stale pages exceeding `max_age_days` (handling non-chronological promoted cards), HTTP 429 exponential backoff, and immediate safe stop on CAPTCHA/login-wall blocks (`_detect_page_block`).

3. **Persistent SQLite Backlog, Priority Buckets & Anti-Starvation (`src/core/db/store.py`, `src/automation/naukri_scraper.py`)**
   - Added `compute_discovery_priority()` buckets: `0d=100`, `1-3d=80`, `4-7d=60`, `8-14d=40`, `15-30d=20`, `date_unknown=10`.
   - Added `_effective_queue_priority()` anti-starvation aging (`+5` every 6h waiting in queue, capped at `+80`) in `claim_next_job()`.
   - Added `MAX_QUEUE_BACKLOG` saturation handling in `enqueue_job()` (displacing lowest-priority stale backlog entries when higher-priority jobs arrive, or returning `queue_backlog_saturated` without silent loss).
   - Added `expire_stale_queued_jobs()`, `get_queue_summary()`, `load_discovery_state()`, and `save_discovery_state()`.
   - Updated `run_autonomous_apply_cycle()` to persist all eligible unapplied jobs into `job_queue`, save feed cursor/discovery telemetry, revalidate backlog candidates against excluded companies/age, and apply up to `max_jobs_to_apply` via `execute_leased_apply_cycle()`.

4. **Scheduler Overlap Guard & Dashboard Telemetry (`src/automation/hourly_apply_cron.py`, `src/api/main.py`, `src/api/templates/index.html`)**
   - Added `_cycle_in_progress` same-scheduler overlap guard in `HourlyApplyCron.run_single_cycle()` (`status: "skipped_overlap"`) while keeping Batch Apply and 1-Hour Autopilot independent and concurrent.
   - Extended `/api/queue/status` with `"summary": get_queue_summary(uid)`.
   - Added Batch Apply options up to `30d` and `100` jobs, Autopilot Settings fields for `MAX_PAGES_PER_FEED`, `MAX_DISCOVERED_JOBS`, and `MAX_QUEUE_BACKLOG`, and the Discovery & Backlog Telemetry Bar (`Discovered`, `Eligible`, `Queued`, `Processing`, `Expired`, `Confirmed Live`, `Dry-Run`, `Failed`, `Uncertain`).

---

## Verification Results

- `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` — **Exited 0**
- `.\.venv\Scripts\python.exe -m unittest tests.test_phase2_4_regressions -v` — **Ran 5 tests in 0.327s — OK**
- `.\.venv\Scripts\python.exe tests/run_all_verifications.py` — **Ran 75 tests in 65.154s — OK (`OVERALL: ALL TESTS PASSED`)**
- `git diff --check` — **Passed cleanly (exit 0)**
