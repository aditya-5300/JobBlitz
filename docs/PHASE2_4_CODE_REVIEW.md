# Phase 2.4 Code Review — Job Discovery, Adaptive Pagination & Persistent Backlog

- **Branch Reviewed:** `feat/job-discovery-and-backlog` (based on `Prod` `8423f9c`)
- **Reference Docs:** `docs/PHASE2_4_COMPLETION_REPORT.md`, `docs/JOB_DISCOVERY_IMPROVEMENT_PLAN.md`
- **Scope:** Read-only code, test, performance, and safety audit (Naukri-only scope; `REL-02` secondary portals, Autonomous Screening Intelligence, RAG, and LLM activation remain **ON HOLD**).
- **Verdict:** **NO-GO** (4 confirmed High/Medium defects must be resolved before merging into `Prod`)

---

## 1. Verification Command Results

| Check | Command | Result |
| :--- | :--- | :--- |
| Syntax & Bytecode | `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` | **Passed** (exit `0`) |
| Phase 2.4 Unit Suite | `.\.venv\Scripts\python.exe -m unittest tests.test_phase2_4_regressions -v` | **Passed** (`Ran 5 tests in 0.340s — OK`) |
| Offline Acceptance Suite | `.\.venv\Scripts\python.exe tests/run_all_verifications.py` | **Passed** (`Ran 75 tests in 65.433s — OK`, `OVERALL: ALL TESTS PASSED`) |
| Diff Hygiene | `git diff --check` | **Passed** (exit `0`) |

### Offline High-Volume Benchmark (Isolated Temp Store)
Simulated `1,000` enqueues (`max_queue_backlog=1000`), `50` saturated higher-priority enqueues, and `100` priority-ranked claims:
- `1000` individual `enqueue_job()` calls: **`9.024s`**
- `50` saturated enqueues (`50` displaced): **`0.757s`**
- `100` `claim_next_job()` calls: **`1.793s`**
- Resulting summary: `queued=900, processing=100, expired=50`

---

## 2. Confirmed Defects

### [HIGH-01] Dry-Run and Live Queue Mode Mixing in `job_queue` and `run_autonomous_apply_cycle`
- **Files / Lines:**
  - `src/core/db/store.py` lines `460–470` (`enqueue_job`)
  - `src/automation/naukri_scraper.py` lines `605–641` (`run_autonomous_apply_cycle`)
- **Details:**
  - `enqueue_job()` checks `active_q` (`JobQueueItem.status.in_(("queued", "leased"))`) without checking `dry_run`, backed by a single-row partial unique index `uq_job_queue_active_user_job` on `(user_id, job_id)`.
  - In `run_autonomous_apply_cycle()`, `queued_rows = list_queue_items(uid, statuses=("queued",))` does **not** filter by `dry_run`.
- **Reproduction:**
  1. Run a dry-run scan (`dry_run=True`) that queues 200 jobs (`payload_json["dry_run"] = True`).
  2. Switch to live mode (`dry_run=False`) and run Batch Apply: `enqueue_job(..., dry_run=False)` hits `already_queued_or_leased` and leaves `payload_json["dry_run"] = True` in `job_queue`. Conversely, a subsequent dry-run cycle (`dry_run=True`) pulls `dry_run=False` queued items and consumes them as dry-run.
- **Recommended Fix:** Filter `queued_rows` by `bool((qrow.get("payload") or {}).get("dry_run", True)) == bool(dry_run)` in `run_autonomous_apply_cycle()`, and allow `enqueue_job(..., dry_run=False)` to promote a `"queued"` dry-run item's `payload_json["dry_run"]` to `False` (or separate queue mode cleanly).

### [HIGH-02] Incomplete Pre-Apply Revalidation of Queued Backlog Items & Missing Listing-Expiry Detection
- **Files / Lines:**
  - `src/automation/naukri_scraper.py` lines `626–641`
  - `src/automation/naukri_apply_engine.py` (no closed/expired job-listing detection)
- **Details:**
  - Queued backlog items loaded from `list_queue_items()` are only checked against `excluded_companies`. They are **not** revalidated against:
    1. Current user profile preferences (`target_locations`, `experience`, `keywords` via `_is_job_relevant`).
    2. Current SQLite `ledger` state (`filter_unapplied_jobs` is only run on `scraped_jobs`, not on existing `queued_rows` — stale items that became `applied` or `uncertain` elsewhere consume `apply_queue[:max_jobs_to_apply]` slots before `claim_specific_job` rejects them).
    3. Elapsed posting age (if `apply_queue` reuses older queued rows without calling `expire_stale_queued_jobs` per-mode) or excluded items remaining `"queued"` forever instead of being marked `"skipped"`/`"expired"`.
  - `NaukriAutoApplyEngine.apply_to_job()` does not detect expired/closed Naukri job pages (`"job you are looking for is expired"`, `"no longer accepting"`), treating closed listings as `"failed"` instead of `"expired"`.
