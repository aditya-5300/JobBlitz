# Supervised Naukri Live Test Verification Report

- **Branch / Commit:** `Prod` @ `d2a784c8ddd04ea040ad03327118db4c3ed48a8a`
- **Test Window:** `2026-12-09 00:59:25 – 01:03:44 IST` (`2026-12-08 19:29:25 – 19:33:44 UTC`)
- **Mode:** Read-only post-run verification (no code changes, retries, emails, or DB edits performed)
- **Recommendation (Increase Application Limit):** **NO-GO** — fix the confirmed blockers below and verify independent Naukri "Applied Jobs" portal state before raising limits.

---

## 1. Execution Settings & Workflow Trace

- **User Settings (`private/users/a795c25856b182adda16a575722b6f51/settings.json`):**
  `APPLY_LIMIT=1`, `MAX_JOB_AGE_DAYS=30`, `CRON_DRY_RUN=false`, `MAX_PAGES_PER_FEED=50`, `MAX_DISCOVERED_JOBS=10`, `MAX_QUEUE_BACKLOG=1000`.
- **Execution Timeline:**
  1. `00:59:25.354 IST`: Autopilot (`POST /api/cron/toggle?portals=naukri&dry_run=false`, Cycle #42, `Limit=1`, `RequeuedDeferred=232`) started and scanned `feed#0..5` (Pune, `pages_scanned=8`, `discovered=10`, `eligible=3`, `enqueued=0`, `backlog_candidates=82`).
  2. `00:59:46.512 IST`: Batch Apply (`POST /api/multi-portal/scrape-and-apply`, `Portals=['naukri']`, `Limit=5`, `Location='Pune'`, `DryRun=False`, `ExcludedCompanies=['Avasyn IT Solution']`) started concurrently, also scanning `feed#0..5` (Pune, `discovered=10`, `eligible=3`, `backlog_candidates=82`).
  3. `01:00:03–01:02:02 IST`: Autopilot executed `1` job (`071226034922`); Batch Apply executed `5` jobs (`291026012797`, `301026026204`, `070926013503`, `241126026976`, `251126026846`).
  4. `01:00:27.987 IST`: Autopilot sent email digest `email_report_20261209_010027.html`.
  5. `01:03:44.390 IST`: Autopilot toggled off cleanly.
- **Unintended Retries & Quota:** Zero `retry_failed` calls occurred. Zero Naukri quota warnings occurred; `cron_state.latest_summary_json` has no `quota_state` block for the real user.

---

## 2. Actual Outcomes of All 6 Targeted Jobs (`applications` & `job_queue`)

| # | Job ID | Title @ Company | Workflow | JobBlitz DB Status | Visual Screenshot / Log Evidence | Independent Naukri Portal Status |
|---:|---|---|---|---|---|---|
| 1 | `071226034922` (`id=527`) | `.NET Developer` @ Maxnet Technologies | Autopilot `1/1` | `uncertain` (`uncertain=1`, `dry_run=0`) | `naukri_uncertain_20261209_010003.png`: Green banner **`Applied to ".NET Developer"`** | Visually confirmed on banner; **independent Naukri Applied Jobs check required** |
| 2 | `291026012797` (`id=396`) | `.Net Kubernetes with Python Full Stack Developer` @ Intellics Global Services | Batch `1/5` | `uncertain` (`uncertain=1`, `dry_run=0`) | `naukri_uncertain_20261209_010023.png`: Green banner **`Applied to ".Net Kubernetes with Python Full Stack Developer"`** | Visually confirmed on banner; **independent Naukri Applied Jobs check required** |
| 3 | `301026026204` (`id=397`) | `.Net + React + Node Developer` @ Quess Corp | Batch `2/5` | `uncertain` (`uncertain=1`, `dry_run=0`) | Path 2 entered (`01:00:54`); stalled on `'How many years of experience do you have in .Net/.net core?'`; aborted cleanly after 2 retries (`01:01:02.616`) | Not submitted (stalled on Q1) |
| 4 | `070926013503` (`id=64`) | `C# Developer` @ Biesse | Batch `3/5` | `uncertain` (`uncertain=1`, `dry_run=0`) | `naukri_uncertain_20261209_010109.png`: Green banner **`Applied to "C# Developer"`** | Visually confirmed on banner; **independent Naukri Applied Jobs check required** |
| 5 | `241126026976` (`id=407`) | `.NET Full Stack Developers \| In Person Drive` @ Rocket India | Batch `4/5` | `uncertain` (`uncertain=1`, `dry_run=0`) | `naukri_uncertain_20261209_010131.png`: Green banner **`Applied to ".NET Full Stack Developers \| In Person Drive"`** | Visually confirmed on banner; **independent Naukri Applied Jobs check required** |
| 6 | `251126026846` (`id=420`) | `.NET Software Developer` @ Vy Systems | Batch `5/5` | **`applied` (FALSE SUCCESS!)** (`dry_run=0`, `job_queue.status='completed'`) | `naukri_missing_answers_20261209_010154.png`: Paused on checkbox question `'Please select the city you are currently residing or willing to relocate to'` (`needs_user_answer`) | **NOT APPLIED** (paused waiting for answer) |

---

## 3. What Worked vs. Remaining Confirmed Defects

### What Worked
1. **Batch Apply Discovery Location Scoping:** Batch Apply (`Location: Pune`) scraped only the 6 Pune query feeds (`feed#0..5`), not all 36 multi-city feeds.
2. **Path 2 Bounded Retry Stop:** On `301026026204`, the Phase 2.4.4.4 advancement guard stopped the loop after `2` repeated prompts (`01:01:02.616`) instead of looping `15` times.
3. **Duplicate & Retry Safety:** No duplicate Apply clicks occurred on the `5` `uncertain` jobs, no unintended `retry_failed` ran, and `cron_state.is_running` is `0`.

### Remaining Confirmed Defects (Blockers for Scaling)
1. **[CRITICAL] `apply_cycle_helper.py` records `needs_user_answer` as `status='applied'` (`src/automation/apply_cycle_helper.py:316-331`):**
   - `execute_leased_apply_cycle` has no branch for `res_status == "needs_user_answer"`, so paused jobs fall through to `else: status = "applied"` and mark `job_queue.status = 'completed'` (`id=420` / `251126026846`).
2. **[HIGH] `_check_easy_apply_success` still misses live Naukri Pro-upsell confirmation banners (`src/automation/naukri_apply_engine.py:678-735`):**
   - All `4` jobs that visually displayed the green `Applied to "..."` Pro-upsell card (`010003.png`, `010023.png`, `010109.png`, `010131.png`) were marked `uncertain`. None of `toast_selectors` matched the live DOM wrapper used on Naukri's confirmation page.
3. **[HIGH] `"Hybrid - <Other City>"` bypasses `target_location="Pune"` (`src/automation/naukri_scraper.py:242`):**
   - `flexible_tokens` includes `"hybrid"`, so `"Hybrid - Bengaluru"` (`070926013503`, `241126026976`), `"Hybrid - Hyderabad, Bengaluru"` (`291026012797`), and `"Hybrid - Hyderabad, Bengaluru, Gurugram"` (`301026026204`) bypassed the `Location: Pune` filter during backlog revalidation.
4. **[MEDIUM] Path 2 input & checkbox gaps:**
   - On `301026026204`, Path 2 detected `'How many years of experience do you have in .Net/.net core?'` but logged no text fill (indicating a `contenteditable` or non-`input[type='text']` control).
   - On `251126026846`, Path 2 displayed checkbox options (`Hyderabad`, `Bengaluru`, `Pune`) without extracting checkbox labels into `choices` (`Choices: []`).
5. **[LOW] Redundant discovery:** Autopilot (`00:59:25`) and Batch Apply (`00:59:46`) both scanned the same 6 Pune feeds simultaneously.

---

## 4. GO / NO-GO Decision

- **Verdict: NO-GO** for increasing the application limit.
- **Required Before Scaling:**
  1. Fix `needs_user_answer` handling in `src/automation/apply_cycle_helper.py` so paused jobs are never marked `applied`/`completed`.
  2. Inspect the live DOM container selector of Naukri's green `Applied to "..."` Pro-upsell confirmation card and update `toast_selectors` in `_check_easy_apply_success`.
  3. Require `"hybrid"` locations to also match a target city unless explicitly city-agnostic.
  4. Verify independent Naukri "Applied Jobs" portal history for `071226034922`, `291026012797`, `070926013503`, and `241126026976`.
