"""One explicit, visible Naukri sign-in or verification. No credential handling."""
import asyncio
import sys
from contextlib import suppress
from time import monotonic
from urllib.parse import urlparse

from playwright.async_api import TimeoutError as NavigationTimeout, async_playwright

from src.core.locks import try_user_execution
from src.core.logger import logger
from src.automation.naukri_access import page_health, response_problem, watch_account_responses
from src.automation.naukri_session import MESSAGES, NaukriSession, cookie_status


async def open_browser(playwright, headless):
    options = {"headless": headless}
    if sys.platform == "win32":
        options["channel"] = "msedge"
    return await playwright.chromium.launch(**options)


def _trusted(url):
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.netloc.lower() in ("www.naukri.com", "naukri.com")


READY_SECONDS = 30
POLL = 0.25
REPLACEMENT_GRACE = 3


def _landing(page):
    return _trusted(page.url) and urlparse(page.url).path.startswith(("/mnjuser/", "/mynaukri/", "/homepage"))


def _profile(page):
    return _trusted(page.url) and urlparse(page.url).path.rstrip("/") == "/mnjuser/profile"


class _Attempt:
    def __init__(self, context, page, expected, account, denied):
        self.context = context
        self.original = page
        self.expected = expected
        self.email_result = None
        self.contact_rejections = ()
        self.visibility_details = ()
        self.account = account
        self.ready_until = None
        self.stage = "login"
        self.replaced = False
        self.denied = denied
        self.closed = asyncio.Event()
        watch_account_responses(page)
        context.on("page", watch_account_responses)
        context.on("response", self.observe)
        context.on("close", self.disconnect)
        if context.browser:
            context.browser.on("disconnected", self.disconnect)

    def disconnect(self, *_):
        self.closed.set()

    def observe(self, response):
        if (response.status == 403 and _trusted(response.url)
                and response.request.resource_type in ("document", "xhr", "fetch")):
            self.denied.set()

    async def landing(self, page):
        lost = None
        while True:
            pages = [p for p in self.context.pages if not p.is_closed()]
            candidates = [p for p in pages if _landing(p)]
            if candidates:
                chosen = next((p for p in candidates if _profile(p)), candidates[-1])
                self.replaced |= chosen is not self.original
                return chosen
            if page.is_closed():
                self.stage = "replacement"
                lost = lost or monotonic()
                if monotonic() - lost >= REPLACEMENT_GRACE:
                    return None
            await asyncio.sleep(POLL)


def _fail(reason, code=None):
    return reason, code, None, None


async def _read_profile(attempt, page, config, interactive):
    attempt.stage = "profile"
    if not interactive or not _profile(page) or not vars(page).get("_naukri_document"):
        response = await page.goto(config["profile_url"], wait_until="domcontentloaded", timeout=45000)
    else:
        response = vars(page).get("_naukri_document")
    code = response.status if response else None
    issue = response_problem(response)
    if issue:
        return _fail(issue, code)
    if not _profile(page):
        attempt.stage = "trusted_url"
    missing = "profile_timeout"
    try:
        attempt.ready_until = attempt.ready_until or monotonic() + READY_SECONDS
        async with asyncio.timeout(max(0, attempt.ready_until - monotonic())):
            while True:
                if page.is_closed():
                    return _fail("tab_closed")
                if attempt.account:
                    page._naukri_expected = attempt.account
                health = await page_health(page)
                attempt.email_result = vars(page).get("_naukri_email_result")
                attempt.contact_rejections = page._naukri_contact_rejections
                attempt.visibility_details = vars(page).get("_naukri_visibility_details", ())
                if attempt.email_result == "conflicting":
                    attempt.stage = "email"
                if page.is_closed() and health["reason"] == "network_error":
                    return _fail("tab_closed")
                if health["reason"] not in ("ok", "auth_unverified", "invalid_response"):
                    return _fail(health["reason"], code)
                if not _profile(page):
                    attempt.stage = "trusted_url"
                    return _fail("untrusted_url", code)
                if health["healthy"]:
                    email, account = page._naukri_identity
                    attempt.stage = "email"
                    if email and account:
                        if not attempt.expected:
                            return _fail("owner_missing", code)
                        if email.strip().casefold() != attempt.expected:
                            attempt.email_result = "mismatched"
                            return _fail("account_mismatch", code)
                        break
                    missing = "email_missing"
                else:
                    attempt.stage = "identity" if health["reason"] == "auth_unverified" else "profile"
                    missing = "identity_missing" if attempt.stage == "identity" else "profile_timeout"
                await asyncio.sleep(POLL)
    except TimeoutError:
        return _fail(missing, code)

    attempt.stage = "cookies"
    identity = page._naukri_identity
    state = await attempt.context.storage_state()
    if vars(page).get("_naukri_document") is not response or not _profile(page):
        return _fail("invalid_response", code)
    final = await page_health(page)
    attempt.contact_rejections = page._naukri_contact_rejections
    attempt.visibility_details = vars(page).get("_naukri_visibility_details", ())
    attempt.email_result = vars(page).get("_naukri_email_result")
    if not _profile(page) or vars(page).get("_naukri_document") is not response:
        return _fail("invalid_response", code)
    if not final["healthy"]:
        return _fail(final["reason"], code)
    if page.is_closed():
        return _fail("tab_closed")
    if identity != page._naukri_identity:
        if page._naukri_identity[0] and identity[0] != page._naukri_identity[0]:
            attempt.email_result = "mismatched"
        return _fail("account_mismatch", code)
    return "valid", code, state, identity


