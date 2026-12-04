# JobBlitz — Comprehensive Technical Architecture, QA & Security Audit

**Audit Scope:** Read-only full-repository inspection of `D:\JobBlitz` (`config/`, `src/`, `tests/`)  
**Audit Date:** 2026-12-04  
**Repository State:** Branch `Prod` (`7543cb82`), `feat/apply-engine-and-ledger-sync` (`b24a6be1`), `main` (`4214a2a8`) — unmodified  
**Offline Verification Suite:** `45 / 45` tests passed (`tests/run_all_verifications.py`, `28.397s`)

---

## 1. Executive Summary

JobBlitz is a functional, multi-user-isolated FastAPI + Playwright + LangGraph job-search automation platform. Its core **Naukri.com Path 1 (1-Click Easy Apply)** and **Path 2 (In-App Questionnaire)** pipelines, multi-tenant authentication (`accounts.py` + `IsolationMiddleware`), per-user storage isolation (`UserPath` / `ScopedSettings`), and offline verification suite (`45/45` passing) are solid and operational.

However, a deep-dive audit across concurrency, persistence, browser automation, AI/RAG, and security reveals **critical architectural bottlenecks and verified defects**:

1. **No concurrency control or transactional state:** Zero `asyncio.Lock` or `threading.Lock` primitives exist in `src/`. Manual runs, hourly cron cycles, ledger deletions, and retries perform overlapping read-modify-write cycles on `applied_jobs.json`, causing **lost updates** and (for non-atomic writers) **JSON corruption**.
2. **Ephemeral scheduler state:** `HourlyApplyCron` lives only in an in-memory `_user_crons` dict (`src/automation/hourly_apply_cron.py#L443-L450`) and is never restored on server startup. Any restart silently stops autopilot.
3. **Broken secondary portal scrapers:** `IndeedJobScraper` iterates an empty `INDEED_QUERIES = []` list (`src/automation/indeed_scraper.py#L26, L46`), `CutshortJobScraper` hits `401` without SSO cookies, `WellfoundJobScraper` bypasses `BrowserFactory` stealth/session state, and `HiristJobScraper` falls back to empty/curated lists.
4. **Unverified Path 3 / ATS edge cases & `NameError` defect:** `get_portal_settings()` (`src/api/main.py#L343-L360`) references undefined `naukri_mgr` / `bayt_mgr` variables (`NameError` at runtime). `Greenhouse` and `Ashby` flows in `ats_engine.py` still return `"applied"` if `submit_btn` is not found in live mode.
5. **Plaintext secret storage & API exposure:** `private/users/<uid>/settings.json` stores API keys and passwords in plaintext, and `GET /api/settings/apis` (`src/api/main.py#L293-L309`) + `GET /api/settings/portals` (`#L352-L360`) return raw secrets in HTTP responses.
6. **Unused AI/RAG infrastructure:** `chromadb` and `CHROMA_PERSIST_DIR` are provisioned in `requirements.txt` and `config/settings.py` but **never imported or used** anywhere in `src/`.

---

## 2. Architecture Assessment

### 2.1 System Components & Data Flow
- **API & Presentation (`src/api/main.py`, `src/api/templates/index.html`):** Monolithic FastAPI app (`1,179` lines) paired with a `3,531`-line single-page HTML/JS dashboard.
- **Identity & Isolation (`src/core/accounts.py`, `src/core/isolation.py`, `src/core/user_context.py`):**
  - Salted PBKDF2-HMAC-SHA256 (`600,000` iterations) stored in `private/accounts.sqlite3`, sliding 15-minute IP rate limiting (`20` attempts), timing-safe `hmac.compare_digest`, `HttpOnly; SameSite=Strict` session cookies.
  - `IsolationMiddleware` enforces same-origin CSRF checks on state-changing HTTP methods and binds `current_user` and `current_settings` `ContextVar`s per request.
  - `UserPath` descriptor resolves `DATA_DIR`, `LOGS_DIR`, `SESSIONS_DIR`, etc. dynamically per user.
