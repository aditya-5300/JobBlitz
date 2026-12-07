# JobBlitz Orchestrator

A local web dashboard with authenticated, isolated user workspaces.

## Windows setup

```powershell
cd D:\job-hunt-Anya
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m playwright install chromium
.\.venv\Scripts\python.exe -m uvicorn src.api.main:app --host 127.0.0.1 --port 8001 --workers 1
```

Open the local dashboard on port 8001. Create an account with your own name, email and password (at least 12 characters). Use separate accounts for different people; signing out clears the browser login.

## Your data

Edit basic details, summary, portal credentials and personal links in Candidate Profile. Use the Profile tab to save search keywords, target locations, skills, employer, role, education and projects through structured forms. Screening answers remain in the profile Q&A section. Compensation is saved through the portal settings form or the profile forms.

Every new account starts with its registration name/email and otherwise empty personal data. Missing application answers remain unknown; the app does not supply another candidate's details or fabricated accomplishments. Search preferences must be supplied before scheduling.

The private directory holds accounts.sqlite3 (salted password hashes and hashed expiring session tokens) and users/<opaque-id>/{data,sessions,logs,settings.json}. Profiles, resumes, browser cookies, screening questions, ledgers, drafts, integration credentials and reports stay inside that account. Private files require authentication. Settings writes do not modify the process environment or shared .env. Shared .env secrets and the legacy data/, logs/ and sessions/ contents are never automatically assigned to a new account. Existing legacy files are preserved for a deliberate future import; there is no public import of another account's directory.

Public vendor URL defaults live in config/service_urls.json. Override service addresses under Settings → Advanced connection settings. Personal profile URLs are entered in Candidate Profile. Search URLs derive from saved keywords and locations.

## Scheduler

Each account has its own scheduler, off on a fresh start. It defaults to dry run; live submission requires explicitly changing CRON_DRY_RUN to false in worker settings. The interval and per-cycle limit are user settings. Start/stop from the dashboard. The application must stay running. Background scheduling is in-process: use one Uvicorn worker; process restarts stop schedulers. Scheduler state is not automatically resumed. Existing shared scheduler ownership cannot safely be inferred and is not migrated.

## CLI

Authenticate a command with your local account instead of accessing shared files:

```powershell
.\.venv\Scripts\python.exe -m src.core.user_cli src.automation.sso_manager --platform naukri
```

The SSO launchers use this wrapper and prompt for your account email/password. Direct commands without user context fail closed. Configure OAuth/service-account credentials only inside the relevant private account directory; shared credential files are not reused.

## Validation

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_user_isolation -v
```

Isolation tests use temporary accounts and temporary storage, without submitting jobs or sending email. Legacy scripts under tests/ may perform live portal actions and are not an offline acceptance suite.

The default local launch uses loopback HTTP. For a public deployment, configure HTTPS and host-level access controls for the private directory. Users of different application accounts still share the same operating-system service account; application isolation is not an OS sandbox. Password reset, email verification, database-backed job scheduling and multi-worker orchestration are not implemented.

## Functional regression verification

Run `.\.venv\Scripts\python.exe tests\run_all_verifications.py` for the combined isolated-account and workflow compatibility suites. External portal operations, cloud providers and message delivery are mocked. The suite also exercises a real local browser form and the PDF fallback. See `tests/browser_workflow_check.py` for the separate dashboard browser check against a temporary test server and private store.

