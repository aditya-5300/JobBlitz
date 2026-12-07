# JobBlitz Naukri Job Discovery Improvement Plan (Read-Only)

**Branch:** `Prod` (`8423f9c`)
**Date:** 2026-12-07
**Baseline:** `docs/JOB_DISCOVERY_BEHAVIOUR_ANALYSIS.md`
**Mode:** Read-only architectural & implementation plan (no code or configuration modified).

---

## 1. Goals & Preserved Invariants

Address the three discovery limitations identified in `docs/JOB_DISCOVERY_BEHAVIOUR_ANALYSIS.md` while strictly preserving:
- Existing `max_age_days` (`20d` default / `14d` / `7d`), user `preferences` (`keywords`, `target_locations`, `excluded_companies`), and `APPLY_LIMIT` (`5` default / configurable).
- Independent concurrent execution of **Batch Apply** and **1-Hour Autopilot**, canonical Naukri IDs, `uq_job_queue_active_user_job` uniqueness, lease heartbeat (`run_with_lease_heartbeat`), dry-run→live separation, and `uncertain` submission protection.
- All ON HOLD features (`REL-02` secondary portals, Autonomous Screening Intelligence, RAG, LLM activation).

---

## 2. Solutions for the Three Core Limitations

### A. Limitation 1: Fixed `max_pages=2` & Missing Date Sorting
- **Naukri Date Sorting Evaluation:**
  - Naukri search URLs (`https://www.naukri.com/<keyword>-jobs-in-<location>`) support `?sort=date` (sort by freshness) and `jobAge` (e.g., `jobAge=20` or `jobAge=1` for 24h) query parameters, plus `-<page>` path pagination via `_build_paginated_url()` (`naukri_scraper.py:134-141`).
  - **Risk:** Naukri's frontend occasionally ignores or overrides `?sort=date` with promoted/sponsored cards at the top of page 1, or changes query parameter behavior.
  - **Recommended Design:**
    1. Append `sort=date` (and optional `jobAge={max_age_days}`) in `search_preferences.py:naukri_urls()` as a non-breaking query hint (preserving `-<page>` before `?query` in `_build_paginated_url()`).
    2. **Adaptive Pagination (up to a safe cap `MAX_PAGES_PER_FEED = 5`):** Stop paging a feed early only when **all** cards on the current page exceed `max_age_days` (ignoring pinned/promoted outliers only if `consecutive_old >= 10`) OR no cards are returned OR `per_feed_cap` is reached — instead of stopping blindly at page 2.

### B. Limitation 2: Shared `max_results=80` Across `(keyword, location)` Pairs
- **Problem:** Currently `scrape_recent_jobs()` (`naukri_scraper.py:228, 294`) uses a single global `len(scraped_jobs) < 80` check, so Pair 1 (`"GenAI"` × `"Pune"`) can consume all 80 slots and starve Pair 2 (`"LLM"` × `"Dubai"`).
- **Recommended Design (Fair Per-Feed Quota + Round-Robin):**
  - Replace the global `max_results=80` early exit with a **per-feed quota** (e.g., `per_feed_limit = max(15, max_results // max(1, len(urls_to_scrape)))`, with a hard total safety cap such as `max_total_scraped = 150`).
  - Interleave or rotate feed order across cycles (round-robin or sorted by least-recently-scraped) so every configured `(keyword, location)` combination gets fair discovery coverage even when total volume is high.

