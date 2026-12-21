# Phase 2.4.4.18A - Naukri authentication reliability

Base Prod `844171b`. Feature branch `feat/naukri-session-reliability`.

## What changed

- Saved state is scoped to one user. Missing, partially expired, expired, unverified, mismatched and denied sessions do not authorize background use. Older snapshots require explicit verification. A valid cookie or a profile icon cannot establish identity.
- Reconnect opens the normal Naukri login in a separate visible browser with default settings. Complete any sign-in steps there. Verification opens the saved state in a visible browser. Both require a positive account ID and an email matching the JobBlitz profile. Once bound, switching to another portal ID is rejected.
- The Naukri browser path no longer uses the legacy browser overrides, injected scripts or stored password fallback. Only explicit verification or reconnect may publish a verified snapshot. Naukri imports are staged. Background work, including profile updates, cannot replace the snapshot.
- An OS lock serializes account writers. A revision check rejects stale successes and failures. A failed attempt changes diagnostic state while retaining the last verified browser data. Only Naukri cookies and origins are included in new snapshots.
- A Naukri HTTP 403 stops further processing. Account responses are scoped to the current document. The dashboard shows a sanitized reason, last check and separate quota status. Retry Failed stops on an authentication failure.

## Operator guidance

After a separate release, open the Naukri settings and choose **Verify Session Health** for an existing session, or **Reconnect manually on Naukri** when sign-in is required. Complete login yourself. Stop and contact Naukri if access is denied. No automated retries are needed.

**Check daily quota without applying** uses the read-only verification path. A positive result requires a current explicit quota banner on the authenticated profile. A saved block takes precedence. Without that evidence the result stays UNKNOWN. Positive counts are point-in-time observations and do not unlock an existing block. The legacy explicitly authorized single-application probe retains its compatibility status for clearing an old block. One submitted application cannot prove remaining capacity.

## Limitations

Verification used local fixtures. The actual portal may withhold the account ID, obscure the email, use different quota wording or continue returning HTTP 403. The implementation fails closed when the required evidence is missing. It does not establish permission for unattended jobseeker automation.

No production merge, live application, live portal request, scheduler activation, historical reconciliation or ON HOLD work was performed.
