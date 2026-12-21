import asyncio
import json
import os
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict, Optional, Tuple
from playwright.async_api import (
    async_playwright,
    Browser,
    BrowserContext,
    Page,
    Playwright,
)
from config.settings import settings
from src.core.logger import logger

STEALTH_EVASION_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', {
    get: () => undefined
});
window.chrome = {
    runtime: {},
    loadTimes: function() {},
    csi: function() {},
    app: {}
};
Object.defineProperty(navigator, 'plugins', {
    get: () => [1, 2, 3, 4, 5]
});
Object.defineProperty(navigator, 'languages', {
    get: () => ['en-US', 'en']
});
const originalQuery = window.navigator.permissions.query;
window.navigator.permissions.query = (parameters) => (
    parameters.name === 'notifications' ?
        Promise.resolve({ state: Notification.permission }) :
        originalQuery(parameters)
);
"""

CHROME_LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--disable-features=IsolateOrigins,site-per-process",
    "--no-sandbox",
    "--disable-setuid-sandbox",
    "--disable-dev-shm-usage",
    "--disable-accelerated-2d-canvas",
    "--disable-gpu",
    "--window-size=1920,1080",
    "--start-maximized",
]


def run_playwright_in_proactor_loop(coro_fn: Callable[..., Coroutine[Any, Any, Any]], *args, **kwargs) -> Any:
    """Run an async Playwright coroutine inside a dedicated thread with a ProactorEventLoop on Windows.

    Guarantees that asyncio.create_subprocess_exec never raises NotImplementedError.
    """
    if sys.platform != "win32":
        return asyncio.run(coro_fn(*args, **kwargs))

    p_loop = asyncio.ProactorEventLoop()
    asyncio.set_event_loop(p_loop)
    try:
        return p_loop.run_until_complete(coro_fn(*args, **kwargs))
    finally:
        p_loop.close()


async def safe_playwright_exec(coro_fn: Callable[..., Coroutine[Any, Any, Any]], *args, **kwargs) -> Any:
    """Safely execute Playwright asynchronous operations from any event loop (including Uvicorn/ASGI).

    If the awaiting asyncio task is cancelled while the worker thread is still running,
    wait for the worker thread to finish before propagating CancelledError so per-user
    execution locks and active-worker registrations are never released prematurely.
    """
    from src.core.locks import register_active_worker, unregister_active_worker

    register_active_worker()
    fut = asyncio.ensure_future(asyncio.to_thread(run_playwright_in_proactor_loop, coro_fn, *args, **kwargs))
    cancelled = None
    try:
        while True:
            try:
                result = await asyncio.shield(fut)
                if cancelled is not None:
                    raise cancelled
                return result
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc
                if fut.done():
                    raise cancelled
                # Keep waiting for the worker thread to finish before releasing caller's lock/worker registration.
                await asyncio.sleep(0.05)
    finally:
        unregister_active_worker()


_STATE_LOCKS_GUARD = threading.Lock()
_STATE_LOCKS: Dict[str, threading.RLock] = {}
_PORTAL_SEMAPHORES: Dict[Tuple[str, str], threading.Semaphore] = {}


def _get_state_lock(state_file: Path) -> threading.RLock:
    key = str(state_file.resolve())
    with _STATE_LOCKS_GUARD:
        lock = _STATE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _STATE_LOCKS[key] = lock
        return lock


def _get_portal_semaphore(uid: str, platform: str) -> threading.Semaphore:
    key = (uid, platform.lower())
    with _STATE_LOCKS_GUARD:
        sem = _PORTAL_SEMAPHORES.get(key)
        if sem is None:
            sem = threading.Semaphore(2)
            _PORTAL_SEMAPHORES[key] = sem
        return sem


class BrowserFactory:
    """Production-grade Playwright browser factory with stealth and session persistence."""

    def __init__(self, platform_name: str, headless: Optional[bool] = None):
        self.platform_name = platform_name.lower()
        self.headless = settings.HEADLESS if headless is None else headless
        self.state_file: Path = settings.SESSIONS_DIR / f"{self.platform_name}_state.json"
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._portal_sem: Optional[threading.Semaphore] = None

    def _read_saved_state_dict(self) -> Optional[Dict[str, Any]]:
        """Read and validate storage_state JSON under a per-file lock."""
        if not self.state_file.exists():
            return None
        lock = _get_state_lock(self.state_file)
        with lock:
            if not self.state_file.exists():
                return None
            try:
                with open(self.state_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and (data.get("cookies") or data.get("origins")):
                    return data
            except Exception:
                return None
        return None

    def has_saved_session(self) -> bool:
        """Check if a non-empty session state file exists."""
        return self._read_saved_state_dict() is not None

    async def init_session(
        self, timezone_id: Optional[str] = None
    ) -> Tuple[BrowserContext, Page]:
        """Launch browser, apply stealth evasion, and restore session if available."""
        from src.core.user_context import user_id as _user_id
        try:
            uid = _user_id()
        except Exception:
            uid = "default"
        sem = _get_portal_semaphore(uid, self.platform_name)
        await asyncio.to_thread(sem.acquire)
        self._portal_sem = sem
        try:
            return await self._launch_browser_context(timezone_id=timezone_id)
        except BaseException:
            await self.close()
            raise

    async def _launch_browser_context(
        self, timezone_id: Optional[str] = None
    ) -> Tuple[BrowserContext, Page]:
        if self.platform_name == "naukri":
            from src.automation.naukri_access import watch_account_responses
            from src.automation.naukri_login import open_browser
            from src.automation.naukri_session import NaukriSession
            session = NaukriSession(self.state_file)
            snapshot = session.snapshot()
            status = session.status(snapshot)
            if not status["authenticated"]:
                raise RuntimeError(status["message"])
            revision, active, _ = snapshot
            self._playwright = await async_playwright().start()
            self._browser = await open_browser(self._playwright, self.headless)
            self._context = await self._browser.new_context(storage_state=session.storage(active))
            page = await self._context.new_page()
            page._naukri_expected = active["_verified"]["account"]
            page._naukri_reject = lambda reason, code: session.record(revision, reason, http_status=code)
            watch_account_responses(page)
            return self._context, page
        self._playwright = await async_playwright().start()

        logger.debug(
            f"Launching Chromium/Edge for [{self.platform_name}] (headless={self.headless})"
        )
        launch_kwargs: Dict[str, Any] = {
            "headless": self.headless,
            "slow_mo": settings.SLOW_MO,
            "args": CHROME_LAUNCH_ARGS,
        }
        if sys.platform == "win32":
            # Use Microsoft Edge on Windows to evade Akamai / Cloudflare bot blocks
            launch_kwargs["channel"] = "msedge"
            launch_kwargs["ignore_default_args"] = ["--enable-automation"]

        try:
            self._browser = await self._playwright.chromium.launch(**launch_kwargs)
        except Exception as e:
            logger.warning(f"Edge launch failed ({e}). Falling back to default Chromium.")
            launch_kwargs.pop("channel", None)
            launch_kwargs.pop("ignore_default_args", None)
            self._browser = await self._playwright.chromium.launch(**launch_kwargs)

        context_kwargs = {
            "viewport": {"width": 1920, "height": 1080},
            "user_agent": settings.DEFAULT_USER_AGENT,
            "locale": "en-US",
            "timezone_id": timezone_id or settings.DEFAULT_TIMEZONE,
            "color_scheme": "light",
            "accept_downloads": True,
        }

        saved_state = self._read_saved_state_dict()
        if saved_state is not None:
            logger.info(f"Restoring saved session from: {self.state_file}")
            context_kwargs["storage_state"] = saved_state
        else:
            logger.warning(
                f"No saved session for [{self.platform_name}]. Initializing fresh context."
            )

        self._context = await self._browser.new_context(**context_kwargs)

        # Inject stealth scripts into every frame before execution
        await self._context.add_init_script(STEALTH_EVASION_SCRIPT)

        # Optimize compute & network: abort heavy third-party analytics, ad trackers and beacons
        if self.headless:
            async def _filter_routes(route):
                r_url = route.request.url.lower()
                trackers = (
                    "google-analytics.com",
                    "googletagmanager.com",
                    "doubleclick.net",
                    "branch.io",
                    "clarity.ms",
                    "newrelic.com",
                    "hotjar.com",
                    "adroll.com",
                    "scorecardresearch.com",
                    "connect.facebook.net",
                    "criteo.com",
                )
                if any(t in r_url for t in trackers):
                    try:
                        await route.abort()
                    except Exception:
                        pass
                else:
                    try:
                        await route.continue_()
                    except Exception:
                        pass

            try:
                await self._context.route("**/*", _filter_routes)
            except Exception:
                pass

        page = await self._context.new_page()
        page.set_default_timeout(settings.BROWSER_TIMEOUT_MS)

        return self._context, page

    @staticmethod
    def _atomic_replace_state(tmp_path: Path, state_file: Path) -> None:
        """Atomically replace state_file under per-file lock with brief Windows Defender/AV retry."""
        import time

        lock = _get_state_lock(state_file)
        with lock:
            for attempt in range(5):
                try:
                    os.replace(tmp_path, state_file)
                    return
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.02 * (attempt + 1))

    async def save_session_state(self) -> None:
        """Persist cookies and local storage state atomically under a per-file lock."""
        if self.platform_name == "naukri":
            # Background contexts are read-only, even after a successful operation.
            return
        if self._context:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.state_file.with_name(f"{self.state_file.name}.{uuid.uuid4().hex}.tmp")
            try:
                await self._context.storage_state(path=str(tmp_path))
                self._atomic_replace_state(tmp_path, self.state_file)
                logger.info(f"Persisted authentication state to: {self.state_file}")
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except Exception:
                        pass

    async def close(self) -> None:
        """Safely clean up contexts and browser instances."""
        try:
            if self._context:
                await self._context.close()
                self._context = None
            if self._browser:
                await self._browser.close()
                self._browser = None
            if self._playwright:
                await self._playwright.stop()
                self._playwright = None
        finally:
            if self._portal_sem is not None:
                self._portal_sem.release()
                self._portal_sem = None
        logger.debug(f"Closed browser session for [{self.platform_name}]")