### C. Limitation 3: Eligible Jobs Beyond `APPLY_LIMIT=5` Not Persisted
- **Problem:** Currently `naukri_scraper.py:356` slices `apply_queue = unapplied_jobs[:max_jobs_to_apply]` and discards the rest until the next hourly re-scrape.
- **Recommended Design (Persistent SQLite Backlog + Anti-Starvation Prioritization):**
  1. **Persist All Eligible Unapplied Jobs:** After `filter_unapplied_jobs()`, enqueue **all** newly discovered eligible jobs into `job_queue` via `enqueue_job(..., dry_run=dry_run)` up to a per-user active queue cap (e.g., `MAX_ACTIVE_QUEUE_SIZE = 200` `queued` items to bound DB growth).
  2. **Claim From Persistent Backlog:** Instead of applying only to the current slice, claim up to `max_jobs_to_apply` items using `claim_next_job(uid, worker_id, portal="naukri")` so jobs discovered at 7:00 PM (beyond the first 5) are applied in 8:00 PM / 9:00 PM cycles even if they later fall off page 2 of live search!
  3. **Newest-First Without Starving Older Eligible Jobs:**
     - Compute initial queue `priority` from freshness: `age_days == 0` → `priority = 20`, `1–3d` → `10`, `4–7d` → `5`, `8–20d` → `1` (plus `+10` boost for `batch_apply` if desired).
     - **Anti-Starvation Aging:** In `claim_next_job()` (`src/core/db/store.py:482-515`), add a small age boost based on `created_at` wait time (or reserve 1 out of every `APPLY_LIMIT` slots for the oldest `queued` item), ensuring older eligible jobs (`10d`–`19d`) are never permanently starved by hourly `0d` arrivals.
  4. **Listing Expiry & Stale Queue Cleanup:**
     - If a queued job expires before being claimed (`"Could not identify an active Apply button"` or `age_days > max_age_days` payload), mark it `completed`/`expired` (not retried) and clean up stale `queued` items older than `max_age_days` (e.g., `expire_stale_queued_jobs(uid, max_age_days)`).

---

## 3. Date Parsing & IST Today vs Rolling Job Age

- **Date Parsing Verification (`naukri_scraper.py:107-122`):**
  - `"Just now"`, `"Today"`, `"Few hours ago"`, `"19 hours ago"` → `0` days.
  - `"1 day ago"`..`"20 days ago"` → `1`..`20` days.
  - `"1 week ago"` → `7` days; `"30+ days ago"` / `"1 month ago"` → `30` days.
  - **Gap to harden:** Unrecognized non-numeric strings (e.g., `"Hot Job"`, `"Featured"`) currently fall back to `0` (`age_days=0`), which could give undated/promoted cards top `0d` priority. Recommend tagging `date_unknown: True` when no known time token/digit matches so undated cards receive lower priority (`priority = 0`) than verified `0d` jobs.
- **Current-Day IST Coverage vs Rolling Job Age:**
  - **Current-Day IST (`00:00 IST`–`23:59 IST`):** At 7:00 PM IST, any job posted since 12:00 AM IST is `0`–`19` hours old (`age_days = 0`), so rolling `age_days <= max_age_days` (`20d`) already covers **100% of current-day IST postings** plus prior unapplied days without a midnight cliff.
  - Keep `updateLiveAppliedTodayCounter()` (`index.html:2932-2946`) on `Asia/Kolkata` calendar day for reporting `Today: N`, while keeping scraper eligibility on rolling `age_days <= max_age_days`.

---

## 4. Planned File-Level Changes (Future Implementation)

| File | Planned Change |
|---|---|
| `src/core/search_preferences.py` | Add `sort=date` (and optional `jobAge`) query param to `naukri_urls()`. |
| `src/automation/naukri_scraper.py` | Replace fixed `max_pages=2` / global `max_results=80` with adaptive pagination (`max_pages <= 5`) + per-feed fair quota; tag `date_unknown`; enqueue all eligible unapplied jobs into SQLite backlog and claim up to `max_jobs_to_apply` via `claim_next_job()`. |
| `src/core/db/store.py` | Add `MAX_ACTIVE_QUEUE_SIZE` guard in `enqueue_job()`, freshness + anti-starvation ordering in `claim_next_job()`, and `expire_stale_queued_jobs()`. |
| `config/settings.py` | Add optional non-sensitive defaults `MAX_PAGES_PER_FEED = 5`, `MAX_QUEUE_BACKLOG = 200` (overridable per user if needed). |
| `tests/test_phase2_1_regressions.py` | Add regression tests for adaptive pagination, fair multi-feed quota, backlog persistence across cycles, newest-first + anti-starvation, queue cap/expiry, and concurrent Batch/Autopilot claims from the shared backlog. |