- **Browser & Portal Automation (`src/automation/`):**
  - `safe_playwright_exec()` (`browser_factory.py#L53-L71`) spawns a worker thread with `WindowsProactorEventLoopPolicy` so Playwright subprocesses work under Uvicorn on Windows.
  - **Performance bottleneck:** Each job application in `NaukriAutoApplyEngine.apply_to_job()` launches and closes a **new Chromium browser instance** (`BrowserFactory.init_session()` -> `close()`), adding ~4–8s overhead per job.
- **Persistence Layer:**
  - Auth/sessions: SQLite (`private/accounts.sqlite3`).
  - Domain data (ledger, profile, pending questions, cron history, SSO metadata): flat JSON files in `private/users/<uid>/data/` and `sessions/`.

---

## 3. Feature Inventory

| Component / Feature | Status | Code Location | Notes |
|---|---|---|---|
| Multi-user Auth & CSRF Isolation | **Implemented & Verified** | `src/core/accounts.py`, `src/core/isolation.py` | 19 isolation tests pass. |
| Naukri Path 1 (1-Click Easy Apply) | **Implemented & Verified** | `src/automation/naukri_apply_engine.py` | Genuinely submits on Naukri. |
| Naukri Path 2 (In-App Questions) | **Implemented & Verified** | `src/automation/naukri_apply_engine.py`, `pending_questions_manager.py` | Auto-answers from Q&A bank; HITL Action Center + Skip button. |
| Naukri Path 3 (External ATS) | **Hardened / Partial** | `src/automation/ats_engine.py`, `workday_engine.py`, `naukri_apply_engine.py` | Workday/SmartRecruiters/CAPTCHA/invalid-field checks added; Greenhouse/Ashby still lack missing-submit guard; Workday auto-login/registration limited. |
| Naukri Multi-Page Scraper & Filter | **Implemented & Verified** | `src/automation/naukri_scraper.py` | `max_pages=2`, age/company/experience/location + city alias filters. |
| 1-Hour Autopilot & Email Digest | **Implemented (Ephemeral)** | `src/automation/hourly_apply_cron.py` | Gmail SMTP SSL/TLS works; does not survive server restart; no overlap lock. |
| M1: Algorithmic Freshness Engine | **Implemented & Verified** | `src/automation/freshness_cron.py` | Naukri freshness bump verified; Bayt untested live. |
| M2: Lead Gen & CRM Agent | **Implemented (External)** | `src/agents/lead_generator/crm_agent.py` | Apollo/Hunter/Google Sheets + CSV backup. |
| M3: Dynamic Resume Tailor | **Implemented (Offline)** | `src/agents/resume_tailor/tailor_graph.py` | LangGraph 6-node pipeline; Playwright PDF fallback works (WeasyPrint missing GTK libs on Windows). |
| M4: Outreach & Gmail Drafter | **Implemented (Drafts Only)** | `src/agents/outreach_drafter/outreach_graph.py`, `gmail_client.py` | Creates drafts (`gmail.compose` scope only); no reply tracking. |
| M6: Salary Negotiation Simulator | **Implemented (Offline)** | `src/agents/simulator/negotiation_engine.py` | Uses `LLMRouter` + heuristic baseline. |
| Cutshort / Indeed / Wellfound / Hirist | **Broken / Unused** | `cutshort_scraper.py`, `indeed_scraper.py`, `wellfound_scraper.py`, `hirist_scraper.py` | Return 0 live jobs (`INDEED_QUERIES=[]`, `401`, no stealth/session, stale selectors). |
| ChromaDB RAG Knowledge Base | **Unused** | `config/settings.py#L113`, `requirements.txt#L26` | Provisioned but 0 imports in `src/`. |
| Legacy `AutoApplyOrchestrator` & `profile_repository.py` shim | **Unused / Redundant** | `src/automation/auto_apply_orchestrator.py`, `src/automation/profile_repository.py` | Superseded by `NaukriAutoApplyEngine` / `src/core/profile_repository.py`. |

---

## 4. Risk Register & Detailed Findings

