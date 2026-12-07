# Phase 2.4 Final Release Review

- **Branch:** `feat/job-discovery-and-backlog` (based on `Prod` `8423f9c`; `Prod` and `main` untouched)
- **Reference Docs:** `docs/PHASE2_4_CODE_REVIEW.md`, `docs/PHASE2_4_1_COMPLETION_REPORT.md`
- **Scope:** Independent read-only release audit of Phase 2.4 / 2.4.1 (Naukri-only scope; `REL-02` secondary portals, Autonomous Screening Intelligence, RAG, and LLM activation remain **ON HOLD**).
- **Final Verdict:** **GO — Approve Release / Merge to `Prod`** (no release blockers remain)

---

## 1. Independent Verification Results

| Check | Command | Observed Result |
| :--- | :--- | :--- |
| Bytecode & Syntax | `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` | **Passed** (exit `0`) |
| Diff Hygiene | `git diff --check` | **Passed** (exit `0`) |
| Combined Acceptance Suite | `.\.venv\Scripts\python.exe tests/run_all_verifications.py` | **Passed** (`Ran 84 tests in 66.298s — OK`, `OVERALL: ALL TESTS PASSED`) |

---

## 2. Verification of Phase 2.4.1 Defect Resolutions

1. **`HIGH-01` (Dry-Run / Live Queue Isolation & Authorized Transitions) — Verified Closed**
   - `src/core/db/store.py` (`_enqueue_one_in_session`, `claim_specific_job`): Dry-run scans preserve live (`dry_run=False`) queued items (`live_queued_preserved` / `claim_specific_job` returning `None`). Live enqueues do not silently promote dry-run queued items unless `allow_live_promotion=True` is explicitly provided by an authorized Live Mode path, while active leases (`status="leased"`) and `uncertain` / confirmed-live blocking checks remain intact.
   - `src/automation/naukri_scraper.py` (`run_autonomous_apply_cycle`): Filters `queued_rows` strictly by `bool(payload["dry_run"]) == bool(dry_run)`.

2. **`HIGH-02` (Full Pre-Apply Revalidation & Listing-Expiry Detection) — Verified Closed**
   - `src/automation/naukri_scraper.py` (`_revalidate_candidate`): Every queued backlog item is revalidated before `apply_queue[:max_jobs_to_apply]` slicing against SQLite `ledger` (`filter_unapplied_jobs`), `excluded_companies`, current `keywords` (`user_keywords()`), `target_locations`/`experience` (`_is_job_relevant()`), and elapsed posting age (preserving `date_unknown` safety). Invalidated items are updated atomically via `mark_queue_items_status()` (`skipped` or `expired`).
   - `src/automation/naukri_apply_engine.py` & `src/automation/apply_cycle_helper.py`: Closed/expired Naukri job pages are detected only after `dom_health` passes (never classifying login walls, CAPTCHAs, or network errors as `expired`) and complete leases as `status="expired"`.

3. **`MEDIUM-01` (Transactional `discovery_state` Preservation & Pagination Recovery) — Verified Closed**
   - `src/core/db/store.py` (`save_cron_state` / `save_discovery_state`): Serialized via SQLite `BEGIN IMMEDIATE`, preserving `discovery_state` (`feed_cursor`, `feed_pages`, `discovered`, `eligible`, `last_scan_at`) across Autopilot history writes and concurrent Batch Apply / Autopilot updates.
   - `src/automation/naukri_scraper.py` (`scrape_recent_jobs`): Scans page `1` first on every feed so newly posted `0d` jobs are never missed, then jumps to persisted `feed_pages` to resume deeper pagination cleanly.

