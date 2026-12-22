# Phase 2.4.4.18B - Manual reconnect verification

Base Prod `30a88f7`. Feature branch `feat/naukri-reconnect-verification`.

## Diagnosis and scope

The original reconnect watched one page and reported early closure as deadline expiry.
Another recorded attempt returned a generic unverified result. There was insufficient
evidence to identify a missing portal field. Account extraction and trust rules are
unchanged. No new account attributes, selectors or private endpoints were assumed.

## Operator workflow

After a separate release, open Portals and select Reconnect manually on Naukri.
Finish sign-in in the isolated window. Keep it open until the dashboard reports
the outcome. Cancel reconnect stops that user's interactive attempt.

The sign-in flow recognizes supported landing pages in the same context. If the
original tab disappears, it allows a short gap for a replacement. A tab switch
is recorded separately from the final result. Readiness polling reads the page
for up to 30 seconds within the five-minute verification limit. HTTP denial and
confirmed mismatches stop the check. No submission or quota probe is involved.

The dashboard shows the last check, stage and reason. The tenant log records only
the verification mode, stage, result, HTTP status and whether a tab switch occurred
for the new diagnostic event. The HTTP field describes the document or observed
denial. It is not proof of authentication. A missing email or ID should be
investigated using the reported stage before any further changes to extraction.

## Preservation

Reconnect and verify share per-user exclusion. Verified snapshots still require
a trusted profile, matching email, account binding, current recognized cookies
and an unchanged revision. Failed checks retain the previous session and update
the diagnostic separately. Quota, application controls and scheduler are unchanged.
