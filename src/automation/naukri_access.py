"""Evidence checks shared by Naukri navigation, SSO and application workflows."""
import hashlib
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
        "account_mismatch": "Account identity changed. Reconnect manually.",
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

        requests = set()

        def started(request):
            if request.resource_type in ("xhr", "fetch"):
                requests.add(request)

        def finished(request):
            requests.discard(request)

        def observe(response):
            url = urlparse(response.url)
            if url.hostname not in ("naukri.com", "www.naukri.com") or url.scheme != "https":
                return
            if response.status == 403 and response.request.resource_type in ("document", "xhr", "fetch"):
                page._naukri_denied = True
                record = vars(page).get("_naukri_reject")
                if record:
                    record("access_denied", 403)
            if response.request.resource_type in ("xhr", "fetch") and any(
                key in url.path for key in ("/users/self/dashboard", "/applyapi/v5/history")
            ):
                if response.request in requests and response.frame == page.main_frame:
                    page._naukri_checks.append(response)
            elif response.request.resource_type == "document" and response.frame == page.main_frame:
                requests.clear()
                page._naukri_checks = []
                page._naukri_document = response
                page._naukri_dashboard = None
                page._naukri_identity = None

        if callable(getattr(page, "on", None)):
            page.on("request", started)
            page.on("response", observe)
            page.on("requestfinished", finished)
            page.on("requestfailed", finished)


def _account_id(info):
    key = next((info.get(k) for k in ("profileId", "resId", "userId", "encId") if info.get(k)), "")
    if type(key) not in (str, int) or not str(key).strip():
        return ""
    return hashlib.sha256(str(key).strip().encode()).hexdigest()


CONTACT_REJECTIONS = frozenset({
    "contact_pair_not_found", "unexpected_parent_structure", "value_container_rejected",
    "visibility_check_failed", "unsupported_element_type", "unsupported_email_format",
})


def contact_rejections(values):
    """Only pass fixed reason codes across the diagnostic boundary."""
    if not isinstance(values, (tuple, list, set, frozenset)):
        return []
    return sorted({v for v in values if isinstance(v, str) and v in CONTACT_REJECTIONS})


VISIBILITY_DETAILS = frozenset(
    f"{role}:{check}"
    for role in ("marker", "peer", "text_parent", "value_node")
    for check in (
        "no_rects",
        "hidden_attr",
        "aria_hidden",
        "inert",
        "style_visibility",
        "style_opacity",
        "style_display",
        "style_content_visibility",
    )
) | frozenset({"value_node:skipped_hidden_child"})


def visibility_details(values):
    """Only pass fixed visibility role:subcheck codes across the diagnostic boundary."""
    if not isinstance(values, (tuple, list, set, frozenset)):
        return []
    return sorted({v for v in values if isinstance(v, str) and v in VISIBILITY_DETAILS})


