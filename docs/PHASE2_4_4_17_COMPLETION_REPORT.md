# Phase 2.4.4.17 — Naukri live validation safety

Feature branch `feat/naukri-live-validation-safety` starts at Prod `5d9c385`. This change is opt-in for supervised Live Batch Apply. Portal access checks also apply to existing Naukri sign-in and verification paths.

## Read-only diagnosis on December 21

A browser using saved session state received HTTP 403 HTML for both application history and profile. Neither navigation redirected to login. Both pages showed an edge access denial with an EdgeSuite reference. Neither displayed account navigation or initiated Naukri application API requests. Two saved authentication markers existed, one within its lifetime. These observations establish where access failed. The portal's policy trigger and the validity of the session behind the denial remain unknown.

Earlier checks treated a non-login URL or missing login form as sufficient. The shared check now rejects denied, challenged, redirected-to-login, malformed and unverified pages. It requires positive account evidence. Imported cookies alone do not mark an account verified. Script-only submission confirmation still requires a matching account digest, target job and time evidence.

The local quota record showed no saved block or verification in progress. Portal capacity remains unknown. The absence of a warning cannot establish remaining capacity. No live probe was made.

## Batch safeguards

- Select **Supervised live batch** with only Naukri and Live selected, or send `supervised=true` for that combination. Other combinations are rejected. The default remains off.
- Supervision enforces direct-only processing and excludes prior live failures at selection, enqueue, deferred promotion and atomic claim. Ordinary retry behavior remains available outside supervision.
- Stop on uncertain submission, access loss, quota block, integrity mismatch or failure. Check before Apply and questionnaire actions. Count a loss of access after a click as uncertain. Continue past proven pre-click skips within the existing attempt, inspection and time limits.
- Check database consistency and compare job IDs, status, live mode and uncertainty across SQLite and the JSON ledger. Do not repair discrepancies automatically.

## Historical questions

The application ledger records outcomes. The pending queue tracks work still awaiting answers. Dismissal removes the pending item and updates its mirror without deleting the application record.

- December 20, live, pre-submission. The DELETE request and removal logs confirm dismissal.
- December 1, dry run, pre-submission. The older record has no matching queue row or retained dismissal proof. Its removal mechanism is unresolved.

Both pending stores were empty. The two historical records were preserved. No reconciliation, scheduler activation, live submission or production merge was performed.

## Release decision

GO for the feature branch only. Live use remains NO-GO pending ordinary browser access to profile and history, successful account verification and separate quota evidence. Sign in manually if the portal requests it. Do not work around a denial. A separate release decision is required before deployment.
