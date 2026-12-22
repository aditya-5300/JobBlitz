"""Offline reconnect tests. The fake browser has no network transport."""
import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests import test_naukri_session as fixture
from tests.test_naukri_session import response, state
from src.automation import naukri_login as login
from src.automation.naukri_session import NaukriSession


class Events:
    def __init__(self):
        self.events = {}

    def on(self, name, callback):
        self.events[name] = callback

    def emit(self, name, value):
        self.events[name](value)


class Window(Events):
    def __init__(self):
        super().__init__()
        self.browser = Events()
        self.pages = []
        self.storage_state = AsyncMock(return_value=state(-1))

    def tab(self, url="about:blank"):
        page = Tab(self, url)
        self.pages.append(page)
        if "page" in self.events:
            self.emit("page", page)
        return page


class Tab(Events):
    def __init__(self, window, url):
        super().__init__()
        self.window = window
        self.main_frame = object()
        self.url = url
        self.info = {}
        self.visits = []
        self.query_selector = AsyncMock(return_value=None)
        self.otp = None

    def is_closed(self):
        return self not in self.window.pages

    async def evaluate(self, script):
        return "Profile" if "innerText ||" in script else self.info

    async def goto(self, url, **kwargs):
        self.visits.append(url)
        self.url = url
        doc = response()
        doc.url = url
        doc.request = SimpleNamespace(resource_type="document")
        doc.frame = self.main_frame
        self.emit("response", doc)
        if self.otp and len(self.visits) == 1:
            self.otp()
        return doc


class ReconnectTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.NaukriSessionTests.setUp

    async def asyncSetUp(self):
        self.ctx = Window()
        self.page = self.ctx.tab()
        self.detail = {}
        self.identity = dict(profileId="fixture-id", email=self.email.upper())
        self.home = self.manager.config["profile_url"].replace("/profile", "/home")
        self.page.otp = lambda: setattr(self.page, "url", self.home)
        self.enterContext(patch.object(login, "POLL", 0.005))

    async def check(self, timeout=2, **kwargs):
        return (await login._check(self.page, self.ctx, self.manager.config, True, timeout,
                                   diagnostic=self.detail, expected=self.email, **kwargs))[0]

    async def test_otp_publishes_and_persists(self):
        self.page.info = self.identity
        browser = SimpleNamespace(new_context=AsyncMock(return_value=self.ctx), close=AsyncMock())
        self.ctx.new_page = AsyncMock(return_value=self.page)
        with patch.object(login, "async_playwright"), patch.object(login, "open_browser", AsyncMock(return_value=browser)):
            result = await self.manager.bootstrap_sso_session()
        browser.new_context.assert_awaited_once_with()
        self.assertTrue(result["authenticated"])
        self.assertEqual(NaukriSession(self.path).status()["status"], "valid")
        self.assertNotIn(self.email, str(result))

    async def test_delayed_identity_after_original_window(self):
        asyncio.get_running_loop().call_later(3.2, setattr, self.page, "info", self.identity)
        self.assertEqual(await self.check(6), "valid")
        self.assertEqual(len(self.page.visits), 2)

    async def test_multiple_tabs_ignores_untrusted(self):
        def otp():
            other = self.ctx.tab(self.home.replace("naukri.com", "naukri.com.invalid"))
            other.info = self.identity
            trusted = self.ctx.tab()
            trusted.info = self.identity
            asyncio.get_running_loop().call_later(.04, setattr, trusted, "url", self.home)
        self.page.otp = otp
        self.assertEqual(await self.check(), "valid")
        self.assertFalse(self.ctx.pages[1].visits)
        self.assertTrue(self.detail["tab_replaced"])

    async def test_replaced_tab_after_close(self):
        def replace():
            self.ctx.tab(self.home).info = self.identity
        def otp():
            self.ctx.pages.clear()
            asyncio.get_running_loop().call_later(.03, replace)
        self.page.otp = otp
        self.assertEqual(await self.check(), "valid")
        self.assertTrue(self.detail["tab_replaced"])

    async def test_browser_closed(self):
        self.page.otp = lambda: self.ctx.browser.emit("disconnected", None)
        self.assertEqual(await self.check(), "browser_closed")

    async def test_tab_closed(self):
        self.page.otp = self.ctx.pages.clear
        with patch.object(login, "REPLACEMENT_GRACE", .02):
            self.assertEqual(await self.check(), "tab_closed")

    async def test_unrelated_tab_cannot_extend_replacement_grace(self):
        def close_login():
            self.ctx.tab("about:blank")
            self.ctx.pages.remove(self.page)

        self.page.otp = close_login
        with patch.object(login, "REPLACEMENT_GRACE", .03):
            self.assertEqual(await self.check(.5), "tab_closed")
        self.assertEqual(self.detail["stage"], "replacement")
        self.assertFalse(self.ctx.pages[0].visits)
        self.ctx.storage_state.assert_not_awaited()

    async def test_cancel(self):
        signal = threading.Event()
        self.page.otp = signal.set
        self.assertEqual(await self.check(cancel=signal), "cancelled")
        self.ctx.storage_state.assert_not_awaited()

    async def test_overall_timeout(self):
        self.assertEqual(await self.check(.05), "timeout")
        self.ctx.storage_state.assert_not_awaited()

    async def test_missing_account(self):
        self.page.info = {"email": self.email}
        with patch.object(login, "READY_SECONDS", .05):
            self.assertEqual(await self.check(), "identity_missing")

    async def test_missing_or_masked_email(self):
        with patch.object(login, "READY_SECONDS", .05):
            for email in ("", "***" + self.email):
                self.page = self.ctx.tab()
                self.page.otp = lambda: setattr(self.page, "url", self.home)
                self.page.info = dict(self.identity, email=email)
                self.assertEqual(await self.check(), "email_missing")
                self.ctx.pages.clear()
        self.ctx.storage_state.assert_not_awaited()

    async def test_wrong_email(self):
        self.page.info = dict(self.identity, email="wrong" + self.email)
        self.assertEqual(await self.check(), "account_mismatch")
        self.ctx.storage_state.assert_not_awaited()

    async def test_wrong_bound_account(self):
        self.page.info = self.identity
        self.assertEqual(await self.check(account="different"), "account_mismatch")
        self.ctx.storage_state.assert_not_awaited()

    async def test_other_tab_denial_interrupts(self):
        blocked = SimpleNamespace(status=403, url=self.home, request=SimpleNamespace(resource_type="fetch"))
        asyncio.get_running_loop().call_later(.05, self.ctx.emit, "response", blocked)
        self.assertEqual(await self.check(), "access_denied")
        self.ctx.storage_state.assert_not_awaited()
        self.assertEqual(len(self.page.visits), 2)

    async def test_concurrent_verify_and_reconnect(self):
        from src.api import main
        gate = asyncio.Event()

        async def wait(*args):
            await gate.wait()
            return {"status": "test"}

        with patch.object(main, "safe_playwright_exec", side_effect=wait) as worker:
            request = main.SSOVerifyRequest(platform="NAUKRI")
            first = asyncio.create_task(main.run_sso_verify_api(request))
            await asyncio.sleep(0)
            try:
                self.assertEqual((await main.run_sso_verify_api(request))["status"], "already_running")
                result = await main.run_sso_bootstrap_api(main.SSOBootstrapRequest())
                self.assertEqual(result["status"], "already_running")
                self.assertEqual(worker.await_count, 1)
            finally:
                gate.set()
                await first
            self.assertFalse(main._active_sso_tasks)

    async def test_cancel_route_is_scoped_and_drains(self):
        from src.api import main
        gate = asyncio.Event()

        async def wait(fn, platform, timeout, signal):
            await gate.wait()
            self.assertTrue(signal.is_set())
            return {"status": "cancelled"}

        with patch.object(main, "safe_playwright_exec", side_effect=wait):
            await main.run_sso_bootstrap_api(main.SSOBootstrapRequest())
            task = main._active_sso_tasks[(self.store.uid, "naukri")]
            with patch.object(main, "user_id", return_value="other"):
                self.assertEqual((await main.cancel_naukri_reconnect())["status"], "idle")
            self.assertFalse(main._reconnect_cancel[self.store.uid].is_set())
            self.assertEqual((await main.cancel_naukri_reconnect())["status"], "cancelling")
            self.assertTrue(main._reconnect_cancel[self.store.uid].is_set())
            gate.set()
            await task
            self.assertNotIn(self.store.uid, main._reconnect_cancel)

    async def test_denied_during_teardown_prevents_publish(self):
        self.page.info = self.identity
        blocked = SimpleNamespace(status=403, url=self.home, request=SimpleNamespace(resource_type="fetch"))
        browser = SimpleNamespace(new_context=AsyncMock(return_value=self.ctx),
                                  close=AsyncMock(side_effect=lambda: self.ctx.emit("response", blocked)))
        self.ctx.new_page = AsyncMock(return_value=self.page)
        with patch.object(login, "async_playwright"), patch.object(login, "open_browser", AsyncMock(return_value=browser)):
            result = await self.manager.bootstrap_sso_session()
        self.assertEqual(result["status"], "access_denied")
        self.assertFalse(self.path.exists())

    async def test_failed_save_preserves_previous_state(self):
        from src.core.json_store import write_json_atomic
        self.path.write_text("{}")

        def fail_save(path, value):
            if path == self.path:
                raise PermissionError("private-value")
            write_json_atomic(path, value)

        self.page.info = self.identity
        browser = SimpleNamespace(new_context=AsyncMock(return_value=self.ctx), close=AsyncMock())
        self.ctx.new_page = AsyncMock(return_value=self.page)
        with patch.object(login, "async_playwright"), patch.object(login, "open_browser", AsyncMock(return_value=browser)), patch(
                "src.automation.naukri_session.write_json_atomic", side_effect=fail_save):
            result = await self.manager.bootstrap_sso_session()
        self.assertEqual(self.path.read_text(), "{}")
        self.assertEqual(result["status"], "save_failed")
        self.assertEqual(self.store.status()["stage"], "persistence")
        self.assertNotIn("private-value", str(result) + self.store.note.read_text())