# Only inspect the authenticated profile contact controls. The two verification
# icons have different wrappers. Never use a generic .email or search body text.
_PROFILE_FIELDS = r"""() => {
    const states = [window.__INITIAL_STATE__, window.__NUXT__].filter(Boolean);
    const profiles = [];
    for (const state of states) {
        for (const u of [state.user, state.userDetails, state.dashBoard, state.profile]) {
            if (!u || typeof u !== 'object') continue;
            profiles.push({profileId:u.profileId, resId:u.resId, userId:u.userId,
                           encId:u.encId, email:u.email, emailId:u.emailId});
        }
    }
    const fields = [];
    const result = {profiles, fields, rejections:[], visibility_details:[]};
    const reject = reason => {
        if (!result.rejections.includes(reason)) result.rejections.push(reason);
    };
    const recordVis = (role, check) => {
        if (!role) return;
        const code = role + ':' + check;
        if (!result.visibility_details.includes(code)) result.visibility_details.push(code);
    };
    if (!/^\/mnjuser\/profile\/?$/.test(location.pathname)) return result;

    const excluded = 'article,aside,footer,button,a,input,textarea,select,form,[contenteditable],' +
        '[role="dialog"],[role="link"],[role="button"],[onclick],[class*="recruit" i],' +
        '[id*="recruit" i],[class*="contact-card" i],[class*="contactCard" i],[class*="employer" i]';
    const visible = (e, role=null) => {
        let ok = true;
        if (!e.getClientRects().length) { recordVis(role, 'no_rects'); ok = false; }
        if (e.closest('[hidden]')) { recordVis(role, 'hidden_attr'); ok = false; }
        if (e.closest('[aria-hidden="true"]')) { recordVis(role, 'aria_hidden'); ok = false; }
        if (e.closest('[inert]')) { recordVis(role, 'inert'); ok = false; }
        for (let node = e; node; node = node.parentElement) {
            const style = getComputedStyle(node);
            if (style.visibility !== 'visible') { recordVis(role, 'style_visibility'); ok = false; }
            if (Number(style.opacity) === 0) { recordVis(role, 'style_opacity'); ok = false; }
            if (style.display === 'none') { recordVis(role, 'style_display'); ok = false; }
            if (style.contentVisibility === 'hidden') { recordVis(role, 'style_content_visibility'); ok = false; }
        }
        return ok;
    };
    const icon = '.icon[aria-label="Verified"]';
    const phone = [...document.querySelectorAll('div.row > div.col > span > ' + icon)];
    const preceding = marker => {
        const row = marker.closest('div.row');
        return phone.filter(p => {
            const peer = p.closest('div.row');
            return row && (peer === row || peer === row.previousElementSibling) &&
                   (p.compareDocumentPosition(marker) & Node.DOCUMENT_POSITION_FOLLOWING);
        });
    };
    const mail = document.querySelectorAll('div.row > div.col > div.verified > span > ' + icon);
    const previous = e => {
        let p = e.previousSibling;
        while (p && (p.nodeType === Node.COMMENT_NODE ||
               (p.nodeType === Node.TEXT_NODE && !p.nodeValue.trim()))) p = p.previousSibling;
        return p;
    };
    const collect = (value, allowPush=true) => {
        if (value.nodeType === Node.TEXT_NODE) {
            if (visible(value.parentElement, 'text_parent')) {
                if (allowPush) fields.push(value.nodeValue.trim());
            } else reject('visibility_check_failed');
            return;
        }
        if (value.nodeType !== Node.ELEMENT_NODE) return reject('unsupported_element_type');
        let structOk = true;
        for (const node of [value, ...value.querySelectorAll('*')]) {
            if (node.matches(excluded)) { reject('value_container_rejected'); structOk = false; }
            else if (!node.matches('div,span,strong,b,em,i,small,bdi,wbr')) { reject('unsupported_element_type'); structOk = false; }
        }
        if (!visible(value, 'value_node')) {
            reject('visibility_check_failed');
            return;
        }
        const parts = [];
        let sawHiddenChild = false;
        const walk = node => {
            if (node.nodeType === Node.TEXT_NODE) {
                if (!node.nodeValue.trim()) return;
                if (visible(node.parentElement, 'value_node')) parts.push(node.nodeValue);
                else sawHiddenChild = true;
                return;
            }
            if (node.nodeType !== Node.ELEMENT_NODE) return;
            if (!visible(node, 'value_node')) {
                sawHiddenChild = true;
                return;
            }
            for (const child of node.childNodes) walk(child);
        };
        walk(value);
        if (sawHiddenChild) recordVis('value_node', 'skipped_hidden_child');
        const text = parts.join('').trim();
        if (!text) {
            reject('visibility_check_failed');
            return;
        }
        if (structOk && allowPush) fields.push(text);
    };
    if (!mail.length) {
        for (const candidate of document.querySelectorAll('div.row > div.col div.verified ' + icon)) {
            if (visible(candidate) && !candidate.closest(excluded) &&
                    preceding(candidate).some(p => visible(p) && !p.closest(excluded))) {
                reject('unexpected_parent_structure');
            }
        }
    }
    for (const marker of mail) {
        const markerVis = visible(marker, 'marker');
        if (!markerVis) reject('visibility_check_failed');
        const badge = marker.parentElement;
        const verified = badge.parentElement;
        const peers = preceding(marker);
        const peerVisOk = peers.some(p => visible(p, 'peer') && !p.closest(excluded));
        if (peers.some(p => !visible(p, 'peer'))) reject('visibility_check_failed');
        const pairAllowed = markerVis && peerVisOk && !marker.closest(excluded);
        if (!pairAllowed) {
            if (!peers.length) reject('contact_pair_not_found');
            if (marker.closest(excluded) || peers.some(p => p.closest(excluded))) reject('value_container_rejected');
        }
        const values = [previous(badge), previous(verified)].filter(Boolean);
        if (!values.length && pairAllowed) fields.push('');
        values.forEach(v => collect(v, pairAllowed));
    }
    return result;
}"""