async def _navigate(attempt, config, interactive):
    page = attempt.original
    attempt.stage = "trusted_url"
    profile, login = config["profile_url"], config["login_url"]
    if not (_trusted(profile) and _trusted(login)) or urlparse(profile).path.rstrip("/") != "/mnjuser/profile":
        return _fail("untrusted_url")
    if interactive:
        if urlparse(login).path.rstrip("/") != "/nlogin/login":
            return _fail("untrusted_url")
        attempt.stage = "login"
        try:
            response = await page.goto(login, wait_until="domcontentloaded", timeout=45000)
        except Exception:
            if not page.is_closed():
                raise
        else:
            issue = response_problem(response)
            if issue:
                return _fail(issue, response.status if response else None)
    while True:
        if interactive:
            page = await attempt.landing(page)
            if page is None:
                return _fail("tab_closed")
        try:
            if attempt.denied.is_set():
                return _fail("access_denied", 403)
            result = await _read_profile(attempt, page, config, interactive)
        except Exception:
            if not page.is_closed():
                raise
            result = _fail("tab_closed")
        if not interactive or result[0] != "tab_closed":
            return result


async def _check(page, context, config, interactive, timeout, *, expected, account=None,
                 cancel=None, diagnostic=None, denied=None):
    attempt = _Attempt(context, page, expected, account, denied or asyncio.Event())
    task = asyncio.create_task(_navigate(attempt, config, interactive))
    stop = asyncio.create_task(attempt.denied.wait())
    deadline = monotonic() + min(timeout, 300)
    try:
        while True:
            if attempt.denied.is_set():
                return _fail("access_denied", 403)
            if cancel and cancel.is_set():
                return _fail("cancelled")
            if attempt.closed.is_set():
                return _fail("browser_closed")
            left = deadline - monotonic()
            if left <= 0:
                return _fail("timeout")
            if task.done():
                try:
                    return task.result()
                except NavigationTimeout:
                    return _fail("profile_timeout" if attempt.stage == "profile" else "network_error")
            await asyncio.wait((task, stop), timeout=min(left, POLL), return_when=asyncio.FIRST_COMPLETED)
    finally:
        task.cancel()
        stop.cancel()
        await asyncio.gather(task, stop, return_exceptions=True)
        if diagnostic is not None:
            diagnostic.update(stage=attempt.stage, tab_replaced=attempt.replaced,
                              email_result=attempt.email_result, contact_rejections=attempt.contact_rejections,
                              visibility_details=attempt.visibility_details)


async def authenticate(manager, *, interactive, timeout=300, cancel=None):
    session = NaukriSession(manager.state_file)
    with try_user_execution(session.uid, "naukri_verification") as acquired:
        if not acquired:
            return _result("already_running", interactive, None, {})
        return await _authenticate(manager, session, interactive, timeout, cancel)


def _result(reason, interactive, code, diagnostic):
    return {"platform": "naukri", "status": "success" if interactive and reason == "valid" else reason,
            "authenticated": reason == "valid", "message": MESSAGES[reason], "http_status": code, **diagnostic}


async def _authenticate(manager, session, interactive, timeout, cancel):
    revision, active, note = session.snapshot()
    meta = active.get("_verified") or {}
    candidate = note.get("pending", active) if note.get("generation") == meta.get("generation") else active
    reason = cookie_status(candidate)
    code = state = identity = None
    denied = asyncio.Event()
    diagnostic = {"stage": "cookies", "tab_replaced": False}
    try:
        if interactive or reason in ("current", "session_partial"):
            diagnostic["stage"] = "browser"
            async with async_playwright() as pw:
                browser = await open_browser(pw, headless=False)
                try:
                    context = await browser.new_context(**(
                        {} if interactive else {"storage_state": session.storage(candidate)}))
                    reason, code, state, identity = await _check(
                        await context.new_page(), context, manager.config, interactive, timeout,
                        expected=session.email(), account=meta.get("account"), cancel=cancel,
                        diagnostic=diagnostic, denied=denied)
                finally:
                    with suppress(Exception):
                        await browser.close()
    except Exception:
        reason = "network_error"
    if denied.is_set():
        reason, code = "access_denied", 403
    elif cancel and cancel.is_set() and reason != "access_denied":
        reason = "cancelled"
    if reason == "valid":
        diagnostic["stage"] = "persistence"
    visibility_details = diagnostic.pop("visibility_details", ())
    try:
        reason = session.record(revision, reason, state=state, identity=identity, http_status=code, **diagnostic)
    except Exception:
        reason = "save_failed"
        with suppress(Exception):
            reason = session.record(revision, reason, http_status=code, **diagnostic)
    if reason == "valid":
        diagnostic["stage"] = "saved"
    elif reason in ("session_partial", "session_expired", "session_missing", "cookie_invalid") and diagnostic["stage"] == "persistence":
        diagnostic["stage"] = "cookies"
    logger.info("[NAUKRI-AUTH] mode={} stage={} result={} http={} switched_tab={} email_result={} rejections={} visibility={}",
                "reconnect" if interactive else "verify", diagnostic["stage"], reason, code,
                diagnostic["tab_replaced"], diagnostic.get("email_result"), diagnostic.get("contact_rejections", ()),
                visibility_details)
    return _result(reason, interactive, code, diagnostic)
