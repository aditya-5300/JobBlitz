"""Account-scoped Naukri session snapshots. Only explicit verification may publish."""
import hashlib
import json
import math
import os
import re
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from src.automation.naukri_access import contact_rejections as safe_rejections
from src.core.json_store import get_path_lock, write_json_atomic
from src.core.profile_repository import ProfileRepository
from src.core.user_context import user_id

MESSAGES = {
    "valid": "Account verified. Quota is checked separately.",
    "session_missing": "No Naukri session. Reconnect manually.",
    "session_partial": "Some sign-in cookies expired. Verify or reconnect manually.",
    "session_expired": "Sign-in expired. Reconnect manually.",
    "auth_unverified": "Account unverified. Select Verify or reconnect manually.",
    "account_mismatch": "Naukri account does not match your JobBlitz profile. Check your email and reconnect.",
    "access_denied": "Naukri denied access (403 or denial page). Stopped without retry. Contact Naukri support.",
    "invalid_response": "Unexpected Naukri response. Account unverified.",
    "network_error": "Unable to verify Naukri access. No session replaced.",
    "challenge": "Naukri requires manual verification.",
    "rate_limited": "Naukri limited access. No automatic retry.",
    "timeout": "Sign-in deadline reached. Reconnect and complete sign-in within five minutes.",
    "browser_closed": "Browser closed before verification. Keep the browser open until JobBlitz finishes.",
    "tab_closed": "Sign-in tab closed without a trusted replacement. Keep the sign-in tab open.",
    "cancelled": "Verification cancelled. Previous session retained.",
    "profile_timeout": "Profile did not finish loading. Check that your Naukri profile opens normally.",
    "untrusted_url": "Expected Naukri profile not reached. Check the sign-in destination.",
    "identity_missing": "No confirmed account ID on the profile. Check your Naukri profile.",
    "email_missing": "Profile email missing or masked. Check your registered Naukri email.",
    "owner_missing": "Set your email in the JobBlitz profile before reconnecting.",
    "cookie_invalid": "Sign-in data could not be validated. Previous session retained.",
    "save_failed": "Verified session could not be saved. Check local storage permissions.",
    "already_running": "A Naukri check is in progress. Wait for the current result.",
    "stale": "Session changed during verification. Outdated result discarded.",
}


EMAIL_DETAILS = {
    "absent": "No registered email field was found on the profile.",
    "empty": "The registered email field stayed empty.",
    "masked": "Naukri showed a masked email. A full address is required.",
    "unsupported": "The profile contact format could not be verified.",
    "conflicting": "Naukri returned conflicting account emails. Verification stopped.",
    "mismatched": "The registered email differs from your JobBlitz profile email.",
    "extracted": "Full email extracted.",
}


def cookie_status(state):
    if not isinstance(state, dict) or not state.get("cookies"):
        return "session_missing"
    if not isinstance(state["cookies"], list):
        return "auth_unverified"
    expired = []
    for cookie in state["cookies"]:
        if not isinstance(cookie, dict):
            return "auth_unverified"
        domain = str(cookie.get("domain", "")).lower().lstrip(".")
        if domain != "naukri.com" and not domain.endswith(".naukri.com"):
            continue
        if str(cookie.get("name", "")).lower() not in {"nauk_at", "nauk_sid", "mynaukri", "nkwit"}:
            continue
        expiry = cookie.get("expires", -1)
        if type(expiry) not in (float, int) or not math.isfinite(expiry) or (expiry < 0 and expiry != -1) or not cookie.get("value"):
            return "auth_unverified"
        expired.append(expiry != -1 and expiry <= time.time())
    if not expired:
        return "auth_unverified"
    if all(expired):
        return "session_expired"
    return "session_partial" if any(expired) else "current"


async def remaining_today(page):
    """Accept only an explicit account quota banner, never job cards or history totals."""
    banners = page.locator(".quota-msg:visible, [role=status][aria-label='Application quota']:visible")
    if await banners.count() != 1:
        return None
    text = (await banners.first.inner_text(timeout=1500)).strip()
    match = re.fullmatch(r"([0-9]{1,4}) (?:job )?applications? remaining today[.]?", text, re.I)
    return int(match[1]) if match else None


def quota_status(blocked, remaining=None):
    """Only a trusted current portal count can establish remaining capacity."""
    if blocked:
        return "BLOCKED"
    if type(remaining) is not int or remaining < 0:
        return "UNKNOWN"
    return "AVAILABLE" if remaining else "BLOCKED"


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _read(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}
    except (ValueError, UnicodeError):
        return {"invalid": True}


@contextmanager
def _writer(path):
    """Serialize dashboard and CLI writers, including independent processes."""
    with get_path_lock(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_suffix(".lock").open("a+b") as handle:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX)
            yield  # Closing the descriptor releases the OS lock.


