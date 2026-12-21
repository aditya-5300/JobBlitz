# Phase 2.4.4.16 – Naukri application limits

Branch `feat/naukri-application-limit-counting` based on `Prod` at `c495001`.

## Problem and change

The December 21 investigation found that the first five candidates in a 34-candidate backlog used every available slot. Four required an external site and one was already applied. The old loop sliced the ranked backlog before learning those facts.

Live Batch Apply and Autopilot now process the ranked, revalidated queue with a separate budget per invocation. The application limit stays unchanged. For a limit of five the worker may inspect up to 25 listings, with at most five charged attempts. A skipped job does not guarantee a replacement or a successful application.

- The inspection ceiling is the smaller of five times the attempt limit and the attempt limit plus 25. The additional work is bounded even at high settings.
- The 15-minute inspection window starts after discovery. It prevents starting another inspection once elapsed. An in-flight submission can finish. The existing four-second pacing remains.
- A successful lease reserves an attempt before browser work. A proven pre-click skip, expiry or failure releases that slot. Missing evidence retains it. A genuine click, pending questionnaire, blocked redirect after clicking, or unresolved submission consumes a slot.
- Quota, shutdown, authentication loss and interrupted ownership can stop a cycle early. Automated inspection cannot create a new job from an obsolete snapshot. Claims recheck current user, queue, pending questions and protected outcomes.
- Application persistence and lease completion share one SQLite transaction. JSON is a best-effort mirror of the committed SQLite data. No schema migration or historical reconciliation was needed.

## Reporting and compatibility

For executed live Naukri cycles, `jobs_targeted` counts charged attempts. The returned `attempt_summary` includes inspected, attempted, applied, pending, uncertain, failed, skipped_by_reason, both limits and stop_reason. It appears in the Naukri result and the aggregate response. The dashboard shows the breakdown and the Autopilot digest uses classified results. Discovery counts remain separate. Skip counts may include a refused lease without browser inspection or a charged click followed by a restricted redirect. Do not sum the categories to infer attempts.

Dry-run selection and Manual Apply keep their existing behavior. No saved settings, scheduler activation, application limits, paused features, portal enablement or historical records were changed. This branch does not deploy or authorize live operation.

## Verification

- Seven new regression tests cover skip-first queues, strict limits, all-external exhaustion of the inspection budget, mixed and uncertain results, an interrupted browser, concurrent and stale claims, missing evidence, time and zero limits. Existing direct-only browser tests now distinguish pre-click detection from an external popup following Apply.
- A separate 34-job simulation through both workflow entry points inspected 10 jobs, skipped four external and one already applied, charged five confirmed fixture applications and left 24 queued per workflow. SMTP was mocked. The digest and the dashboard handler in offline Chromium displayed the expected totals.
- Temporary SQLite integrity and foreign-key checks passed. Compared JSON and database outcomes, verified a prior uncertain record remained unchanged, and checked for leaked leases. Fault injection verified transaction rollback, stale-owner rejection, shutdown after claim and a shared quota stop.
- Python compileall and inline JavaScript syntax checks passed. Verification used isolated data and mocked or local browser fixtures. No real portal submissions, messages or scheduler operations were used to validate the change.
- Final isolated run of `tests/run_all_verifications.py` passed all 159 tests in 325.373 seconds. WeasyPrint native libraries were unavailable and the Chromium PDF fallback succeeded.
- The independent re-review cleared the revised code for the feature branch. Staged whitespace, file scope and added-line privacy checks passed. No private records or operational logs are included.
