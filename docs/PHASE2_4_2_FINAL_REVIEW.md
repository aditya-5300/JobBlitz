# Phase 2.4.2 Final Release Review — Dashboard Accuracy & Mode Safety

- **Branch:** `feat/dashboard-accuracy-fixes` (based on `Prod` `2e435c3`; `Prod` and `main` preserved untouched)
- **Reference:** `docs/PHASE2_4_2_COMPLETION_REPORT.md`
- **Verdict:** **GO — Approve Commit & Push of `feat/dashboard-accuracy-fixes`**

---

## 1. Verification Results

| Check | Result |
| :--- | :--- |
| `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` | **Passed** (exit `0`) |
| `git diff --check` | **Passed** (exit `0`) |
| Secret Scan on Diff | **`Secret hits: 0`** |
| `.\.venv\Scripts\python.exe tests/run_all_verifications.py` | **Ran 86 tests in 81.387s — OK (`OVERALL: ALL TESTS PASSED`)** |

---

## 2. Verified Requirements & Evidence

1. **Dynamic Timeframe Labels & `30d` Ledger Filter (`src/api/templates/index.html`):**
   - `syncScrapeTimeframeLabels()` updates `#scrape-panel-desc`, `#scrape-timeframe-pill`, and `#scrape-launch-btn-text` from `#scrape-max-age` (defaulting to `30d`).
   - `#ledger-filter-timeframe` includes `<option value="30d">Last 30 Days</option>` and `applyLedgerFilters()` filters `timeframeFilter === '30d' && diffHours > (30 * 24)`.

2. **Confirmed-Live, Already-Applied, Dry-Run Verified/Total & Uncertain Counters (`src/core/db/store.py`, `src/api/templates/index.html`):**
   - `get_queue_summary()` excludes `path == "already_applied"` from `confirmed_live` and reports `already_applied` separately, without weakening `_is_confirmed_live_record()` or `_is_blocking_app_record()` deduplication protection.
   - `dry_run_verified` and total `dry_run` are both returned and displayed clearly (`Dry-Run Verified` + `(N total)`).
   - `uncertain` counts `bool(r.uncertain) or (r.status or "").strip().lower() == "uncertain"`, matching UI `classifyLedgerJob()`.

3. **Per-Scan Discovery Cap Telemetry (`src/automation/naukri_scraper.py`, `src/core/db/store.py`):**
   - `scrape_recent_jobs()` reports `discovered = len(scraped_jobs)` (capped at `max_results=1000`) separately from `raw_cards_inspected`, `unique_inspected`, `eligible`, `enqueued`, and `workflow`.

4. **Save & Re-Apply Now / Retry Failed Mode Safety & Readiness Text (`src/api/templates/index.html`, `src/api/main.py`, `src/automation/pending_questions_manager.py`):**
   - UI `resolvePendingQuestion()` and `retryFailedApplications()` pass explicit `dry_run: isDryRun` matching `#scrape-exec-mode` (`!== 'submit'`).
   - `ResolveQuestionRequest` (`dry_run: bool = True`) and `POST /api/jobs/retry-failed` (`dry_run = True` when omitted) enforce safe Dry-Run defaults.
   - Both workflows acquire job-level leases via `claim_specific_job()` and execute inside `run_with_lease_heartbeat()`.
   - `#hero-stat-pending-sub` updates dynamically (`"Needs review (N blocked)"` when paused > 0 vs `"100% Ready (Zero blocked)"` when 0).

5. **Regression Coverage:**
   - `test_10_phase242_telemetry_counter_alignment_and_protection` and `test_11_phase242_ui_labels_action_center_and_discovery_cap` in `tests/test_phase2_4_regressions.py` verify SQLite telemetry counts, deduplication protection for `already_applied`, discovery cap stats, and UI mode wiring alongside the existing `84` tests (`86` total).