class NaukriSession:
    def __init__(self, path):
        self.path = Path(path)
        self.note = self.path.with_name("naukri_verification.json")
        self.uid = user_id()

    def email(self):
        personal = ProfileRepository().load().get("personal") or {}
        return str(personal.get("email") or "").strip().casefold()

    def snapshot(self):
        # A mixed read during publication cannot pass the writer's revision check.
        state, note = _read(self.path), _read(self.note)
        return digest([state, note]), state, note

    def status(self, snapshot=None):
        _, state, note = snapshot or self.snapshot()
        cookies = cookie_status(state)
        meta = state.get("_verified") or {}
        if not isinstance(meta, dict):
            meta = {}
        reason = "auth_unverified" if state.get("invalid") else cookies
        if reason == "current":
            reason = "auth_unverified"
            if meta.get("account") and meta.get("stamp") == digest(self.storage(state)):
                reason = "valid" if meta.get("owner") == digest([self.uid, self.email()]) else "account_mismatch"
        if note.get("generation") != meta.get("generation"):
            note = {}
        if note:
            reason = note.get("reason", "auth_unverified")
            if reason not in MESSAGES or reason == "valid":
                reason = "auth_unverified"
        email_result = note.get("email_result") if note else ("extracted" if reason == "valid" else None)
        if not isinstance(email_result, str) or email_result not in EMAIL_DETAILS:
            email_result = None
        message = MESSAGES[reason]
        if reason in ("email_missing", "account_mismatch") and email_result and email_result != "extracted":
            message = EMAIL_DETAILS[email_result]
        return {"platform": "naukri", "authenticated": reason == "valid", "status": reason,
                "stage": note.get("stage") if note else ("saved" if reason == "valid" else "cookies"),
                "email_result": email_result,
                "contact_rejections": safe_rejections(note.get("contact_rejections")),
                "tab_replaced": bool((note or meta).get("tab_replaced")),
                "cookie_status": cookies, "message": message,
                "last_verified_at": meta.get("time"), "last_checked_at": note.get("time") or meta.get("time"),
                "http_status": note.get("http_status") if note else (200 if meta.get("time") else None)}

    @staticmethod
    def storage(state):
        # Do not save or replay other sites' sign-in material from an interactive window.
        def belongs(host):
            domain = (host or "").lower().lstrip(".")
            return domain == "naukri.com" or domain.endswith(".naukri.com")

        cookies = [c for c in state.get("cookies", []) if isinstance(c, dict) and belongs(c.get("domain"))]
        origins = []
        for origin in state.get("origins", []):
            if isinstance(origin, dict):
                url = urlparse(origin.get("origin", ""))
                if url.scheme == "https" and belongs(url.hostname):
                    origins.append(origin)
        return {"cookies": cookies, "origins": origins}

    def record(self, revision, reason, *, state=None, identity=None, http_status=None, pending=None, stage=None, tab_replaced=False, email_result=None, contact_rejections=(), visibility_details=()):
        """Compare and swap. A failed check only updates diagnostics."""
        with _writer(self.path):
            current, active, previous = self.snapshot()
            if current != revision or self.uid != user_id():
                return "stale"
            meta = active.get("_verified") or {}
            now = datetime.now(timezone.utc).isoformat()
            if reason == "valid":
                expected = self.email()
                email, account = identity or ("", "")
                cookies = cookie_status(state)
                stage = "ownership"
                if not expected or not email or not account:
                    reason = "auth_unverified"
                elif email.strip().casefold() != expected or meta.get("account", account) != account:
                    reason = "account_mismatch"
                elif cookies != "current":
                    stage = "cookies"
                    reason = "cookie_invalid" if cookies == "auth_unverified" else cookies
                else:
                    data = self.storage(state)
                    data["_verified"] = {"owner": digest([self.uid, expected]), "account": account,
                                         "generation": uuid4().hex, "time": now, "stamp": digest(data),
                                         "tab_replaced": tab_replaced}
                    if "pending" in previous:
                        write_json_atomic(self.note, {k: v for k, v in previous.items() if k != "pending"})
                    write_json_atomic(self.path, data)
                    return "valid"
            if reason not in MESSAGES:
                reason = "auth_unverified"
            note = {"generation": meta.get("generation"), "revision": uuid4().hex, "time": now,
                    "reason": reason, "http_status": http_status}
            if stage:
                note.update(stage=stage, tab_replaced=tab_replaced)
            if email_result in EMAIL_DETAILS:
                note["email_result"] = email_result
            if contact_rejections:
                note["contact_rejections"] = safe_rejections(contact_rejections)
            if pending is not None:
                note["pending"] = self.storage(pending)
            write_json_atomic(self.note, note)
            return reason
