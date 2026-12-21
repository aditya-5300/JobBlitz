from config.service_urls import service_url
import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from playwright.async_api import async_playwright, Browser, BrowserContext, Page

from config.settings import settings
from src.core.json_store import write_json_atomic
from src.core.logger import logger
from src.automation.browser_factory import CHROME_LAUNCH_ARGS, STEALTH_EVASION_SCRIPT


def _is_valid_candidate_name(name: str) -> bool:
    """Validate that scraped text is a real candidate name and not a marketing slogan or banner."""
    if not name or len(name) < 2 or len(name) > 60:
        return False
    lower = name.lower()
    invalid_phrases = [
        "login", "sign in", "sign up", "register", "ready to take", "next step",
        "welcome", "dashboard", "profile", "account", "feed", "search", "notification",
        "home", "message", "candidate", "unknown", "find job", "get ahead",
        "fast forward", "looking for", "upgrade", "verify", "premium"
    ]
    if any(phrase in lower for phrase in invalid_phrases):
        return False
    if "?" in name or "!" in name:
        return False
    return True


class SSOManager:
    """Manages SSO Authentication (Google/LinkedIn/Apple), session persistence,

    and credential-free automation integration for Naukri and Bayt.com.
    """

    PLATFORM_CONFIGS = {
        "naukri": {
            "name": "Naukri",
            "login_url": service_url('https_www_naukri_com_nlogin_login'),
            "profile_url": service_url('https_www_naukri_com_mnjuser_profile'),
            "success_url_patterns": ["mnjuser", "homepage", "mynaukri", "profile"],
            "auth_cookies": ["naukri_auth", "isLoggedIn", "nlogin", "PROFILE_DETAILS", "EMP_ID"],
            "name_selectors": [
                ".user-name",
                ".name-title",
                "div.name",
                "h1.user-name",
                ".profile-name",
                "[widget-id='header'] .name",
                ".user-info .name",
            ],
            "email_selectors": [
                ".user-email",
                ".email",
                "[widget-id='header'] .email",
                ".user-info .email",
            ],
            "title_selectors": [
                ".resumeHeadlineTxt",
                ".user-desig",
                ".designation",
                "[widget-id='header'] .designation",
            ],
        },
        "bayt": {
            "name": "Bayt.com",
            "login_url": service_url('https_www_bayt_com_en_login'),
            "profile_url": service_url('https_www_bayt_com_en_my_cv'),
            "success_url_patterns": ["my-cv", "dashboard", "inbox", "workspace", "profile", "home"],
            "auth_cookies": ["bayt_user", "b_auth", "PHPSESSID", "_bayt_token", "bayt_session", "bayt_logged_in"],
            "name_selectors": [
                ".u-name",
                "h1.t-large",
                ".user-details h1",
                "[data-automation-id='user-name']",
                ".user-menu-name",
                "h1",
            ],
            "email_selectors": [
                ".u-email",
                ".user-details .email",
                "[data-automation-id='user-email']",
            ],
            "title_selectors": [
                ".u-title",
                ".headline",
                "[data-automation-id='user-title']",
            ],
        },
        "indeed": {
            "name": "Indeed India",
            "login_url": service_url('https_secure_indeed_com_account_login'),
            "profile_url": service_url('https_profile_indeed_com'),
            "success_url_patterns": ["profile.indeed.com", "myjobs", "account", "home", "resume", "feed"],
            "auth_cookies": ["SURF", "PREF", "SHOE", "CTK", "JSESSIONID", "INDEED_CSRF_TOKEN", "DDC", "SOCK"],
            "name_selectors": [
                "[data-testid='profile-name']",
                ".profile-name",
                "h1",
                ".gnav-AccountMenu",
                ".user-name",
            ],
            "email_selectors": [
                "[data-testid='profile-email']",
                ".profile-email",
                "input[type='email']",
                ".user-email",
            ],
            "title_selectors": [
                "[data-testid='profile-title']",
                ".headline",
                "h2",
            ],
        },
        "cutshort": {
            "name": "Cutshort",
            "login_url": service_url('https_cutshort_io_login'),
            "profile_url": service_url('https_cutshort_io_profile'),
            "success_url_patterns": ["profile", "my-applications", "dashboard", "matches"],
            "auth_cookies": ["cutshort_token", "authToken", "token", "session", "user_id", "connect.sid"],
            "name_selectors": [
                ".profile-name",
                ".user-name",
                "h1",
                "h2",
                "[data-testid='userName']",
            ],
            "email_selectors": [
                ".user-email",
                ".profile-email",
                "input[type='email']",
            ],
            "title_selectors": [
                ".designation",
                ".profile-headline",
                "p.title",
            ],
        },
        "wellfound": {
            "name": "Wellfound (AngelList)",
            "login_url": service_url('https_wellfound_com_login'),
            "profile_url": service_url('https_wellfound_com_profile_edit'),
            "success_url_patterns": ["profile", "jobs", "overview", "dashboard", "applications"],
            "auth_cookies": ["_angellist", "remember_user_token", "ajs_user_id", "wellfound_session", "_session_id"],
            "name_selectors": [
                "[data-test='userName']",
                "h1",
                ".profile-name",
                "input[name='user[name]']",
            ],
            "email_selectors": [
                "input[name='user[email]']",
                ".user-email",
                ".profile-email",
            ],
            "title_selectors": [
                "input[name='user[bio]']",
                "input[name='user[role]']",
                ".user-headline",
            ],
        },
        "hirist": {
            "name": "Hirist (hirist.tech)",
            "login_url": service_url('https_www_hirist_tech_login'),
            "profile_url": service_url('https_www_hirist_tech_candidate_profile'),
            "success_url_patterns": ["candidate", "profile", "feed", "dashboard", "applied", "hirist.tech"],
            "auth_cookies": ["token", "jwt", "session", "user_id", "connect.sid", "_hirist_session", "is_logged_in"],
            "name_selectors": [
                ".candidate-name",
                ".user-name",
                ".profile-name",
                "h1.name",
                "div.user-details h1",
                "[data-testid='candidate-name']",
                ".header-profile-name",
                "h1",
            ],
            "email_selectors": [
                ".candidate-email",
                ".user-email",
                "input[type='email']",
                ".email-id",
            ],
            "title_selectors": [
                ".candidate-headline",
                ".designation",
                ".current-designation",
                "p.title",
                "h2",
            ],
        },
    }

    def __init__(self, platform_name: str):
        self.platform = platform_name.lower()
        if self.platform not in self.PLATFORM_CONFIGS:
            raise ValueError(f"Unsupported platform: {self.platform}. Supported: {list(self.PLATFORM_CONFIGS.keys())}")
        from config.service_urls import resolve_url
        self.config = resolve_url(self.PLATFORM_CONFIGS[self.platform])
        self.state_file: Path = settings.SESSIONS_DIR / f"{self.platform}_state.json"
        self.info_file: Path = settings.SESSIONS_DIR / f"{self.platform}_sso_info.json"

    def has_session(self) -> bool:
        """Check if saved session state file exists and has content."""
        if not self.state_file.exists():
            return False
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                return bool(data.get("cookies") or data.get("origins"))
        except Exception:
            return False

    def get_sso_info(self) -> Dict[str, Any]:
        """Load saved SSO profile and metadata."""
        if self.info_file.exists():
            try:
                with open(self.info_file, "r", encoding="utf-8") as f:
                    info = json.load(f)
                    if self.platform == "naukri" and not (info.get("verified_document") and self.has_session()):
                        info["authenticated"] = False
                    return info
            except Exception:
                pass
        return {
            "platform": self.platform,
            "platform_name": self.config["name"],
            "authenticated": self.platform != "naukri" and self.has_session(),
            "candidate_name": "Unknown",
            "email": "",
            "auth_type": "SSO",
            "last_login": None,
            "cookies_count": 0,
        }

    def save_sso_info(self, info: Dict[str, Any]) -> None:
        """Persist SSO profile and metadata to disk."""
        write_json_atomic(self.info_file, info)

    async def bootstrap_sso_session(self, timeout_seconds: int = 300) -> Dict[str, Any]:
        """Launch visible headed browser specifically tailored for SSO authentication.

        Configured with Microsoft Edge / Chrome anti-detection so Google Identity
        and LinkedIn SSO allow seamless sign-in without 'insecure browser' blocks.
        """
        logger.info(f"==================================================")
        logger.info(f"Launching SSO Interactive Login for [{self.config['name']}]")
        logger.info(f"Login URL: {self.config['login_url']}")
        logger.info(f"Timeout: {timeout_seconds}s (Complete sign-in with Google/LinkedIn)")
        logger.info(f"==================================================")

        playwright = await async_playwright().start()
        browser: Optional[Browser] = None
        context: Optional[BrowserContext] = None

        try:
            # Multi-channel browser launch: msedge -> chrome -> bundled chromium
            launch_args = [
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--start-maximized",
                "--disable-features=IsolateOrigins,site-per-process",
            ]
            channels_to_try = ["msedge", "chrome", None] if sys.platform == "win32" else [None]
            for ch in channels_to_try:
                try:
                    kwargs = {
                        "headless": False,
                        "args": launch_args,
                        "ignore_default_args": ["--enable-automation"],
                    }
                    if ch:
                        kwargs["channel"] = ch
                    browser = await playwright.chromium.launch(**kwargs)
                    logger.info(f"Launched browser [{ch or 'bundled-chromium'}] for authentic SSO login.")
                    break
                except Exception as e:
                    logger.debug(f"Could not launch browser channel [{ch}]: {e}")

            if not browser:
                # Ultimate fallback
                browser = await playwright.chromium.launch(headless=False, args=launch_args)
                logger.info("Launched fallback Chromium for authentic SSO login.")

            context_kwargs = {
                "viewport": None,  # Match maximized window
                "user_agent": settings.DEFAULT_USER_AGENT,
                "locale": "en-US",
                "timezone_id": settings.DEFAULT_TIMEZONE,
                "color_scheme": "light",
            }

            # Interactive login starts with a clean context so stale/expired cookies do not trigger false logins
            context = await browser.new_context(**context_kwargs)
            await context.add_init_script(STEALTH_EVASION_SCRIPT)

            # Listen for popup tabs (essential for Google/LinkedIn OAuth popups)
            tracked_pages: List[Page] = []

            def handle_new_page(new_page: Page):
                logger.info(f"SSO Popup/Tab opened: {new_page.url}")
                tracked_pages.append(new_page)

            context.on("page", handle_new_page)

            page = await context.new_page()
            tracked_pages.append(page)
            page.set_default_timeout(60000)

            await page.bring_to_front()
            await page.goto(self.config["login_url"], wait_until="domcontentloaded")
            await page.bring_to_front()

            logger.info(f"Browser open! Please click 'Sign in with Google' or your SSO provider in the browser.")

            # Monitor all open pages and cookies until authenticated
            start_time = asyncio.get_event_loop().time()
            authenticated = False
            active_auth_page: Optional[Page] = page

            while asyncio.get_event_loop().time() - start_time < timeout_seconds:
                # 1. Check URL patterns across all tracked pages
                for p in list(tracked_pages):
                    try:
                        curr_url = p.url.lower()
                        # If reached an authenticated area and not still on login/oauth
                        if any(pat in curr_url for pat in self.config["success_url_patterns"]):
                            if not any(deny in curr_url for deny in ["/login", "nlogin", "signin", "oauth", "accounts.google.com"]):
                                logger.info(f"Authenticated landing detected on URL: {curr_url}")
                                authenticated = True
                                active_auth_page = p
                                break
                    except Exception:
                        pass

                if authenticated:
                    break

                # 2. Check cookies across context, but only if user navigated off login/signin
                try:
                    active_url = active_auth_page.url.lower() if active_auth_page else ""
                    is_on_login = any(deny in active_url for deny in ["/login", "nlogin", "signin", "oauth", "accounts.google.com"])
                    if not is_on_login:
                        cookies = await context.cookies()
                        cookie_names = [c["name"] for c in cookies]
                        for auth_cookie in self.config["auth_cookies"]:
                            if auth_cookie in cookie_names:
                                logger.info(f"Detected core authentication cookie [{auth_cookie}] on URL: {active_url}")
                                authenticated = True
                                break
                except Exception:
                    pass

                if authenticated:
                    break

                await asyncio.sleep(2)

            if not authenticated:
                logger.warning(f"SSO login timed out after {timeout_seconds} seconds.")
                return {
                    "status": "timeout",
                    "platform": self.platform,
                    "message": f"SSO Login was not completed within {timeout_seconds} seconds.",
                }

            # Settle navigation and tokens
            await asyncio.sleep(3)

            if self.platform == "naukri":
                from src.automation.naukri_access import page_health, watch_account_responses
                watch_account_responses(active_auth_page)
                navigation = await active_auth_page.goto(self.config["profile_url"], wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(2)
                health = await page_health(active_auth_page, navigation)
                if not health["healthy"]:
                    return {"status": health["reason"], "authenticated": False, "message": health["message"]}

            # Save full Playwright storage state (cookies + localStorage origins)
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            await context.storage_state(path=str(self.state_file))
            logger.info(f"Persisted SSO authentication state to: {self.state_file}")

            # Extract Candidate Metadata from authenticated session
            candidate_name = "Candidate"
            candidate_email = ""
            candidate_title = ""

            try:
                # Navigate to profile page if not already there to inspect DOM
                if self.platform != "naukri" and self.config["profile_url"] not in active_auth_page.url:
                    logger.info(f"Navigating to profile to read SSO candidate data: {self.config['profile_url']}")
                    await active_auth_page.goto(self.config["profile_url"], wait_until="domcontentloaded", timeout=30000)
                    await asyncio.sleep(2)

                # Scrape Name
                for sel in self.config["name_selectors"]:
                    try:
                        el = await active_auth_page.query_selector(sel)
                        if el:
                            txt = (await el.text_content() or "").strip()
                            if _is_valid_candidate_name(txt):
                                candidate_name = txt
                                logger.info(f"Extracted candidate name from SSO profile: {candidate_name}")
                                break
                    except Exception:
                        pass

                # Scrape Email
                for sel in self.config["email_selectors"]:
                    try:
                        el = await active_auth_page.query_selector(sel)
                        if el:
                            txt = (await el.text_content() or "").strip()
                            if "@" in txt:
                                candidate_email = txt
                                logger.info(f"Extracted email from SSO profile: {candidate_email}")
                                break
                    except Exception:
                        pass

                # Scrape Headline / Title
                for sel in self.config["title_selectors"]:
                    try:
                        el = await active_auth_page.query_selector(sel)
                        if el:
                            txt = (await el.text_content() or "").strip()
                            if txt:
                                candidate_title = txt
                                break
                    except Exception:
                        pass

            except Exception as e:
                logger.warning(f"Could not scrape complete profile data (non-fatal): {e}")

            # Persist SSO info
            cookies = await context.cookies()
            sso_data = {
                "platform": self.platform,
                "platform_name": self.config["name"],
                "authenticated": True,
                "verified_document": self.platform == "naukri",
                "auth_type": "SSO (Google / LinkedIn)",
                "candidate_name": candidate_name,
                "email": candidate_email or settings.GMAIL_USER_EMAIL,
                "title": candidate_title,
                "cookies_count": len(cookies),
                "last_authenticated_at": datetime.now().isoformat(),
                "state_file": str(self.state_file),
            }
            self.save_sso_info(sso_data)

            logger.info(f"SSO login successfully captured for [{self.config['name']}] as '{candidate_name}'!")
            return {
                "status": "success",
                "platform": self.platform,
                "sso_info": sso_data,
                "message": f"Successfully authenticated to {self.config['name']} via SSO as {candidate_name}!",
            }

        except Exception as e:
            logger.error(f"Error during SSO login: {e}")
            return {"status": "error", "platform": self.platform, "message": str(e)}
        finally:
            if context:
                try:
                    await context.close()
                except Exception:
                    pass
            if browser:
                try:
                    await browser.close()
                except Exception:
                    pass
            try:
                await playwright.stop()
            except Exception:
                pass

    async def verify_session(self) -> Dict[str, Any]:
        """Headlessly test if the saved SSO session is still active and valid.

        Navigates to the user's profile/dashboard with saved storageState.
        """
        if not self.has_session():
            return {
                "platform": self.platform,
                "authenticated": False,
                "status": "missing",
                "message": f"No saved session for {self.config['name']}. Please launch SSO Login.",
            }

        playwright = await async_playwright().start()
        try:
            browser = await playwright.chromium.launch(
                headless=True,
                args=CHROME_LAUNCH_ARGS,
            )
            context = await browser.new_context(
                storage_state=str(self.state_file),
                user_agent=settings.DEFAULT_USER_AGENT,
            )
            await context.add_init_script(STEALTH_EVASION_SCRIPT)
            page = await context.new_page()

            logger.info(f"Verifying SSO session for [{self.config['name']}] at {self.config['profile_url']}...")
            if self.platform == "naukri":
                from src.automation.naukri_access import watch_account_responses
                watch_account_responses(page)
            navigation = await page.goto(self.config["profile_url"], wait_until="domcontentloaded", timeout=45000)
            await asyncio.sleep(2)

            curr_url = page.url.lower()
            is_valid = not ("login" in curr_url or "nlogin" in curr_url)

            health = None
            if self.platform == "naukri":
                from src.automation.naukri_access import page_health
                health = await page_health(page, navigation)
                is_valid = health["healthy"]

            # Update info
            current_info = self.get_sso_info()
            current_info["authenticated"] = is_valid
            if self.platform == "naukri":
                current_info["verified_document"] = is_valid
            current_info["last_verified_at"] = datetime.now().isoformat()

            if is_valid:
                # Capture verification screenshot
                settings.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                proof_file = settings.SCREENSHOTS_DIR / f"{self.platform}_sso_verified_{timestamp}.png"
                try:
                    await page.screenshot(path=str(proof_file), full_page=True)
                    current_info["proof_screenshot"] = str(proof_file)
                    logger.info(f"SSO verification screenshot saved to: {proof_file}")
                except Exception as sc_err:
                    logger.debug(f"Failed to capture SSO verification screenshot: {sc_err}")

                # Try to re-extract name if unknown or invalid
                curr_name = current_info.get("candidate_name", "")
                if not _is_valid_candidate_name(curr_name):
                    for sel in self.config["name_selectors"]:
                        try:
                            el = await page.query_selector(sel)
                            if el:
                                txt = (await el.text_content() or "").strip()
                                if _is_valid_candidate_name(txt):
                                    current_info["candidate_name"] = txt
                                    break
                        except Exception:
                            pass

            self.save_sso_info(current_info)
            await browser.close()

            return {
                "platform": self.platform,
                "authenticated": is_valid,
                "status": "valid" if is_valid else (health["reason"] if health else "expired"),
                "sso_info": current_info,
                "message": health["message"] if health else f"SSO session is {'ACTIVE and VALID' if is_valid else 'EXPIRED. Please re-authenticate'}.",
            }

        except Exception as e:
            if self.platform == "naukri":
                info = self.get_sso_info()
                info.update(authenticated=False, verified_document=False)
                self.save_sso_info(info)
                return {"platform": self.platform, "authenticated": False, "status": "network_error",
                        "message": "Could not verify Naukri access."}
            logger.error(f"Error verifying session for {self.platform}: {e}")
            return {
                "platform": self.platform,
                "authenticated": False,
                "status": "error",
                "message": f"Verification error: {e}",
            }
        finally:
            try:
                await playwright.stop()
            except Exception:
                pass

    def import_session_json(self, raw_data: str) -> Dict[str, Any]:
        """Import session state or raw cookies from JSON string.

        Supports Playwright storageState format or list of cookie dictionaries.
        """
        try:
            parsed = json.loads(raw_data)
            normalized_state: Dict[str, Any] = {"cookies": [], "origins": []}

            if isinstance(parsed, dict) and ("cookies" in parsed or "origins" in parsed):
                normalized_state = parsed
            elif isinstance(parsed, list):
                # Standard cookie list (EditThisCookie / Cookie-Editor)
                normalized_state["cookies"] = parsed
            else:
                return {"status": "error", "message": "Invalid JSON format. Expected object with 'cookies' or list of cookies."}

            write_json_atomic(self.state_file, normalized_state)

            info = self.get_sso_info()
            info["authenticated"] = self.platform != "naukri"
            if self.platform == "naukri":
                info["verified_document"] = False
            info["auth_type"] = "Imported SSO State"
            info["cookies_count"] = len(normalized_state.get("cookies", []))
            info["last_authenticated_at"] = datetime.now().isoformat()
            self.save_sso_info(info)

            logger.info(f"Successfully imported {len(normalized_state.get('cookies', []))} cookies for [{self.platform}].")
            return {
                "status": "success",
                "platform": self.platform,
                "cookies_count": len(normalized_state.get("cookies", [])),
                "message": f"Successfully imported session for {self.config['name']}.",
            }
        except Exception as e:
            logger.error(f"Failed to import session JSON: {e}")
            return {"status": "error", "message": f"Failed to parse JSON: {e}"}


if __name__ == "__main__":
    import argparse
    import sys

    # Enforce Proactor loop on Windows for Playwright
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    parser = argparse.ArgumentParser(description="Interactive SSO Session Launcher for Multi-Portal Job Platforms")
    parser.add_argument("--platform", choices=["naukri", "bayt", "indeed", "cutshort", "wellfound", "hirist"], default="naukri", help="Target platform for SSO login")
    parser.add_argument("--timeout", type=int, default=300, help="Timeout in seconds")
    args = parser.parse_args()

    mgr = SSOManager(args.platform)
    print("\n" + "=" * 60)
    print(f"  LAUNCHING INTERACTIVE SSO LOGIN: {args.platform.upper()}")
    print("=" * 60)
    print("A Microsoft Edge browser window will open shortly in the foreground.")
    print("1. Click 'Sign in with Google' or your SSO provider in the browser.")
    print("2. Complete your sign-in / 2FA.")
    print("3. As soon as you land on your profile, cookies and candidate info")
    print("   will be automatically extracted and saved for all automations.")
    print(f"Waiting for your login (timeout: {args.timeout}s)...\n")

    res = asyncio.run(mgr.bootstrap_sso_session(timeout_seconds=args.timeout))
    print("\n" + "=" * 60)
    print(f"RESULT: {res.get('status', 'unknown').upper()}")
    print(f"MESSAGE: {res.get('message', '')}")
    if res.get("status") == "success":
        info = res.get("sso_info", {})
        print(f"Candidate: {info.get('candidate_name', 'Authenticated User')}")
        print(f"Email: {info.get('email', 'N/A')}")
        print(f"Cookies Saved: {info.get('cookies_count', 0)}")
    print("=" * 60)
    input("\nPress Enter to exit...")
