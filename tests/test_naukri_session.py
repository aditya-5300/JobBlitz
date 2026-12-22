"""Offline Naukri account and publication gates."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from tests import test_user_isolation as fixture
from config.settings import load_user_settings
from src.automation.browser_factory import BrowserFactory
from src.automation.naukri_access import page_health, watch_account_responses
from src.automation.naukri_login import _check, open_browser
from src.automation.naukri_session import NaukriSession, cookie_status, quota_status, remaining_today
from src.automation.sso_manager import SSOManager
from src.core.user_context import current_settings, current_user


def state(*expiries):
    return {"cookies": [{"name": name, "value": "fixture", "domain": ".naukri.com", "expires": expires}
                        for name, expires in zip(("nauk_at", "nauk_sid"), expiries)], "origins": []}


def response(code=200):
    return SimpleNamespace(status=code, headers={"content-type": "text/html"})


class NaukriSessionTests(unittest.TestCase):
    def setUp(self):
        uid = uuid4().hex
        self.addCleanup(current_user.reset, current_user.set(uid))
        self.addCleanup(current_settings.reset, current_settings.set(load_user_settings(uid)))
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "naukri_state.json"
        self.manager = SSOManager("naukri")
        self.manager.state_file = self.path
        self.store = NaukriSession(self.path)
        self.email = "owner" + chr(64) + "example.test"
        email = patch.object(NaukriSession, "email", return_value=self.email)
        email.start()
        self.addCleanup(email.stop)

    def publish(self, revision=None, account="owner"):
        return self.store.record(revision or self.store.snapshot()[0], "valid",
                                 state=state(-1), identity=(self.email, account))

    def test_cookie_evidence(self):
        for values, expected in [((), "session_missing"), ((1,), "session_expired"),
                                 ((1, -1), "session_partial"), ((-1,), "current")]:
            self.assertEqual(cookie_status(state(*values)), expected)
        self.path.write_text(json.dumps(state(-1)))
        self.assertEqual(self.store.status()["status"], "auth_unverified")
        bad = state(-1)
        bad["cookies"][0]["domain"] = "notnaukri.com"
        self.assertEqual(cookie_status(bad), "auth_unverified")

    def test_concurrent_single_winner(self):
        revision = self.store.snapshot()[0]
        with ThreadPoolExecutor(4) as pool:
            futures = [pool.submit(copy_context().run, self.publish, revision) for _ in range(4)]
        self.assertCountEqual([f.result() for f in futures], ["valid", "stale", "stale", "stale"])
        self.assertTrue(self.store.status()["authenticated"])

    def test_late_failure_cannot_poison_new_session(self):
        old = self.store.snapshot()[0]
        self.publish()
        self.assertEqual(self.store.record(old, "access_denied"), "stale")
        self.assertEqual(self.publish(old), "stale")
        self.assertTrue(self.store.status()["authenticated"])

    def test_background_and_import_cannot_overwrite(self):
        self.publish()
        original = self.path.read_bytes()
        factory = BrowserFactory("naukri")
        factory.state_file = self.path
        factory._context = AsyncMock()
        asyncio.run(factory.save_session_state())
        factory._context.storage_state.assert_not_called()
        self.manager.import_session_json(json.dumps(state(-1)))
        self.assertFalse(self.manager.get_sso_info()["authenticated"])
        self.assertEqual(original, self.path.read_bytes())
        self.publish()
        self.assertNotIn("pending", self.store.snapshot()[2])

    def test_cross_account_and_tamper(self):
        self.publish()
        original = self.path.read_bytes()
        self.assertEqual(self.publish(account="other"), "account_mismatch")
        self.assertEqual(original, self.path.read_bytes())
        self.publish()
        with patch.object(self.store, "email", return_value="different"):
            self.assertEqual(self.store.status()["status"], "account_mismatch")
        data = json.loads(original)
        data["cookies"][0]["value"] = "changed"
        self.path.write_text(json.dumps(data))
        self.assertFalse(self.store.status()["authenticated"])

    def test_wrong_email_and_missing_identity(self):
        for who, reason in [(("other", "id"), "account_mismatch"), (("", "id"), "auth_unverified")]:
            self.assertEqual(self.store.record(self.store.snapshot()[0], "valid",
                                               state=state(-1), identity=who), reason)
            self.assertFalse(self.path.exists())

    def test_failed_reconnect_sanitized(self):
        self.publish()
        previous = self.path.read_bytes()
        with patch("src.automation.naukri_login.async_playwright", side_effect=RuntimeError("sensitive-value")):
            res = asyncio.run(self.manager.bootstrap_sso_session())
        self.assertEqual(self.path.read_bytes(), previous)
        self.assertFalse(self.manager.get_sso_info()["authenticated"])
        self.assertNotIn("sensitive-value", str(res) + self.store.note.read_text())

    def test_denial_no_retry(self):
        for interactive in (True, False):
            page = MagicMock()
            page.goto = AsyncMock(return_value=response(403))
            ctx = MagicMock(storage_state=AsyncMock())
            result = asyncio.run(_check(page, ctx, self.manager.config, interactive, 1, expected=self.email))
            self.assertEqual(result[:2], ("access_denied", 403))
            page.goto.assert_awaited_once()
            ctx.storage_state.assert_not_called()

    def test_previous_document_cannot_supply_identity(self):
        listeners = {}
        page = SimpleNamespace(on=listeners.__setitem__, main_frame=object())
        watch_account_responses(page)
        req = MagicMock(resource_type="fetch")
        listeners["request"](req)
        api = SimpleNamespace(url="https://www.naukri.com/users/self/dashboard",
                              request=req, frame=page.main_frame, status=200)
        listeners["response"](api)
        self.assertTrue(page._naukri_checks)
        listeners["response"](SimpleNamespace(url=self.manager.config["profile_url"],
                              request=MagicMock(resource_type="document"), frame=page.main_frame, status=200))
        listeners["response"](api)
        self.assertEqual(page._naukri_checks, [])

    def test_storage_excludes_other_sites(self):
        data = state(-1)
        data["cookies"].append({"domain": "other.invalid"})
        data["origins"].append({"origin": "https://other.invalid"})
        self.assertEqual(self.store.storage(data), state(-1))

    def test_retry_denial_stops_before_second_claim(self):
        from src.api.main import _execute_retry_failed_jobs
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.naukri_scraper import NaukriJobScraper
        from src.core.db.store import list_queue_items

        scraper = NaukriJobScraper()
        for job in ("first", "second"):
            scraper._record_ledger_entry(job, {"job_id": job, "source": "naukri", "status": "failed",
                                              "dry_run": False, "url": "https://www.naukri.com/job-listings-" + job})
        denial = {"path": "auth_required", "status": "failed", "error_type": "access_denied",
                  "attempt_state": "pre_submission", "clicked_apply": False}
        with patch.object(NaukriAutoApplyEngine, "apply_to_job", new=AsyncMock(return_value=denial)) as apply:
            result = asyncio.run(_execute_retry_failed_jobs(dry_run=False))
        self.assertEqual(apply.await_count, 1)
        self.assertEqual(result["stop_reason"], "auth_required")
        self.assertFalse(list_queue_items(self.store.uid, statuses=("leased",)))

    def test_normal_launch(self):
        pw = MagicMock()
        pw.chromium.launch = AsyncMock()
        asyncio.run(open_browser(pw, headless=False))
        opts = pw.chromium.launch.await_args.kwargs
        self.assertFalse(opts["headless"])
        self.assertFalse(set(opts) - {"channel", "headless"})

    def test_profile_verification_and_late_denial_offline_browser(self):
        from playwright.async_api import async_playwright

        async def run():
            async with async_playwright() as pw:
                browser = await pw.chromium.launch()
                ctx = await browser.new_context(service_workers="block")
                landing = self.manager.config["profile_url"]

                async def route(r):
                    if r.request.url == landing:
                        await r.fulfill(content_type="text/html", body="""<body>Profile
                            <script>window.__INITIAL_STATE__={user:{profileId:"fixture"}};
                            setTimeout(()=>fetch('/users/self/dashboard'), 150)</script></body>""")
                    elif r.request.url.endswith("/users/self/dashboard"):
                        await r.fulfill(json={"dashBoard": {"profileId": "fixture", "email": self.email}})
                    elif r.request.url.endswith("/denied"):
                        await r.fulfill(status=403, content_type="text/html", body="Denied")
                    else:
                        await r.abort()

                await ctx.route("**/*", route)
                page = await ctx.new_page()
                reason, code, _, identity = await _check(page, ctx, self.manager.config, False, 10, expected=self.email)
                self.assertEqual((reason, code, identity[0]), ("valid", 200, self.email))
                page._naukri_expected = "wrong"
                self.assertEqual((await page_health(page))["reason"], "account_mismatch")
                page._naukri_expected = identity[1]
                await page.evaluate("fetch('/denied').then(r=>r.status)")
                self.assertEqual((await page_health(page))["reason"], "access_denied")
                await browser.close()

        asyncio.run(run())

    def test_quota_independent(self):
        for count in (None, True, -1, "1"):
            self.assertEqual(quota_status(False, count), "UNKNOWN")
        self.assertEqual(quota_status(False, 0), "BLOCKED")
        self.assertEqual(quota_status(True, 9), "BLOCKED")
        self.assertEqual(quota_status(False, 2), "AVAILABLE")
        page = MagicMock()
        banner = page.locator.return_value
        banner.count = AsyncMock(return_value=1)
        for text, expected in [("935 applies", None), ("4 applications remaining today", 4)]:
            banner.first.inner_text = AsyncMock(return_value=text)
            self.assertEqual(asyncio.run(remaining_today(page)), expected)
