"""One explicit, visible Naukri sign-in or verification. No credential handling."""
import asyncio
import sys
from contextlib import suppress
from urllib.parse import urlparse

from playwright.async_api import async_playwright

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


async def _check(page, context, config, interactive, timeout):
    watch_account_responses(page)
    profile = config["profile_url"]
    login = config["login_url"]
    if not (_trusted(profile) and _trusted(login)) or urlparse(profile).path.rstrip("/") != "/mnjuser/profile":
        return "invalid_response", None, None, None
    if interactive:
        if urlparse(login).path.rstrip("/") != "/nlogin/login":
            return "invalid_response", None, None, None
        response = await page.goto(login, wait_until="domcontentloaded", timeout=45000)
        issue = response_problem(response)
        if issue:
            return issue, response.status if response else None, None, None
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline and not page.is_closed():
            if getattr(page, "_naukri_denied", False):
                return "access_denied", 403, None, None
            if _trusted(page.url) and urlparse(page.url).path.startswith(("/mnjuser/", "/mynaukri/", "/homepage")):
                break
            await asyncio.sleep(0.5)
        else:
            return "timeout", None, None, None
    if not interactive or urlparse(page.url).path.rstrip("/") != "/mnjuser/profile":
        response = await page.goto(profile, wait_until="domcontentloaded", timeout=45000)
    else:
        response = getattr(page, "_naukri_document", None)
    code = response.status if response else None
    issue = response_problem(response)
    if issue:
        return issue, code, None, None
    for _ in range(12):
        if getattr(page, "_naukri_denied", False):
            return "access_denied", 403, None, None
        health = await page_health(page)
        if health["healthy"] and all(page._naukri_identity):
            break
        if health["reason"] not in ("ok", "auth_unverified", "invalid_response"):
            return health["reason"], code, None, None
        await asyncio.sleep(0.25)
    if not health["healthy"]:
        return health["reason"], code, None, None
    if not _trusted(page.url) or urlparse(page.url).path.rstrip("/") != "/mnjuser/profile":
        return "auth_unverified", code, None, None
    identity = getattr(page, "_naukri_identity", None)
    if not identity or not all(identity):
        return "auth_unverified", code, None, None
    state = await context.storage_state()
    if getattr(page, "_naukri_denied", False):
        return "access_denied", 403, None, None
    if vars(page).get("_naukri_document") is not response or not _trusted(page.url) or urlparse(page.url).path.rstrip("/") != "/mnjuser/profile":
        return "invalid_response", code, None, None
    final = await page_health(page)
    if not final["healthy"]:
        return final["reason"], code, None, None
    if identity != page._naukri_identity:
        return "account_mismatch", code, None, None
    return "valid", code, state, identity


async def authenticate(manager, *, interactive, timeout=300):
    session = NaukriSession(manager.state_file)
    revision, active, note = session.snapshot()
    candidate = active
    if note.get("generation") == (active.get("_verified") or {}).get("generation"):
        candidate = note.get("pending", active)
    reason = cookie_status(candidate)
    code = state = identity = browser = None
    try:
        if interactive or reason in ("current", "session_partial"):
            async with async_playwright() as pw:
                browser = await open_browser(pw, headless=False)
                try:
                    context = await browser.new_context(**(
                        {} if interactive else {"storage_state": session.storage(candidate)}))
                    reason, code, state, identity = await _check(
                        await context.new_page(), context, manager.config, interactive, timeout)
                finally:
                    with suppress(Exception):
                        await browser.close()
        reason = session.record(revision, reason, state=state, identity=identity, http_status=code)
    except Exception:
        reason = "network_error"
        with suppress(Exception):
            reason = session.record(revision, reason)
    return {"platform": "naukri", "status": "success" if interactive and reason == "valid" else reason,
            "authenticated": reason == "valid", "message": MESSAGES[reason], "http_status": code}
