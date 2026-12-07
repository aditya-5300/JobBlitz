# Phase 2.4.2 Completion Report — Dashboard Accuracy, Counter Alignment & Action Center Mode Safety

- **Branch:** `feat/dashboard-accuracy-fixes` (branched from `Prod` `2e435c3`; `Prod` and `main` preserved untouched)
- **Scope:** Operational UI/telemetry accuracy and execution-mode safety fixes (`REL-02` secondary portals, Autonomous Screening Intelligence, RAG, and LLM activation remain **ON HOLD**).
- **Verdict:** **GO** (All 86 verification tests pass; ready for review before commit/merge)

---

## 1. Confirmed Defects & Implemented Fixes

1. **Outdated Static `20d` Labels & Missing `30d` Ledger Filter (`src/api/templates/index.html`)**
   - Replaced static `20 days` / `<= 20d` description, pill, and button labels with dynamic `syncScrapeTimeframeLabels()` bound to `#scrape-max-age` (defaulting to `30d`).
   - Added `<option value="30d">Last 30 Days</option>` and `timeframeFilter === '30d'` filtering to `#ledger-filter-timeframe` while keeping `20d`, `7d`, `today`, and `all`.

2. **Confirmed Live (`129 vs 180`), Dry-Run (`49 vs 62`), and Uncertain (`4 vs 2`) Telemetry Alignment (`src/core/db/store.py`, `src/api/templates/index.html`)**
   - Updated `get_queue_summary()` to exclude `path == "already_applied"` from `confirmed_live` (reporting `already_applied` separately) without weakening `_is_confirmed_live_record()` or `_is_blocking_app_record()` deduplication protection.
   - Added `dry_run_verified` alongside total `dry_run` in `get_queue_summary()` and updated the telemetry bar label to `Dry-Run Verified` with total shown in parentheses (`(N total)`).
   - Fixed `uncertain` counting in `get_queue_summary()` to match `bool(r.uncertain) or status == "uncertain"` (and excluded uncertain rows from `failed`).

3. **Discovery Counter Clarity (`discovered=2026` vs `MAX_DISCOVERED_JOBS=1000`) (`src/automation/naukri_scraper.py`, `src/core/db/store.py`)**
   - `scrape_recent_jobs()` previously reported `max(total_cards_seen, len(scraped_jobs))` as `"discovered"`. Updated `discovery_state` to report `discovered = len(scraped_jobs)` (qualified unique discoveries `<= max_results`, capped at `1000`) alongside `raw_cards_inspected`, `unique_inspected`, `eligible`, `enqueued`, and `workflow`.

4. **Action Center Execution Mode Safety & Readiness Text (`src/api/templates/index.html`, `src/api/main.py`)**
   - Updated `retryFailedApplications()` and `resolvePendingQuestion()` to read `#scrape-exec-mode` (`!== 'submit'`) and send explicit `dry_run: isDryRun`, and changed `retry_failed_applications()` default fallback from `False` to `True` when `req.dry_run` is omitted.
   - Added `id="hero-stat-pending-sub"` so `1 Paused` displays `"Needs review (1 blocked)"` instead of `"100% Ready (Zero blocked)"`.

---

## 2. Verification Results

- `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` — **Passed** (exit `0`)
- `git diff --check` — **Passed** (exit `0`)
- `.\.venv\Scripts\python.exe tests/run_all_verifications.py` — **Ran 86 tests in 87.095s — OK (`OVERALL: ALL TESTS PASSED`)**
  - Includes new regressions `test_10_phase242_telemetry_counter_alignment_and_protection` and `test_11_phase242_ui_labels_action_center_and_discovery_cap` in `tests/test_phase2_4_regressions.py`.

## 3. Changed Files
- `src/api/templates/index.html`
- `src/core/db/store.py`
- `src/automation/naukri_scraper.py`
- `src/api/main.py`
- `tests/test_phase2_4_regressions.py`
- `docs/PHASE2_4_2_COMPLETION_REPORT.md`
