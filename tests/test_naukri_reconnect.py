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

    async def test_email_failure_labels_are_sanitized(self):
        for values, label in [
            ({}, "absent"), ({"email": " "}, "empty"),
            ({"email": "o***" + self.email[1:]}, "masked"),
            ({"email": {"unknown": self.email}}, "unsupported"),
            ({"email": "wrong" + self.email}, "mismatched"),
            ({"email": self.email, "emailId": "wrong" + self.email}, "conflicting"),
        ]:
            with self.subTest(label=label), patch.object(login, "READY_SECONDS", .06):
                self.page = self.ctx.tab()
                self.page.otp = lambda: setattr(self.page, "url", self.home)
                self.page.info = dict(values, profileId="fixture-id")
                result = await self.check()
                self.assertEqual(result, "account_mismatch" if label in ("conflicting", "mismatched") else "email_missing")
                self.assertEqual(self.detail["email_result"], label)
                self.store.record(self.store.snapshot()[0], result, **self.detail)
                self.assertEqual(self.store.status()["email_result"], label)
                self.assertNotIn(self.email, self.store.note.read_text())
                self.ctx.pages.clear()
        self.ctx.storage_state.assert_not_awaited()

    async def test_secondary_email_and_account_boundaries(self):
        self.page.info = {"profiles": [{"email": "wrong" + self.email},
                                      {"profileId": "fixture-id", "email": "", "emailId": self.email}]}
        self.assertEqual(await self.check(), "valid")
        self.assertEqual(self.detail["email_result"], "extracted")

    async def test_matching_email_without_identity_is_not_enough(self):
        self.page.info = {"fields": [self.email]}
        with patch.object(login, "READY_SECONDS", .04):
            self.assertEqual(await self.check(), "identity_missing")
        self.ctx.storage_state.assert_not_awaited()

    async def test_mixed_accounts_rejected(self):
        self.page.info = {"profiles": [self.identity, dict(self.identity, profileId="other")]}
        self.assertEqual(await self.check(), "account_mismatch")
        self.ctx.storage_state.assert_not_awaited()

    async def test_verified_contact_grid_offline(self):
        """Reconstruct the observed icon chains and visible text order, never a saved profile."""
        from playwright.async_api import async_playwright
        from src.automation.naukri_access import page_health, watch_account_responses
        icon = '<svg width="12" height="12" class="icon" aria-label="Verified"></svg>'
        phone = f'<div class="col"><div>Mobile</div><span>{icon}</span></div>'
        def contact(value):
            return f'<div class="col">{value}<div class="verified"><span>{icon}</span></div></div>'

        def grid(*values):
            return '<div class="row">' + phone + ''.join(map(contact, values)) + '</div>'

        other = 'recruiter' + self.email
        noise = f'<div class="email">{other}</div><aside class="user-email">{other}</aside>'
        profile = self.manager.config["profile_url"]
        async with async_playwright() as pw:
            browser = await pw.chromium.launch()
            ctx = await browser.new_context(service_workers="block", offline=True)
            page = await ctx.new_page()
            watch_account_responses(page)

            async def route(r):
                if r.request.url != profile:
                    return await r.abort()
                await r.fulfill(content_type="text/html", body=(
                    '<body>Profile<script>window.__INITIAL_STATE__={user:{profileId:"fixture"}};</script>'
                    + noise + '<main></main>'))
            await ctx.route("**/*", route)
            await page.goto(profile)
            for markup, label in [
                ("", "absent"), (grid(""), "empty"),
                (grid("a***" + self.email[1:]), "masked"),
                (grid("Contact " + self.email), "unsupported"),
                (grid(self.email, other), "conflicting"),
                (grid(f'<article>{other}</article>'), "unsupported"),
                (grid(f'<span class="recruiter">{other}</span>'), "unsupported"),
                (grid(f'<div style="opacity:0">{other}</div>'), "unsupported"),
                (grid(f'<div><a>{other}</a></div>'), "unsupported"),
                (grid(f'<div><b class="recruiter">{other}</b></div>'), "unsupported"),
                (grid(self.email).replace('<div class="verified">', f'<div class="verified">{other}'), "conflicting"),
                ('<div class="row">' + phone + '<section><div class="row">' +
                 contact(other) + '</div></section></div>', "unsupported"),
                (grid(self.email, self.email.upper()), "extracted"),
                (grid('<span hidden>' + self.email + '</span>'), "unsupported"),
                ('<article>' + grid(other) + '</article>', "unsupported"),
                ('<div class="row">' + contact(other) + '</div>', "unsupported"),
                (grid('<span><strong>' + self.email.upper() + '</strong></span>'), "extracted"),
            ]:
                with self.subTest(label=label):
                    await page.locator("main").evaluate("(el,html)=>el.innerHTML=html", markup)
                    result = await page_health(page)
                    self.assertEqual(page._naukri_email_result, label)
                    if label == "conflicting":
                        self.assertEqual(result["reason"], "account_mismatch")
                    else:
                        self.assertEqual(page._naukri_identity[0], self.email if label == "extracted" else "")

            for markup, rejection in [
                ('<div class="row">' + contact(other) + '</div>', "contact_pair_not_found"),
                (grid(other).replace('<div class="verified"><span>', '<div class="verified"><b>')
                 .replace('</svg></span></div></div>', '</svg></b></div></div>'), "unexpected_parent_structure"),
                (grid(other).replace('class="col"', 'class="col" hidden', 1), "visibility_check_failed"),
                (grid(other).replace('class="col"', 'class="col recruiter"', 1), "value_container_rejected"),
                (grid(f'<button>{other}</button>'), "value_container_rejected"),
                (grid(f'<span hidden>{other}</span>'), "visibility_check_failed"),
                (grid(f'<p>{other}</p>'), "unsupported_element_type"),
                (grid('Contact ' + other), "unsupported_email_format"),
            ]:
                with self.subTest(rejection=rejection):
                    await page.locator("main").evaluate("(el,html)=>el.innerHTML=html", markup)
                    await page_health(page)
                    self.assertEqual(page._naukri_contact_rejections, (rejection,))
                    self.assertEqual(page._naukri_email_result, "unsupported")
                    self.assertFalse(page._naukri_identity[0])

            # Visibility sub-checks report exact role and failed conditions without PII.
            await page.locator("main").evaluate(
                "(el,html)=>el.innerHTML=html",
                grid(f'<span aria-hidden="true" style="opacity:0">{other}</span>'),
            )
            await page_health(page)
            self.assertEqual(page._naukri_contact_rejections, ("visibility_check_failed",))
            self.assertEqual(
                page._naukri_visibility_details,
                ("value_node:aria_hidden", "value_node:style_opacity"),
            )

            # Visible email container with a hidden child succeeds without reading hidden text.
            await page.locator("main").evaluate(
                "(el,html)=>el.innerHTML=html",
                grid(f'<span>{self.email}<span aria-hidden="true" style="display:none">{other}</span></span>'),
            )
            self.assertTrue((await page_health(page))["healthy"])
            self.assertEqual(page._naukri_identity[0], self.email)
            self.assertIn("value_node:skipped_hidden_child", page._naukri_visibility_details)

            # Hidden parent / hidden email with no visible one / two visible emails / non-email sibling must fail.
            for markup, expected_label in [
                (grid(f'<div style="display:none"><span>{other}</span></div>'), "unsupported"),
                (grid(f'<span hidden>{other}</span><span aria-hidden="true" style="display:none">{other}</span>'), "unsupported"),
                (
                    f'<div class="row"><div class="col"><span>9999999999<span class="icon" aria-label="Verified"></span></span></div></div>'
                    f'<div class="row"><div class="col">'
                    f'<div class="verified"><span>{self.email}</span><span><svg class="icon" aria-label="Verified"></svg></span></div>'
                    f'<div class="verified"><span>{other}</span><span><svg class="icon" aria-label="Verified"></svg></span></div>'
                    f'</div></div>',
                    "conflicting",
                ),
                (grid("<span>Primary Email</span>"), "unsupported"),
            ]:
                await page.locator("main").evaluate("(el,html)=>el.innerHTML=html", markup)
                res = await page_health(page)
                self.assertEqual(page._naukri_email_result, expected_label)
                if expected_label == "conflicting":
                    self.assertFalse(res["healthy"])
                else:
                    self.assertFalse(page._naukri_identity[0])

            # Delayed nested contact on the trusted document, followed by atomic publication.
            await page.locator("main").evaluate(
                "(el,html)=>{el.innerHTML=''; setTimeout(()=>el.innerHTML=html, 180)}",
                grid('<span><b>' + self.email + '</b></span>'))
            await ctx.add_cookies([dict(name="nauk_at", value="fixture", url=profile)])
            attempt = login._Attempt(ctx, page, self.email, None, asyncio.Event())
            reason, code, snapshot, identity = await login._read_profile(attempt, page, self.manager.config, True)
            self.assertEqual((reason, code, attempt.email_result), ("valid", 200, "extracted"))
            self.assertEqual(self.store.record(self.store.snapshot()[0], reason, state=snapshot,
                                               identity=identity, http_status=code), "valid")
            self.assertTrue(NaukriSession(self.path).status()["authenticated"])
            await browser.close()

    async def test_conflicting_dashboard_responses(self):
        from src.automation.naukri_access import _api_problem

        def reply(data):
            return SimpleNamespace(status=200, headers={"content-type": "application/json"},
                                   url="/users/self/dashboard", json=AsyncMock(return_value=data))

        for conflict in (dict(self.identity, email="other" + self.email),
                         dict(self.identity, profileId="foreign")):
            page = SimpleNamespace(_naukri_checks=[reply(self.identity), reply({"profileId": "fixture-id"}),
                                                    reply(conflict)])
            self.assertEqual(await _api_problem(page), "account_mismatch")
            self.assertEqual(await _api_problem(page), "account_mismatch")

    async def test_only_fixed_contact_diagnostics_are_persisted(self):
        import json
        self.store.record(self.store.snapshot()[0], "email_missing", email_result="unsupported",
                          contact_rejections=[self.email, "visibility_check_failed", None, {}])
        self.assertEqual(self.store.status()["contact_rejections"], ["visibility_check_failed"])
        self.assertNotIn(self.email, self.store.note.read_text())
        note = json.loads(self.store.note.read_text())
        for malformed in (None, 42, [[], {}], self.email):
            self.store.note.write_text(json.dumps(dict(note, contact_rejections=malformed)))
            self.assertEqual(self.store.status()["contact_rejections"], [])