### F-01: Overlapping Manual & Cron Executions + Lost JSON Updates
- **Classification:** Verified Defect | **Severity:** **Critical**
- **File Paths:** `src/automation/hourly_apply_cron.py#L221-L241`, `src/api/main.py#L706-L729`, `L753-L788`, `L831-L948`, `L1050-L1067`, `src/automation/naukri_scraper.py#L41-L62`
- **Code Evidence:** Zero `asyncio.Lock` / `threading.Lock` instances exist in `src/`. `run_cron_now_api`, `scrape_and_apply_api`, `retry_failed_applications`, and `HourlyApplyCron._cron_loop` can all execute `run_autonomous_apply_cycle()` concurrently for the same user. Each loads `applied_jobs.json` into memory at cycle start (`ledger = self.load_applied_ledger()`), mutates it over minutes, and overwrites the file. Additionally, `_remove_jobs_from_ledger_files`, `pending_questions_manager.py#L39`, `hourly_apply_cron.py#L174`, `sso_manager.py#L240, L581`, and non-Naukri scrapers use non-atomic `open(..., "w")` + `json.dump()`.
- **Impact:** Lost application records, duplicate job submissions on Naukri/external portals, and JSON file corruption during concurrent writes.
- **Recommended Solution:** Introduce a per-user `asyncio.Lock` / execution gate preventing concurrent apply/retry runs, and migrate ledger/queue/cron state to transactional SQLite (WAL mode) with `UNIQUE(user_id, portal, job_id)`.
- **Complexity:** Medium

### F-02: `NameError` in `GET /api/settings/portals`
- **Classification:** Verified Defect | **Severity:** **High**
- **File Path:** `src/api/main.py#L342-L360`
- **Code Evidence:** `get_portal_settings()` instantiates `naukri_bf` and `bayt_bf` (`#L345-L346`), then references undefined `naukri_mgr.has_session()` and `bayt_mgr.has_session()` (`#L355-L359`).
- **Impact:** Calling `GET /api/settings/portals` raises `NameError: name 'naukri_mgr' is not defined` (HTTP 500).
- **Recommended Solution:** Instantiate `SSOManager` instances for each portal as done in `get_system_status()` (`#L261-L266`).
- **Complexity:** Low

### F-03: Scheduler Does Not Survive Server Restarts
- **Classification:** Verified Defect | **Severity:** **High**
- **File Path:** `src/automation/hourly_apply_cron.py#L133-L206`, `#L443-L450`; `src/api/main.py` (no lifespan/startup hook)
- **Code Evidence:** `_user_crons = {}` is purely in-memory. `cron_history.json` stores `last_run`, `total_cycles`, and `active_portals`, but **not** `is_running` or `dry_run`. No FastAPI startup/lifespan handler restores active user schedulers.
- **Impact:** Any Uvicorn `--reload`, crash, or host reboot silently disables 1-Hour Autopilot.
- **Recommended Solution:** Persist scheduler desired state (`is_running`, `dry_run`, `active_portals`, `next_run_at`) in SQLite and restore active user loops in FastAPI `lifespan` startup.
- **Complexity:** Medium

### F-04: Plaintext Secrets in `settings.json` & Unmasked API Responses
- **Classification:** Verified Defect | **Severity:** **High**
- **File Paths:** `src/core/env_manager.py#L8-L22`, `src/api/main.py#L293-L309`, `L352-L360`
- **Code Evidence:** `update_env_file()` writes `GROQ_API_KEY`, `GEMINI_API_KEY`, `GMAIL_APP_PASSWORD`, `NAUKRI_PASSWORD`, etc. as plaintext JSON to `private/users/<uid>/settings.json`. `GET /api/settings/apis` and `GET /api/settings/portals` return raw unmasked secrets in JSON responses.
- **Impact:** Any local file read, XSS, or browser inspection exposes raw credentials and API keys.
- **Recommended Solution:** Encrypt secret fields at rest (Fernet / Windows DPAPI) and return masked placeholders (`"••••••••"` + `is_configured: true`) from `GET` endpoints, only overwriting on non-masked `POST` updates.
- **Complexity:** Medium