def _email_evidence(values, rejections):
    """Return only complete addresses. Never reconstruct obfuscated text."""
    emails = set()
    masked = empty = False
    for value in values:
        if not isinstance(value, str):
            rejections.add("unsupported_email_format")
            continue
        value = value.strip()
        if not value:
            empty = True
        elif re.search(r"[*•●…#]|\.{2,}", value):
            masked = True
        elif (not value.isascii() or not re.fullmatch(
                r"[a-zA-Z0-9_+%'-]+(?:\.[a-zA-Z0-9_+%'-]+)*@"
                r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}", value)):
            rejections.add("unsupported_email_format")
        else:
            emails.add(value.casefold())
    if len(emails) > 1:
        return "", "conflicting"
    if emails:
        return emails.pop(), "extracted"
    return "", "masked" if masked else "unsupported" if rejections else "empty" if empty else "absent"


def _profile_identity(info, dashboard, rejections=None):
    if rejections is None:
        rejections = set()
    rejections.update(contact_rejections(info.get("rejections")))
    accounts = set()
    values = list(info.get("fields", []))
    for source in [*info.get("profiles", [info]), dashboard]:
        account = _account_id(source)
        if not account:
            continue
        accounts.add(account)
        values.extend(source[k] for k in ("email", "emailId") if source.get(k) is not None)
    email, status = _email_evidence(values, rejections)
    return accounts, email, status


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
        if pending is not page._naukri_checks:
            return "invalid_response"
        if "/users/self/dashboard" in response.url:
            info = data.get("dashBoard", data) if isinstance(data, dict) else None
            if not isinstance(info, dict) or not _account_id(info):
                return "invalid_response"
            prior = vars(page).get("_naukri_dashboard") or {}
            accounts, email, label = _profile_identity({"profiles": [prior]}, info)
            if len(accounts) > 1 or label == "conflicting":
                page._naukri_email_result = label
                return "account_mismatch"
            # A partial later response must not drop a previously seen address.
            page._naukri_dashboard = dict(info, email=email) if email else info
        elif not (isinstance(data, list) or (isinstance(data, dict) and any(
            isinstance(data.get(k), list) for k in ("applyDetails", "jobs", "data", "applies", "jobList", "history")
        ))):
            return "invalid_response"
        pending.pop(0)
    return None


async def page_health(page, response=NO_NAVIGATION, *, history_evidence=False):
    page._naukri_email_result = None
    page._naukri_contact_rejections = ()
    page._naukri_visibility_details = ()
    if "_naukri_identity" in vars(page):
        page._naukri_identity = None
    document = vars(page).get("_naukri_document")
    result = await _page_health(page, response, history_evidence=history_evidence)
    if vars(page).get("_naukri_denied"):
        result = problem("access_denied")
    elif document is not vars(page).get("_naukri_document"):
        result = problem("invalid_response")
    reject = vars(page).get("_naukri_reject")
    if reject and result["reason"] in ("session_expired", "account_mismatch", "access_denied", "challenge", "rate_limited"):
        reject(result["reason"], getattr(document, "status", None))
    return result


async def require_account(page):
    health = await page_health(page)
    if not health["healthy"]:
        raise RuntimeError(health["message"])


async def _page_health(page, response, *, history_evidence):
    """Require affirmative account evidence. Never infer expiry from an edge denial."""
    try:
        if vars(page).get("_naukri_denied") or getattr(response, "status", None) == 403:
            return problem("access_denied")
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
        # Only account-specific evidence from this document or its own dashboard.
        info = await page.evaluate(_PROFILE_FIELDS)
        info = info if isinstance(info, dict) else {}
        rejections = set()
        accounts, email, status = _profile_identity(info, vars(page).get("_naukri_dashboard") or {}, rejections)
        page._naukri_contact_rejections = tuple(sorted(rejections))
        page._naukri_visibility_details = tuple(visibility_details(info.get("visibility_details")))
        page._naukri_email_result = status
        if status == "conflicting" or len(accounts) > 1:
            return problem("account_mismatch")
        account = next(iter(accounts), "")
        if not account:
            return problem("auth_unverified")
        expected = vars(page).get("_naukri_expected")
        if expected and account != expected:
            return problem("account_mismatch")
        page._naukri_identity = (email, account)
        if vars(page).get("_naukri_denied"):
            return problem("access_denied")
        return {"healthy": True, "reason": "ok", "message": "Authenticated."}
    except Exception:
        return problem("network_error")