---

## 5. Practical 7:00 PM IST Example (After Plan)

1. User has 2 pairs (`"GenAI" × "Pune"`, `"LLM" × "Dubai"`) and starts JobBlitz at **7:00 PM IST** (`limit=5`, `max_age_days=20`).
2. `scrape_recent_jobs()` scrapes both feeds fairly (e.g., up to 40–75 cards per feed across up to 5 date-sorted pages), discovering **18 eligible unapplied jobs** (posted at 12:15 AM, 10 AM, 4 PM, and 1–12 days ago).
3. All **18** are persisted in SQLite `job_queue` (`priority=20` for `0d`, `10` for `1–3d`, etc.).
4. The 7:00 PM cycle claims and applies to the top **5** (newest first).
5. At **8:00 PM IST**, Autopilot discovers 2 new 7:30 PM jobs (enqueued at `priority=20`), skips the 5 already applied, and claims the next **5** from the persistent backlog (4 fresh + 1 aged older item via anti-starvation), **even if** the older jobs dropped off Naukri's page 2.
6. If the user triggers **Batch Apply** at 8:05 PM while Autopilot is running, `claim_next_job()` / `claim_specific_job()` ensures zero duplicate submissions.

---

## 6. Risks, Acceptance Criteria & Regression Tests

- **Risks:**
  1. Scraping up to 5 pages per feed increases page-load time (~4s/page) and Naukri rate-limit exposure → mitigate with `max_pages=5` hard cap, early stop on aged-out pages, and existing `BrowserFactory` semaphore.
  2. Queue backlog growth if user runs Dry-Run repeatedly without applying → mitigate with `MAX_ACTIVE_QUEUE_SIZE=200` and `expire_stale_queued_jobs()`.
  3. Naukri ignoring `?sort=date` on certain queries → adaptive pagination checks card ages directly rather than assuming strict monotonic ordering on page 1.
- **Acceptance Criteria:**
  1. Multi-feed scrape returns jobs from **all** configured `(keyword, location)` pairs even when Feed 1 has > 80 results.
  2. Eligible jobs beyond `APPLY_LIMIT` persist in `job_queue` (`status='queued'`) and are claimed in subsequent cycles without re-appearing as duplicates.
  3. New `0d` jobs are prioritized ahead of `10d` jobs, while aged `queued` jobs still advance via anti-starvation.
  4. Concurrent Batch Apply + Autopilot claim distinct jobs from the shared backlog with 0 duplicate submissions and 0 `uncertain` auto-retries.
- **Required Regression Tests:**
  - Adaptive pagination stops at `max_pages` or aged-out boundary.
  - Fair per-feed quota prevents Feed 1 from starving Feed 2.
  - Persistent backlog: 12 discovered jobs with `limit=5` → Cycle 1 applies 5, Cycle 2 claims next 5 from SQLite even with empty mock scrape.
  - Priority + anti-starvation ordering, `MAX_ACTIVE_QUEUE_SIZE` cap, `expire_stale_queued_jobs()`, and unknown-date priority handling.

---

## Implementation Status (Phase 2.4)

- **Branch:** `feat/job-discovery-and-backlog`
- **Status:** Implemented across `config/settings.py`, `src/core/search_preferences.py`, `src/core/db/store.py`, `src/automation/naukri_scraper.py`, `src/automation/hourly_apply_cron.py`, `src/api/main.py`, `src/api/templates/index.html`, and `tests/test_phase2_4_regressions.py`.
- **Verification Summary:** See [PHASE2_4_COMPLETION_REPORT.md](file:///D:/JobBlitz/docs/PHASE2_4_COMPLETION_REPORT.md) (5 new Phase 2.4 tests + all 75 existing verification tests passed).