- **Recommended Fix:** Run full preference (`_is_job_relevant` + keyword/location match), age, and `ledger` revalidation over `queued_rows` before slicing `apply_queue[:max_jobs_to_apply]`; mark invalidated queued items `"expired"`/`"skipped"` in `job_queue`; and detect closed/expired Naukri job pages in `naukri_apply_engine.py`.

### [MEDIUM-01] `HourlyApplyCron._save_history()` Overwrites Persisted `discovery_state` (`feed_cursor` & Telemetry)
- **Files / Lines:**
  - `src/automation/hourly_apply_cron.py` lines `192–207`, `285–286`
  - `src/core/db/store.py` lines `1015–1035`, `1091–1101`
- **Details:**
  - `run_autonomous_apply_cycle()` persists `feed_cursor`, `discovered`, `eligible`, and `deferred_discovery` inside `CronStateRecord.latest_summary_json["discovery_state"]` via `save_discovery_state()`.
  - Immediately afterward, `HourlyApplyCron._cron_loop()` calls `self._save_history(summary)`, which calls `save_cron_state()` and assigns `rec.latest_summary_json = state["latest_summary"]` (`summary`), **erasing `"discovery_state"`** on every Autopilot cycle, start, and stop.
- **Recommended Fix:** In `save_cron_state()`, preserve any existing `rec.latest_summary_json.get("discovery_state")` when updating `latest_summary_json` (or store `discovery_state` in a dedicated field/preserved key).

### [MEDIUM-02] Saturation Displacement Mislabels Valid Jobs as `"expired"` & `run_all_verifications.py` Omits Phase 2.4 Tests
- **Files / Lines:**
  - `src/core/db/store.py` lines `472–491` (`enqueue_job`)
  - `tests/test_phase2_sqlite_queue.py` line `246` vs `tests/test_phase2_1_regressions.py` line `869`
- **Details:**
  1. When `len(queued_items) >= backlog_cap`, `enqueue_job()` marks the displaced valid job `status = "expired"`, inflating the dashboard `Expired` counter (`get_queue_summary()`) and conflating capacity eviction with age/listing expiry.
  2. `enqueue_job()` loads all `queued_items` ORM rows on every single insert (`9.024s` for 1000 individual transactions); bulk-enqueuing in one transaction or querying `COUNT(*)` + `LIMIT 1` would avoid O(N²) ORM overhead.
  3. `tests/run_all_verifications.py` runs `tests.test_phase2_sqlite_queue`, which imports only `Phase21RegressionTests` from `tests.test_phase2_1_regressions` (not `Phase24DiscoveryAndBacklogTests`), so `run_all_verifications.py` executes **75 tests** and skips the **5** new Phase 2.4 tests unless `Phase24DiscoveryAndBacklogTests` is imported in `test_phase2_sqlite_queue.py`.
- **Recommended Fix:** Import `Phase24DiscoveryAndBacklogTests` in `tests/test_phase2_sqlite_queue.py` so `run_all_verifications.py` executes all 80 tests; optimize `enqueue_job()` with `COUNT(*)`/`LIMIT 1` or batch enqueue; use a distinct status (`"evicted"`/`"displaced"`) or explicit non-expired reporting for capacity displacement.

---

## 3. Additional Area Checks (Summary)

1. **Limits & Existing User Safety:** `Settings` defaults (`30d`, `100` limit, `3600s`, `50` pages, `1000` discovered, `1000–5000` backlog, `CRON_DRY_RUN=True`) and `load_user_settings()` preservation of explicit saved preferences + live `CRON_DRY_RUN=False` safety (`APPLY_LIMIT=5` fallback) are verified.
2. **Round-Robin & Interruption Recovery:** Round-robin 1-page-per-feed scanning, `?sort=date&jobAge=30` + `-<page>` URL preservation, repeated-page signature detection, 2-consecutive-stale-page boundary, and CAPTCHA/login-wall safe stops are implemented; however, `feed_cursor` only stores feed index (not per-feed page numbers) and is wiped by `HourlyApplyCron._save_history()` (`MEDIUM-01`).
3. **Leases, Canonical IDs & Concurrency:** `execute_leased_apply_cycle`, lease heartbeat (`run_with_lease_heartbeat`), stale-worker rejection, `uncertain` protection, canonical IDs, and independent Batch Apply vs Autopilot execution remain intact (pending `HIGH-01` mode separation fix).
4. **Scheduler Cooldown & >60m Cycles:** `HourlyApplyCron._cron_loop()` sleeps a fixed `self.DEFAULT_INTERVAL_SECONDS` (`3600s`) after cycle completion rather than accounting for elapsed cycle duration if a 100-job cycle exceeds 60 minutes.
5. **Outdated Docs & CLI Defaults:** `src/automation/naukri_scraper.py` docstring (line 21) still states `"within a 20-day timeframe"` and CLI `--limit` / `--max-age` defaults remain `5` / `20` (description `(<= 20d)`).
6. **Hold Constraints:** Secondary portals (`indeed`, `cutshort`, `wellfound`, `hirist`), Autonomous Screening Intelligence, RAG, and LLM activation remain **ON HOLD** and untouched in live mode.
