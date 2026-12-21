"""Evidence checks shared by Naukri navigation, SSO and application workflows."""
import re
from urllib.parse import urlparse

NO_NAVIGATION = object()


def problem(reason):
    return {"healthy": False, "reason": reason, "message": {
        "access_denied": "Naukri denied access. Session and quota are unverified.",
        "session_expired": "Naukri requires sign-in. Reconnect through SSO.",
        "challenge": "Naukri requires manual verification.",
        "rate_limited": "Naukri is rate limiting requests.",
        "network_error": "Naukri could not be reached.",
        "invalid_response": "Naukri returned an invalid or unexpected response.",
        "auth_unverified": "No positive evidence of an authenticated Naukri account.",
    }[reason]}


def response_problem(response, *, api=False):
    if response is None:
        return "invalid_response"
    status = response.status
    if status in (401, 403, 429):
        return {401: "session_expired", 403: "access_denied", 429: "rate_limited"}[status]
    if status != 200:
        return "network_error" if isinstance(status, int) and status >= 500 else "invalid_response"
    mime = response.headers.get("content-type", "").lower().split(";")[0].strip()
    if mime not in (("application/json",) if api else ("text/html", "application/xhtml+xml")):
        return "invalid_response"
    return None


def watch_account_responses(page):
    """Observe the site's own requests. Do not probe private endpoints or retry denials."""
    if not isinstance(getattr(page, "_naukri_checks", None), list):
        page._naukri_checks = []

        def observe(response):
            url = urlparse(response.url)
            if url.hostname not in ("naukri.com", "www.naukri.com") or url.scheme != "https":
                return
            if response.request.resource_type in ("xhr", "fetch") and any(
                key in url.path for key in ("/users/self/dashboard", "/applyapi/v5/history")
            ):
                page._naukri_checks.append(response)
            elif response.request.resource_type == "document" and response.frame == page.main_frame:
                page._naukri_document = response

        if callable(getattr(page, "on", None)):
            page.on("response", observe)


async def _api_problem(page):
    pending = getattr(page, "_naukri_checks", None)
    if not isinstance(pending, list):
        return None
    while pending:
        response = pending[0]
        reason = response_problem(response, api=True)
        if reason:
            return reason
        try:
            data = await response.json()
        except Exception:
            return "invalid_response"
        if "/users/self/dashboard" in response.url:
            from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
            if not NaukriAutoApplyEngine._extract_account_id_from_payload(data):
                return "invalid_response"
        elif not (isinstance(data, list) or (isinstance(data, dict) and any(
            isinstance(data.get(k), list) for k in ("applyDetails", "jobs", "data", "applies", "jobList", "history")
        ))):
            return "invalid_response"
        pending.pop(0)
    return None


async def page_health(page, response=NO_NAVIGATION, *, history_evidence=False):
    """Require affirmative account evidence. Never infer expiry from an edge denial."""
    try:
        url = urlparse(page.url or "")
        if url.scheme in ("chrome-error", "about", ""):
            return problem("network_error")
        if url.scheme != "https" or url.hostname not in ("www.naukri.com", "naukri.com"):
            return problem("invalid_response")
        path = url.path.lower()
        if re.search(r"/(?:n?login|sign-?in)(?:/|$)", path):
            return problem("session_expired")
        if any(x in path for x in ("/captcha", "/challenge", "/verify-otp")):
            return problem("challenge")
        if response is NO_NAVIGATION:
            response = vars(page).get("_naukri_document", NO_NAVIGATION)
        if response is not NO_NAVIGATION:
            issue = response_problem(response)
            if issue:
                return problem(issue)
        api_error = await _api_problem(page)
        if api_error:
            return problem(api_error)
        body = await page.evaluate("() => document.body?.innerText || ''")
        if not isinstance(body, str) or (not body.strip() and not history_evidence):
            return problem("invalid_response")
        text = body.lower()
        if any(x in text for x in ("err_name_not_resolved", "err_timed_out", "err_connection_",
                                   "site can’t be reached", "site can't be reached", "502 bad gateway", "503 service unavailable")):
            return problem("network_error")
        if any(x in text for x in ("access denied", "permission to access", "403 forbidden", "request blocked", "edgesuite.net")):
            return problem("access_denied")
        if any(x in text for x in ("verify you are human", "verify you're human", "captcha", "unusual traffic",
                                   "security check required", "checking your browser", "enter otp")):
            return problem("challenge")
        if "too many requests" in text:
            return problem("rate_limited")
        if await page.query_selector("#usernameField:visible, input[placeholder*='Email ID / Username']:visible, input[type=password]:visible"):
            return problem("session_expired")
        if await page.query_selector("iframe[src*='captcha']:visible, input[autocomplete='one-time-code']:visible"):
            return problem("challenge")
        nav = await page.query_selector(".nI-gNb-drawer:visible, a[href*='mnjuser/profile']:visible, img.user-img:visible")
        # Current document state only. Local storage and saved cookies can outlive login.
        if not nav and await page.evaluate("""() => {
            const s = window.__INITIAL_STATE__ || window.__NUXT__ || {};
            const u = s.user || s.userDetails || s.profile || {};
            return !!(u.profileId || u.resId || u.userId || u.encId);
        }""") is not True:
            return problem("auth_unverified")
        return {"healthy": True, "reason": "ok", "message": "Authenticated."}
    except Exception:
        return problem("network_error")