### F-05: Residual False-Positive Statuses in `Greenhouse` & `Ashby` ATS Flows
- **Classification:** Verified Defect | **Severity:** **High**
- **File Path:** `src/automation/ats_engine.py#L580-L618`
- **Code Evidence:** `_apply_greenhouse_flow` (`#L585`) and `_apply_ashby_flow` (`#L617`) return `{"status": "applied", "message": "...verified..."}` even when `not dry_run` and `submit_btn` is `None`.
- **Impact:** Live-mode Greenhouse/Ashby redirects that fail to reach a Submit button are falsely recorded as `applied`.
- **Recommended Solution:** Return `"status": "failed"` when `not dry_run` and `submit_btn` is missing or blocked by CAPTCHA/`form :invalid` (matching the updated SmartRecruiters/universal flow).
- **Complexity:** Low

### F-06: Broken Secondary Portal Scrapers (Indeed, Cutshort, Wellfound, Hirist)
- **Classification:** Verified Defect | **Severity:** **Medium**
- **File Paths:** `src/automation/indeed_scraper.py#L26, L46`, `src/automation/cutshort_scraper.py#L89-L95`, `src/automation/wellfound_scraper.py#L43-L80`, `src/automation/hirist_scraper.py#L168-L185`
- **Code Evidence:** `INDEED_QUERIES = []` causes Indeed to skip scraping entirely. `CutshortJobScraper` sends unauthenticated `httpx.get()` requests (`401`). `WellfoundJobScraper` launches raw Chromium instead of `BrowserFactory` (losing stealth + `wellfound_state.json`). `HiristJobScraper` backfills from `CURATED_HIRIST_SAMPLE_JOBS` when live cards fail.
- **Impact:** Selecting these portals wastes 5–8 minutes per cycle while yielding 0 real applications.
- **Recommended Solution:** Wire `search_pairs()` into Indeed, pass `BrowserFactory` session cookies into Cutshort/Wellfound, or disable broken portals in the UI until SSO/selectors are verified.
- **Complexity:** Medium

### F-07: Browser Session Expiration Not Detected Before Scraping
- **Classification:** Potential Risk | **Severity:** **Medium**
- **File Paths:** `src/automation/browser_factory.py#L85-L94`, `src/automation/naukri_scraper.py#L130-L175`
- **Code Evidence:** `has_saved_session()` only checks whether `naukri_state.json` has non-empty `cookies`/`origins`, not whether cookies are expired or logged out on Naukri.
- **Impact:** Expired sessions silently fail Easy Apply / Path 2 modals until the user manually re-runs SSO bootstrap.
- **Recommended Solution:** Check auth-cookie expiry timestamps + post-navigation logged-in DOM indicator; surface `session_expired` alert in UI and webhook/email.
- **Complexity:** Low

### F-08: Per-Job Browser Launch Overhead & Unbounded Deduplication Scan
- **Classification:** Potential Risk | **Severity:** **Medium**
- **File Paths:** `src/automation/naukri_apply_engine.py#L47-L60`, `src/automation/naukri_scraper.py#L130-L249`
- **Code Evidence:** Each job in `apply_queue` (up to `50` per cycle) launches and tears down a fresh Chromium process. Scraping checks `36` query feeds (`max_pages=2`) sequentially until `max_results=80`.
- **Impact:** A 41-job cycle takes ~21 minutes (`00:21` to `00:42` observed in live run).
- **Recommended Solution:** Reuse a single `BrowserContext` across a batch cycle (opening/closing pages per job) and add a persistent job queue so scraping and applying are decoupled.
- **Complexity:** Medium

### F-09: Shallow Job Matching (Keyword Substring + City Only)
- **Classification:** Potential Risk | **Severity:** **Medium**
- **File Paths:** `src/core/search_preferences.py`, `src/automation/naukri_scraper.py#L90-L140`
- **Code Evidence:** Matching only checks URL keyword feeds, `min_req <= cand_years + 2`, and city/alias substring. No JD-to-resume skill/domain scoring is performed before applying.
- **Impact:** Relevant-sounding titles with mismatched tech stacks (e.g., Java/C++/Dynamics 365 vs. .NET/GenAI) are queued and applied to.
- **Recommended Solution:** Add a lightweight pre-apply relevance scorer (skill overlap + negative title keywords, optionally enhanced by Tier 2/3 LLM).
- **Complexity:** Medium