4. **`MEDIUM-02` (Deferred Capacity State, Bulk Enqueue & Combined Suite Coverage) — Verified Closed**
   - `src/core/db/store.py` (`enqueue_jobs_bulk`, `enqueue_job`, `requeue_deferred_jobs`, `get_queue_summary`): Displaced and overflow items are saved as `status="deferred"` (never `expired`) and reconsidered when slots open; capacity uses indexed `COUNT(*)` + `LIMIT 1`.
   - `tests/test_phase2_sqlite_queue.py`: Imports `Phase24DiscoveryAndBacklogTests` cleanly with zero duplicate test execution (`84` total tests in `run_all_verifications.py`).

5. **Limits, Saved Preferences, Scheduler Cadence, Telemetry & Hold Constraints — Verified**
   - Confirmed limits: `30` days max job age, `100` attempts/cycle, `50` pages/feed, `1000` discovered jobs/scan, `1000–5000` backlog, `3600s` (60-minute) Autopilot, and `CRON_DRY_RUN=True`.
   - Saved user preferences remain protected (`load_user_settings()` keeps existing live users without explicit `APPLY_LIMIT` at `5`).
   - `HourlyApplyCron._compute_next_run_after_cycle()` preserves 60-minute cadence, skips missed ticks on >60m overruns without catch-up bursts, prevents same-scheduler overlap, and honors restart cooldowns.
   - Dashboard Telemetry Bar (`Discovered`, `Eligible`, `Queued`, `Deferred`, `Processing`, `Expired`, `Confirmed Live`, `Dry-Run`, `Failed`, `Uncertain`) and IST Today / Action Center flows remain user-isolated and accurate.

---

## 3. Isolated 1,000-Job / 100-Claim Benchmark & Claim Regression Analysis

| Metric | Phase 2.4 | Phase 2.4.1 (Final) | Observation |
| :--- | :--- | :--- | :--- |
| `1,000` enqueues (`max_queue_backlog=1000`) | `9.024s` | **`1.482s`** | **~6.1x faster** via single-txn `enqueue_jobs_bulk()` |
| `50` saturated higher-priority enqueues | `0.757s` | **`0.169s`** | **~4.5x faster**, `50` moved to `deferred` (`0` `expired`) |
| `100` `claim_next_job()` calls | `1.793s` | **`3.360s`** (`3.221s` profiled) | Explained below (non-blocking) |

### Root Cause of `claim_next_job()` Latency (`1.793s` → `3.360s`)
`cProfile` on the `100` `claim_next_job()` calls shows `3.195s` inside `claim_next_job`, of which **`2.328s` (`72%`)** is SQLAlchemy `result.all()` hydrating **`95,050` full `JobQueueItem` ORM instances** (and calling `json.loads()` **`95,050` times = `0.544s`** on `payload_json`) because `claim_next_job()` loads every queued row (~950 rows/call) into Python to evaluate `_effective_queue_priority()`.
- The Phase 2.4 benchmark passed `payload=None` (`{}` empty JSON) into `enqueue_job()`, whereas the Phase 2.4.1 benchmark populated realistic non-empty `payload_json` dicts in `enqueue_jobs_bulk()`, doubling per-row JSON deserialization + ORM hydration cost.
- At **`~32–34ms` per claim** (`~3.3s` total for 100 claims vs. multi-minute browser automation), this is a **non-blocking performance characteristic** and does not warrant delaying release.

---

## 4. Confirmed Defects / Remaining Non-Blocking Risks
- **Blockers:** **None.**
- **Non-blocking operational notes:**
  1. `deferred` rows are bounded against re-entering `"queued"` (`<= MAX_QUEUE_BACKLOG`) and reconsidered via `requeue_deferred_jobs()`, though `expire_stale_queued_jobs()` targets `"queued"` rows rather than pruning old `"deferred"` rows.
  2. Live Naukri DOM selectors, anti-bot throttling, and network flakiness remain external runtime factors (mitigated by bounded retries, backoff, and safe CAPTCHA/login-wall stops).

---

## 5. Recommendation
**GO — Approve Phase 2.4 / 2.4.1 for merge into `Prod`** (`8423f9c`) without additional development, followed by a supervised dry-run and single-submit live sanity check on Naukri.
