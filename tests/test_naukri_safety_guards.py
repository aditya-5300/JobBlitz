import asyncio
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from playwright.async_api import async_playwright

from config.settings import load_user_settings
from src.automation.apply_cycle_helper import LiveAttemptBudget, execute_leased_apply_cycle, filter_unapplied_jobs
from src.automation.freshness_cron import AlgorithmicFreshnessCron
from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
from src.automation.naukri_scraper import NaukriJobScraper
from src.automation.naukri_session import NaukriSession
from src.automation.submission_state import ATTEMPT_PRE_SUBMISSION, ATTEMPT_UNKNOWN, classify_outcome
from src.core.db.store import (
    classify_job_block_status,
    enqueue_job,
    get_queue_summary,
    load_applications,
    requeue_deferred_jobs,
    upsert_application,
)
from uuid import uuid4
from src.core.profile_repository import ProfileRepository
from src.core.user_context import current_settings, current_user


class NaukriSafetyGuardsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.uid = uuid4().hex
        self.email = "safety-guard@example.com"
        self.u_tok = current_user.set(self.uid)
        self.user_settings = load_user_settings(self.uid)
        self.s_tok = current_settings.set(self.user_settings)
        ProfileRepository().save({"personal": {"email": self.email}})
        self.state_file = self.user_settings.SESSIONS_DIR / "naukri_state.json"
        self.store = NaukriSession(self.state_file)
        rev, _, _ = self.store.snapshot()
        self.store.record(
            rev,
            "valid",
            state={"cookies": [{"name": "nauk_at", "value": "tok", "domain": ".naukri.com", "path": "/", "expires": 4102444800}], "origins": []},
            identity=(self.email, "acct-1"),
            http_status=200,
        )

    async def asyncTearDown(self):
        from src.core.locks import reset_shutdown_flag
        reset_shutdown_flag()
        current_settings.reset(self.s_tok)
        current_user.reset(self.u_tok)

    def _record_access_denied(self):
        rev, _, _ = self.store.snapshot()
        self.store.record(rev, "access_denied", http_status=403)

    async def test_dry_run_never_clicks_apply_uses_own_status_and_allows_live(self):
        job_url = "https://www.naukri.com/job-listings-dotnet-acme-pune-1-to-3-years-999111222333"
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            context = await browser.new_context()

            async def handle(route):
                if route.request.url.startswith(job_url):
                    await route.fulfill(
                        status=200,
                        content_type="text/html",
                        body=(
                            "<html><body>"
                            "<h1>Dot Net Developer</h1>"
                            "<a class='jd-header-comp-name'>Acme</a>"
                            "<button id='apply-button' onclick='window.__clicked=(window.__clicked||0)+1'>Apply</button>"
                            "</body></html>"
                        ),
                    )
                else:
                    await route.fulfill(status=200, body="ok")

            await context.route("**/*", handle)
            page = await context.new_page()

            class _FakeFactory:
                def __init__(self, *_, **__):
                    pass

                async def init_session(self):
                    return context, page

                async def close(self):
                    pass

            with (
                patch("src.automation.naukri_apply_engine.BrowserFactory", _FakeFactory),
                patch.object(NaukriAutoApplyEngine, "check_page_authenticated", AsyncMock(return_value={"healthy": True, "reason": "ok"})),
            ):
                engine = NaukriAutoApplyEngine(headless=True, dry_run=True)
                res = await engine.apply_to_job(job_url=job_url, location="Pune", dry_run=True)
                clicked_count = await page.evaluate("() => window.__clicked || 0")

            await browser.close()

        self.assertEqual(clicked_count, 0)
        self.assertEqual(res["status"], "dry_run_verified")
        self.assertFalse(res["clicked_apply"])
        self.assertEqual(res["attempt_state"], ATTEMPT_PRE_SUBMISSION)

        status, q_status, _, attempt_state = classify_outcome(res, dry_run=True)
        self.assertEqual(status, "dry_run_verified")
        self.assertEqual(q_status, "completed")
        self.assertEqual(attempt_state, ATTEMPT_PRE_SUBMISSION)

        # Persist dry_run_verified and verify it does not count as live or block live mode.
        upsert_application(
            self.uid,
            "999111222333",
            {"job_id": "999111222333", "title": "Dot Net", "company": "Acme", "url": job_url, "status": "dry_run_verified", "dry_run": True},
            portal="naukri",
        )
        counts = get_queue_summary(self.uid)
        self.assertEqual(counts["confirmed_live"], 0)
        self.assertEqual(counts["dry_run_verified"], 1)

        ledger = {"999111222333": {"job_id": "999111222333", "status": "dry_run_verified", "dry_run": True}}
        live_candidates, skipped_live, _ = filter_unapplied_jobs(
            [{"job_id": "999111222333", "title": "Dot Net", "company": "Acme"}],
            ledger,
            dry_run=False,
            excluded_companies=[],
        )
        self.assertEqual(len(live_candidates), 1)
        self.assertEqual(skipped_live, 0)
        block_code, _ = classify_job_block_status(self.uid, "999111222333", dry_run=False)
        self.assertNotEqual(block_code, "already_applied")

    async def test_saved_access_denied_blocks_all_naukri_callers_without_browser(self):
        self._record_access_denied()
        with patch("src.automation.naukri_apply_engine.BrowserFactory") as bf_apply, \
             patch("src.automation.naukri_scraper.BrowserFactory") as bf_scrape, \
             patch("src.automation.freshness_cron.BrowserFactory") as bf_fresh:
            engine = NaukriAutoApplyEngine(headless=True, dry_run=False)
            res = await engine.apply_to_job("https://www.naukri.com/job-listings-x-1234567890", dry_run=False)
            self.assertEqual(res["path"], "auth_required")
            self.assertEqual(res["error_type"], "access_denied")
            self.assertFalse(res["clicked_apply"])
            self.assertFalse(res["naukri_reached"])

            with self.assertRaises(RuntimeError):
                await engine.sync_resume_to_naukri()

            quota_res = await engine.verify_quota_available(operator_authorized=True)
            self.assertFalse(quota_res["available"])
            self.assertEqual(quota_res["reason"], "access_denied")

            scraper = NaukriJobScraper(headless=True)
            scraped = await scraper.scrape_recent_jobs(max_age_days=30, target_location="Pune")
            self.assertEqual(scraped, [])

            fresh = AlgorithmicFreshnessCron(headless=True)
            self.assertFalse(await fresh.run_naukri())

            bf_apply.assert_not_called()
            bf_scrape.assert_not_called()
            bf_fresh.assert_not_called()

    async def test_403_stops_rest_of_batch_and_search_loops(self):
        # 1. Batch loop stops immediately after first 403 / access_denied without touching job 2.
        jobs = [
            {"job_id": "111000111001", "title": "Dot Net 1", "company": "A", "url": "https://www.naukri.com/j1"},
            {"job_id": "111000111002", "title": "Dot Net 2", "company": "B", "url": "https://www.naukri.com/j2"},
        ]
        called = []

        async def _apply_fn(job):
            called.append(job["job_id"])
            return {
                "path": "auth_required",
                "status": "failed",
                "error_type": "access_denied",
                "attempt_state": ATTEMPT_PRE_SUBMISSION,
                "clicked_apply": False,
                "naukri_reached": False,
                "message": "Naukri denied access (403).",
            }

        results, _ = await execute_leased_apply_cycle(
            apply_queue=jobs,
            ledger={},
            portal="naukri",
            source_workflow="batch_apply",
            dry_run=False,
            excluded_companies=[],
            apply_fn=_apply_fn,
            record_fn=lambda jid, e: {jid: e},
            delay_seconds=0.0,
        )
        self.assertEqual(called, ["111000111001"])
        self.assertEqual(len(results), 1)

        # 2. Search loop stops immediately on HTTP 403 without loading further pages/feeds.
        visited = []
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            context = await browser.new_context()

            async def handle_403(route):
                visited.append(route.request.url)
                await route.fulfill(status=403, content_type="text/html", body="<html><body>Access Denied</body></html>")

            await context.route("**/*", handle_403)
            page = await context.new_page()

            class _FakeScrapeFactory:
                def __init__(self, *_, **__):
                    pass

                async def init_session(self):
                    return context, page

                async def close(self):
                    pass

            with patch("src.automation.naukri_scraper.BrowserFactory", _FakeScrapeFactory):
                scraper = NaukriJobScraper(headless=True)
                found = await scraper.scrape_recent_jobs(max_age_days=30, target_location="Pune")

            await browser.close()

        self.assertEqual(found, [])
        self.assertEqual(len(visited), 1)

    async def test_pre_portal_failures_do_not_increment_retry_and_unclear_is_uncertain(self):
        # Pre-portal auth_required (clicked_apply=False, naukri_reached=False) preserves retry_count=0 across runs.
        job = {"job_id": "222000333001", "title": "Dot Net", "company": "Acme", "url": "https://www.naukri.com/j3"}
        for _ in range(4):
            enqueue_job(
                self.uid,
                "222000333001",
                portal="naukri",
                source_workflow="manual_apply",
                payload=dict(job),
                dry_run=False,
                allow_live_promotion=True,
            )
            requeue_deferred_jobs(self.uid, portal="naukri")
            await execute_leased_apply_cycle(
                apply_queue=[dict(job)],
                ledger={},
                portal="naukri",
                source_workflow="manual_apply",
                dry_run=False,
                excluded_companies=[],
                apply_fn=AsyncMock(
                    return_value={
                        "path": "auth_required",
                        "status": "failed",
                        "error_type": "access_denied",
                        "attempt_state": ATTEMPT_PRE_SUBMISSION,
                        "clicked_apply": False,
                        "naukri_reached": False,
                        "message": "Naukri denied access (403).",
                    }
                ),
                record_fn=lambda jid, e: {jid: e},
                delay_seconds=0.0,
                budget=LiveAttemptBudget(1),
            )
        rec = load_applications(self.uid).get("222000333001")
        self.assertIsNotNone(rec)
        self.assertEqual(rec["retry_count"], 0)
        code, _ = classify_job_block_status(self.uid, "222000333001", dry_run=False)
        self.assertNotEqual(code, "retry_limit_reached")

        # Unclear whether Apply was clicked or Naukri was reached -> marked uncertain and blocks auto retry.
        unclear_job = {"job_id": "222000333002", "title": "Dot Net", "company": "Acme", "url": "https://www.naukri.com/j4"}
        enqueue_job(
            self.uid,
            "222000333002",
            portal="naukri",
            source_workflow="manual_apply",
            payload=dict(unclear_job),
            dry_run=False,
            allow_live_promotion=True,
        )
        res_list, _ = await execute_leased_apply_cycle(
            apply_queue=[unclear_job],
            ledger={},
            portal="naukri",
            source_workflow="manual_apply",
            dry_run=False,
            excluded_companies=[],
            apply_fn=AsyncMock(
                return_value={
                    "path": "unknown",
                    "status": "failed",
                    "attempt_state": ATTEMPT_UNKNOWN,
                    "clicked_apply": None,
                    "naukri_reached": None,
                    "message": "Ambiguous failure.",
                }
            ),
            record_fn=lambda jid, e: {jid: e},
            delay_seconds=0.0,
            budget=LiveAttemptBudget(1),
        )
        self.assertEqual(res_list[0]["result"]["status"], "uncertain")
        rec2 = load_applications(self.uid).get("222000333002")
        self.assertEqual(rec2["status"], "uncertain")
        self.assertTrue(rec2["uncertain"])
        code2, _ = classify_job_block_status(self.uid, "222000333002", dry_run=False)
        self.assertEqual(code2, "uncertain")

    async def test_manual_verify_and_reconnect_only_once_when_blocked(self):
        from src.automation.sso_manager import SSOManager

        self._record_access_denied()
        mgr = SSOManager("naukri")

        for mode in ("verify", "reconnect"):
            hits = 0

            async with async_playwright() as pw:
                real_browser = await pw.chromium.launch(headless=True)
                orig_new_context = real_browser.new_context

                async def _routed_new_context(**kwargs):
                    ctx = await orig_new_context(**kwargs)

                    async def _handle_403(route):
                        nonlocal hits
                        if "naukri.com" in route.request.url:
                            hits += 1
                            await route.fulfill(status=403, content_type="text/html", body="<html><body>Access Denied</body></html>")
                        else:
                            await route.fulfill(status=200, body="ok")

                    await ctx.route("**/*", _handle_403)
                    return ctx

                real_browser.new_context = _routed_new_context

                class _FakePW:
                    async def __aenter__(self):
                        return pw

                    async def __aexit__(self, *_args):
                        return False

                with (
                    patch("src.automation.naukri_login.async_playwright", return_value=_FakePW()),
                    patch("src.automation.naukri_login.open_browser", AsyncMock(return_value=real_browser)),
                ):
                    if mode == "verify":
                        res = await mgr.verify_session()
                    else:
                        res = await mgr.bootstrap_sso_session(timeout_seconds=10)

            self.assertEqual(hits, 1, f"{mode} must contact Naukri at most once without retry")
            self.assertFalse(res.get("authenticated"))
            self.assertEqual(res.get("status"), "access_denied")
            self.assertEqual(res.get("http_status"), 403)
            self.assertEqual(NaukriJobScraper.check_session_health().get("reason"), "access_denied")

    async def test_quota_check_respects_saved_block_and_new_403(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.core.locks import reset_shutdown_flag

        self._record_access_denied()

        with patch("src.automation.naukri_apply_engine.BrowserFactory", side_effect=AssertionError("must not launch browser")):
            eng = NaukriAutoApplyEngine(headless=True, dry_run=True)
            res = await eng.verify_quota_available(operator_authorized=True)
            self.assertEqual(res.get("reason"), "access_denied")
            self.assertFalse(res.get("verified"))
            self.assertFalse(res.get("available"))

        client = TestClient(app)
        from src.core.accounts import db as accounts_db, identify
        reg = client.post(
            "/api/auth/register",
            json={"name": "Quota User", "email": f"quota_{self.uid[:8]}@example.com", "password": "Password123!"},
        )
        self.assertEqual(reg.status_code, 200, reg.text)
        with accounts_db() as c:
            c.execute("DELETE FROM attempts")
        uid_api = identify(next(iter(client.cookies.values())))["id"]
        tok_u = current_user.set(uid_api)
        tok_s = current_settings.set(load_user_settings(uid_api))
        try:
            s_store = NaukriSession(load_user_settings(uid_api).SESSIONS_DIR / "naukri_state.json")
            rev, _, _ = s_store.snapshot()
            s_store.record(rev, "access_denied", http_status=403)
            with patch("src.automation.naukri_apply_engine.BrowserFactory", side_effect=AssertionError("must not launch browser")):
                for probe_flag in (False, True):
                    r = client.post(
                        "/api/naukri/quota/verify",
                        json={
                            "operator_authorized": True,
                            "allow_single_live_probe": probe_flag,
                            "probe_url": "https://www.naukri.com/job-listings-dotnet-1234567890",
                        },
                    )
                    self.assertEqual(r.status_code, 200, r.text)
                    body = r.json()
                    self.assertEqual(body.get("reason"), "access_denied")
                    self.assertFalse(body.get("verified"))
        finally:
            current_settings.reset(tok_s)
            current_user.reset(tok_u)
        reset_shutdown_flag()

        reset_shutdown_flag()
        # Now clear block to valid and verify a live 403 during quota check persists access_denied without retry.
        rev, _, _ = self.store.snapshot()
        self.store.record(
            rev,
            "valid",
            state={"cookies": [{"name": "nauk_at", "value": "tok", "domain": ".naukri.com", "path": "/", "expires": 4102444800}], "origins": []},
            identity=(self.email, "acct-1"),
            http_status=200,
        )
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            context = await browser.new_context()
            page = await context.new_page()
            rev_now, _, _ = self.store.snapshot()
            page._naukri_reject = lambda reason, code: self.store.record(rev_now, reason, http_status=code)
            hits = 0

            async def handle_403(route):
                nonlocal hits
                hits += 1
                await route.fulfill(status=403, content_type="text/html", body="<html><body>Access Denied</body></html>")

            await context.route("**/*", handle_403)

            class _FakeQuotaFactory:
                def __init__(self, *_, **__):
                    pass

                async def init_session(self):
                    return context, page

                async def close(self):
                    pass

            with patch("src.automation.naukri_apply_engine.BrowserFactory", _FakeQuotaFactory):
                eng = NaukriAutoApplyEngine(headless=True, dry_run=True)
                q_res = await eng.verify_quota_available(operator_authorized=True)

            await browser.close()
        self.assertEqual(hits, 1)
        self.assertEqual(q_res.get("reason"), "access_denied")
        self.assertFalse(q_res.get("verified"))
        self.assertEqual(NaukriJobScraper.check_session_health().get("reason"), "access_denied")

    async def test_all_naukri_api_routes_stop_on_saved_block_and_new_403(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.automation.pending_questions_manager import PendingQuestionsManager
        from src.core.locks import reset_shutdown_flag

        client = TestClient(app)
        from src.core.accounts import db as accounts_db, identify
        reg = client.post(
            "/api/auth/register",
            json={"name": "Routes User", "email": f"routes_{self.uid[:8]}@example.com", "password": "Password123!"},
        )
        self.assertEqual(reg.status_code, 200, reg.text)
        with accounts_db() as c:
            c.execute("DELETE FROM attempts")
        uid_api = identify(next(iter(client.cookies.values())))["id"]
        u_cfg = load_user_settings(uid_api)
        tok_u = current_user.set(uid_api)
        tok_s = current_settings.set(u_cfg)
        try:
                ProfileRepository().save({"personal": {"email": "routes@example.com"}})
                resume_path = u_cfg.DATA_DIR / "resume.pdf"
                resume_path.parent.mkdir(parents=True, exist_ok=True)
                resume_path.write_bytes(b"%PDF-1.4\n%fake\n")

                s_store = NaukriSession(u_cfg.SESSIONS_DIR / "naukri_state.json")
                rev, _, _ = s_store.snapshot()
                s_store.record(rev, "access_denied", http_status=403)

                # Seed a failed Naukri job and a pending question for retry-failed / resolve-question routes.
                upsert_application(
                    uid_api,
                    "777000111",
                    {
                        "job_id": "777000111",
                        "title": "Dot Net",
                        "company": "Acme",
                        "url": "https://www.naukri.com/job-listings-dotnet-777000111",
                        "source": "naukri",
                        "status": "failed",
                        "retry_count": 0,
                    },
                    portal="naukri",
                )
                NaukriJobScraper()._record_ledger_entry(
                    "777000111",
                    {
                        "job_id": "777000111",
                        "title": "Dot Net",
                        "company": "Acme",
                        "url": "https://www.naukri.com/job-listings-dotnet-777000111",
                        "source": "naukri",
                        "status": "failed",
                        "retry_count": 0,
                    },
                )
                PendingQuestionsManager().add_pending_question(
                    job_id="777000222",
                    title="Dot Net 2",
                    company="Beta",
                    url="https://www.naukri.com/job-listings-dotnet-777000222",
                    location="Pune",
                    question="Notice period?",
                )

                def _forbid_browser(*_args, **_kwargs):
                    raise AssertionError("Saved access_denied must not launch a browser")

                with (
                    patch("src.automation.naukri_apply_engine.BrowserFactory", side_effect=_forbid_browser),
                    patch("src.automation.naukri_scraper.BrowserFactory", side_effect=_forbid_browser),
                    patch("src.automation.freshness_cron.BrowserFactory", side_effect=_forbid_browser),
                    patch("src.automation.hourly_apply_cron.HourlyApplyCron._send_email_report", AsyncMock()),
                ):
                    r_sync = client.post("/api/profile/sync-to-naukri")
                    self.assertEqual(r_sync.status_code, 500)

                    r_auto = client.post(
                        "/api/naukri/auto-apply",
                        json={"job_url": "https://www.naukri.com/job-listings-dotnet-777000333", "dry_run": False},
                    )
                    self.assertEqual(r_auto.status_code, 200, r_auto.text)
                    self.assertEqual(r_auto.json().get("stop_reason"), "auth_required")

                    for ep in ("/api/naukri/scrape-and-apply", "/api/multi-portal/scrape-and-apply"):
                        r_batch = client.post(ep, json={"portals": ["naukri"], "limit": 1, "dry_run": False})
                        self.assertEqual(r_batch.status_code, 200, r_batch.text)
                        self.assertIn(r_batch.json().get("stop_reason"), ("access_denied", "auth_required"))

                    r_retry = client.post("/api/jobs/retry-failed", json={"dry_run": False})
                    self.assertEqual(r_retry.status_code, 200, r_retry.text)
                    self.assertEqual(r_retry.json().get("stop_reason"), "auth_required")
                    self.assertEqual(load_applications(uid_api)["777000111"]["retry_count"], 0)

                    r_resolve = client.post(
                        "/api/naukri/resolve-question",
                        json={"job_id": "777000222", "question": "Notice period?", "answer": "15 days", "dry_run": False},
                    )
                    self.assertEqual(r_resolve.status_code, 200, r_resolve.text)
                    self.assertEqual(r_resolve.json()["application_result"]["path"], "auth_required")

                    r_cron = client.post("/api/cron/run-now?dry_run=false&portals=naukri")
                    self.assertEqual(r_cron.status_code, 200, r_cron.text)
                    self.assertIn(r_cron.json()["summary"]["status"], ("stopped", "access_denied", "auth_required"))

                    r_fresh = client.post("/api/freshness/run", json={"platform": "naukri", "force": True})
                    self.assertEqual(r_fresh.status_code, 200, r_fresh.text)
                    self.assertFalse(r_fresh.json()["naukri"])

                    r_orch = client.post(
                        "/api/auto-apply/run",
                        json={"url": "https://www.naukri.com/job-listings-dotnet-777000444", "location": "Pune", "dry_run": False},
                    )
                    self.assertEqual(r_orch.status_code, 200, r_orch.text)
                    self.assertEqual(r_orch.json().get("path"), "auth_required")

                # Now verify retry-failed stops on a NEW 403 without attempting the 2nd job.
                rev2, _, _ = s_store.snapshot()
                s_store.record(
                    rev2,
                    "valid",
                    state={"cookies": [{"name": "nauk_at", "value": "tok", "domain": ".naukri.com", "path": "/", "expires": 4102444800}], "origins": []},
                    identity=("routes@example.com", "acct-routes"),
                    http_status=200,
                )
                upsert_application(
                    uid_api,
                    "777000555",
                    {
                        "job_id": "777000555",
                        "title": "Dot Net 5",
                        "company": "Gamma",
                        "url": "https://www.naukri.com/job-listings-dotnet-777000555",
                        "source": "naukri",
                        "status": "failed",
                        "retry_count": 0,
                    },
                    portal="naukri",
                )
                NaukriJobScraper()._record_ledger_entry(
                    "777000555",
                    {
                        "job_id": "777000555",
                        "title": "Dot Net 5",
                        "company": "Gamma",
                        "url": "https://www.naukri.com/job-listings-dotnet-777000555",
                        "source": "naukri",
                        "status": "failed",
                        "retry_count": 0,
                    },
                )
                apply_mock = AsyncMock(
                    return_value={
                        "path": "auth_required",
                        "status": "failed",
                        "error_type": "access_denied",
                        "attempt_state": ATTEMPT_PRE_SUBMISSION,
                        "clicked_apply": False,
                        "naukri_reached": True,
                        "message": "Naukri denied access (403).",
                    }
                )
                with patch.object(NaukriAutoApplyEngine, "apply_to_job", apply_mock):
                    r_retry_403 = client.post("/api/jobs/retry-failed", json={"dry_run": False})
                self.assertEqual(r_retry_403.status_code, 200, r_retry_403.text)
                self.assertEqual(r_retry_403.json().get("stop_reason"), "auth_required")
                self.assertEqual(apply_mock.await_count, 1)
        finally:
            current_settings.reset(tok_s)
            current_user.reset(tok_u)
        reset_shutdown_flag()


if __name__ == "__main__":
    unittest.main()