---

## 5. Feasibility Evaluation of Proposed Enhancements

| Enhancement | Feasibility | Reuse Strategy | Effort / Risk |
|---|---|---|---|
| **Transactional SQLite Storage** | **High** | Reuse `private/accounts.sqlite3` pattern (`AccountConnection`, WAL mode) for `applications`, `job_queue`, `pending_questions`, and `cron_state` tables per user (`private/users/<uid>/jobblitz.sqlite3`). | Medium / Low risk |
| **Persistent Job Queue** | **High** | Backed by SQLite `job_queue` (`discovered -> queued -> applying -> applied/failed/skipped`) with `retry_count`, `next_retry_at`, and `UNIQUE(user_id, portal, job_id)`. Eliminates lost updates and enables crash-safe resume. | Medium / Low risk |
| **Intelligent Matching** | **High** | Reuse `ProfileRepository.load()` (`skills`, `projects`, `preferences`) + `LLMRouter`; start with fast deterministic TF/skill + negative-keyword scoring before optional LLM rerank. | Low–Medium |
| **Smart Autopilot** | **High** | Extend `HourlyApplyCron` with per-user `asyncio.Lock`, SQLite state persistence, FastAPI `lifespan` recovery, and session-health pre-check. | Medium |
| **RAG Candidate Knowledge** | **Medium** | Activate already-installed `chromadb` + `CHROMA_PERSIST_DIR` (currently unused) to index `projects`, `qa_bank`, and `candidate_resume.pdf` for unknown screening question answering & resume tailoring. | Medium |
| **Gmail Response Tracking** | **Medium** | Extend `GmailClient` (`src/integrations/gmail_client.py#L18`) with `gmail.readonly` scope (or IMAP via existing `GMAIL_APP_PASSWORD`) to poll threads matching applied companies and classify interview/rejection replies via `LLMRouter`. | Medium |
| **Resume Tailoring Integration** | **High** | `DynamicResumeTailorAgent` (`src/agents/resume_tailor/tailor_graph.py`) already compiles ATS PDFs via Playwright Chromium; wire it as an optional pre-apply step for high-match Path 3 jobs. | Low–Medium |
| **Application Lifecycle Analytics** | **High** | Aggregate SQLite `applications` + `email_events` by portal, path, day (IST), and response rate; expose via `/api/analytics` to existing dashboard cards. | Low |

---

## 6. Offline Verification Suite Results

Executed `python tests/run_all_verifications.py` (read-only offline suite with temporary isolated accounts and mocked external portals):
- **Result:** `Ran 45 tests in 28.397s — OK` (`OVERALL: ALL TESTS PASSED`)
- **Suites Covered:**
  - `tests.test_user_isolation.IsolationTests` (`test_01`–`test_19`): unauthenticated access blocks, per-user profile/credential/file/resume/cron isolation, CSRF origin rejection, SSRF local-URL blocking, logout session revocation.
  - `tests.test_workflow_compatibility.WorkflowCompatibilityTests` (`test_20`–`test_25`): scheduler portal/mode selection, resume tailor PDF compilation (`DOCUMENT_ENGINE_RESULT: pdf_compiled_playwright`), real headless Chromium ATS dry-run & live submission (`test_22`), Naukri deduplication & retry cap (`test_23`), QA resolve/reapply/remove (`test_25`).
- **Note:** Legacy root-level test files (`tests/test_clean_status.py`, `tests/test_portal_sso_ui.py`, etc.) target pre-isolation single-user routes and are intentionally superseded by `tests/run_all_verifications.py` (verified by `test_24_legacy_master_runner_is_offline`).

---

## 7. Prioritized Phase-Wise Roadmap

