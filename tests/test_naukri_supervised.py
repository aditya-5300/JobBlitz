"""Supervised Naukri gates. Temporary accounts, mocked portals, no submissions."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from tests import test_user_isolation as fixture
from config.settings import load_user_settings
from src.automation import apply_cycle_helper as helper
from src.automation.naukri_access import page_health
from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
from src.automation.naukri_scraper import NaukriJobScraper
from src.core.db import store
from src.core.user_context import current_settings, current_user


def document(status=200, mime="text/html"):
    return SimpleNamespace(status=status, headers={"content-type": mime})


class SupervisedNaukriTests(unittest.TestCase):
    def setUp(self):
        self.uid = "supervised_" + uuid4().hex[:10]
        self.addCleanup(current_user.reset, current_user.set(self.uid))
        self.addCleanup(current_settings.reset, current_settings.set(load_user_settings(self.uid)))
        self.scraper = NaukriJobScraper(headless=True)
        self.jobs = [dict(job_id=f"case_{i}", priority=100-i, company="Fixture",
                          location="Pune", experience="1-2 Yrs", age_days=1,
                          title="Developer", url=f"https://fixture.invalid/{i}") for i in range(5)]

    def page(self, body="My account", url="https://www.naukri.com/mnjuser/profile", nav=True):
        async def query(selector):
            return nav and "drawer" in selector
        async def evaluate(script):
            if "document.body" in script:
                return body
            return {"profileId": "fixture"} if nav else {}
        return SimpleNamespace(url=url, evaluate=evaluate,
                               query_selector=query, inner_text=AsyncMock(return_value=body))

    def test_denial_beats_profile_markers(self):
        for code, reason in [(401, "session_expired"), (403, "access_denied"),
                             (429, "rate_limited"), (502, "network_error"), (204, "invalid_response")]:
            with self.subTest(code=code):
                self.assertEqual(asyncio.run(page_health(self.page(), document(code)))["reason"], reason)
        for bad in (None, document(mime="application/json")):
            self.assertFalse(asyncio.run(page_health(self.page(), bad))["healthy"])

    def test_captive_pages_and_login(self):
        for body in ("Access Denied", "Verify you are human", "CAPTCHA required", "   ", "403 Forbidden"):
            self.assertFalse(asyncio.run(page_health(self.page(body), document()))["healthy"])
        for url in ("https://www.naukri.com/nlogin/login", "https://www.naukri.com/challenge",
                    "https://www.naukri.com.invalid/profile"):
            self.assertFalse(asyncio.run(page_health(self.page(url=url), document()))["healthy"])
        self.assertFalse(asyncio.run(page_health(self.page(nav=False), document()))["healthy"])
        self.assertTrue(asyncio.run(page_health(self.page(), document()))["healthy"])

    def test_invalid_account_api_overrides_dom(self):
        for code, payload in ((403, {}), (200, {}), (200, {"error": "not authenticated"})):
            page = self.page()
            api = document(code, "application/json")
            api.url = "https://www.naukri.com/users/self/dashboard"
            api.json = AsyncMock(return_value=payload)
            page._naukri_checks = [api]
            self.assertFalse(asyncio.run(page_health(page, document()))["healthy"])

    def test_auth_and_quota_are_distinct(self):
        engine = NaukriAutoApplyEngine(headless=True)
        for clicked in (True, False):
            guard = asyncio.run(engine._supervised_guard(self.page("Access denied"), clicked=clicked))
            self.assertFalse(guard["quota_blocked"])
            self.assertEqual(guard["uncertain"], clicked)
        blocked = asyncio.run(engine._supervised_guard(self.page("Daily application limit reached"), clicked=False))
        self.assertTrue(blocked["quota_blocked"])
        self.assertFalse(blocked["uncertain"])

    def cycle(self, outcomes, supervised=True, limit=2):
        self.calls = []
        original = helper.execute_leased_apply_cycle

        async def fast(**kw):
            return await original(**{**kw, "delay_seconds": 0})

        async def apply(engine, **kw):
            self.calls.append(kw["job_info"]["job_id"])
            return dict(outcomes[len(self.calls)-1])

        with (
            patch.object(self.scraper, "scrape_recent_jobs", return_value=self.jobs),
            patch("src.automation.naukri_scraper.user_keywords", return_value=[]),
            patch.object(helper, "execute_leased_apply_cycle", new=fast),
            patch.object(NaukriAutoApplyEngine, "apply_to_job", new=apply),
        ):
            result = asyncio.run(self.scraper.run_autonomous_apply_cycle(
                dry_run=False, target_location="Pune", max_jobs_to_apply=limit, supervised=supervised))
        self.assertFalse(store.list_queue_items(self.uid, statuses=("leased",)))
        return result

    def test_stop_on_uncertain_after_free_skip(self):
        result = self.cycle([
            dict(status="skipped", path="external_ats_restricted", clicked_apply=False, attempt_state="pre_submission"),
            dict(status="uncertain", clicked_apply=True, attempt_state="submission_attempted"),
        ])
        self.assertEqual(self.calls, ["case_0", "case_1"])
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["stop_reason"], "uncertain")
        self.assertEqual(result["jobs_targeted"], 1)
        self.assertTrue(store.load_applications(self.uid)["case_1"]["uncertain"])

    def test_auth_stop(self):
        result = self.cycle([dict(path="auth_required", status="failed", error_type="access_denied",
                                  clicked_apply=False, attempt_state="pre_submission")])
        self.assertEqual((self.calls, result["jobs_targeted"], result["stop_reason"]), (["case_0"], 0, "auth_required"))

    def test_quota_stop(self):
        result = self.cycle([dict(status="quota_blocked", quota_blocked=True, clicked_apply=False,
                                  path="quota_blocked", attempt_state="pre_submission")])
        self.assertEqual(result["stop_reason"], "quota_blocked")
        self.assertEqual(self.calls, ["case_0"])
        self.assertTrue(store.load_portal_quota_state(self.uid)["blocked"])

    def test_integrity_defect_before_dispatch(self):
        self.scraper.APPLIED_LEDGER_PATH.write_text('{"unexpected": {}}', encoding="utf8")
        self.assertEqual(self.cycle([])["stop_reason"], "integrity_error")
        self.assertEqual(self.calls, [])

    def test_mirror_failure_stops_before_next_job(self):
        with patch.object(helper, "mirror_ledger_entry_best_effort"):
            result = self.cycle([dict(status="applied", path="path_1_easy_apply", attempt_state="confirmed")])
        self.assertEqual(result["stop_reason"], "integrity_error")
        self.assertEqual(self.calls, ["case_0"])
        self.assertEqual(store.load_applications(self.uid)["case_0"]["status"], "applied")

    def test_prior_live_failure_excluded_normal_retry_preserved(self):
        failed = dict(self.jobs[0], status="failed", dry_run=False, attempt_state="pre_submission", retry_count=1)
        self.scraper._record_ledger_entry("case_0", failed)
        ok = dict(status="applied", path="path_1_easy_apply", attempt_state="confirmed")
        self.cycle([ok], limit=1)
        self.assertEqual(self.calls, ["case_1"])
        self.assertEqual(store.load_applications(self.uid)["case_0"]["retry_count"], 1)
        self.cycle([ok], supervised=False, limit=1)
        self.assertEqual(self.calls, ["case_0"])

    def test_failure_between_selection_and_atomic_claim(self):
        store.enqueue_jobs_bulk(self.uid, self.jobs, supervised=True, dry_run=False)
        store.upsert_application(self.uid, "case_0", dict(self.jobs[0], status="failed", dry_run=False))
        self.assertIsNone(store.claim_specific_job(self.uid, "case_0", worker_id="test",
                                                   supervised=True, dry_run=False))
        self.assertFalse(store.list_queue_items(self.uid, statuses=("leased",)))

    def test_supervision_rejects_other_modes(self):
        for kwargs in ({"dry_run": True}, {"dry_run": False, "source_workflow": "autopilot"}):
            with self.assertRaises(ValueError):
                asyncio.run(self.scraper.run_autonomous_apply_cycle(supervised=True, **kwargs))