### Phase 1: Stability, Concurrency, Security & Quick Defect Fixes *(Recommended First Phase)*
- **Scope:**
  1. Fix `NameError` in `GET /api/settings/portals` (`src/api/main.py#L343-L360`).
  2. Add missing-submit guards to `_apply_greenhouse_flow` and `_apply_ashby_flow` (`src/automation/ats_engine.py#L580-L618`).
  3. Add per-user `asyncio.Lock` execution guard preventing overlapping manual/cron/retry cycles (`src/api/main.py`, `src/automation/hourly_apply_cron.py`).
  4. Encrypt secrets at rest in `settings.json` and mask secrets in `GET /api/settings/apis` & `GET /api/settings/portals`.
  5. Add session-expiry pre-check before Naukri cycles.
- **Dependencies:** None.
- **Acceptance Criteria:** Zero `NameError` on `/api/settings/portals`; concurrent `run-now` + cron requests serialize or return `409 Conflict`; `GET /api/settings/*` never returns plaintext passwords/API keys; Greenhouse/Ashby never mark unsubmitted forms as `applied`.
- **Regression Tests:** Extend `test_workflow_compatibility.py` with concurrency-lock test, masked-settings API test, portal-settings 200 OK test, and Greenhouse/Ashby missing-submit failure test.

### Phase 2: Transactional SQLite Ledger, Persistent Job Queue & Crash Recovery
- **Scope:**
  1. Introduce SQLite + SQLAlchemy + Alembic (`jobblitz.sqlite3`, WAL mode, future PostgreSQL compatibility) with `applications`, `job_queue`, `pending_questions`, and `cron_state` tables (one-time auto-migration from existing JSON files).
  2. Enable **Batch Apply** and **1-Hour Autopilot** to run independently and concurrently using the shared SQLite persistent queue with **atomic job claims**, **job-level leases** (with expiry/heartbeat), **deduplication** (`(user_id, job_id)`), and **safe crash recovery**.
  3. Preserve the Phase 1 temporary `try_user_execution` workflow guards and single-process OS lock until the Phase 2 SQLite queue/lease replacement is verified under concurrent load.
  4. Persist `HourlyApplyCron` active state (`is_running`, `dry_run`, `active_portals`) and restore on FastAPI `lifespan` startup; reuse a single Playwright `BrowserContext` across batch cycles to cut per-job latency.
- **Dependencies:** Phase 1 / 1.2.
- **Acceptance Criteria:** Batch Apply and 1-Hour Autopilot run concurrently without duplicate job submissions; restarting Uvicorn automatically resumes active user autopilot and recovers expired leases; killing mid-batch leaves queue state consistent with zero lost records.
- **Regression Tests:** Concurrent Batch Apply + Autopilot claim/lease test, SQLite migration test, restart-recovery test, and atomic queue-state transition test.

### Phase 3: Intelligent Job Matching, Smart Autopilot & RAG Activation
- **Scope:**
  1. Implement pre-apply job relevance scoring (skills + negative keywords + experience + location) using `ProfileRepository`.
  2. Activate `chromadb` (`CHROMA_PERSIST_DIR`) to index candidate projects, resume, and Q&A bank for screening-question answering and `DynamicResumeTailorAgent` context.
  3. Fix `IndeedJobScraper` (`search_pairs()`), `CutshortJobScraper` (SSO cookies), and `WellfoundJobScraper` (`BrowserFactory`).
- **Dependencies:** Phase 2 + user configuring `GROQ_API_KEY` or `GEMINI_API_KEY` for LLM-tier features.
- **Acceptance Criteria:** Low-relevance jobs are filtered with explicit reasons before browser navigation; ChromaDB indexes user projects cleanly in isolated `DATA_DIR/chroma_db`.

### Phase 4: Gmail Response Tracking & Application Lifecycle Analytics
- **Scope:**
  1. Extend `GmailClient` / IMAP reader to match recruiter replies (interview invites, assessments, rejections) against `applications` in SQLite.
  2. Add lifecycle analytics endpoints (`/api/analytics`) and dashboard charts (conversion funnel by portal, path, and IST day).
- **Dependencies:** Phase 2 (SQLite `applications` table).
- **Acceptance Criteria:** Replies from applied companies update application lifecycle state without duplicate counting; analytics match SQLite counts 1:1.
