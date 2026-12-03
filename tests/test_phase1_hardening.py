"""Phase 1 hardening regression tests (offline, mocked browser/network, isolated temp store)."""
import asyncio
import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

# Initializes a temporary private store before application imports.
from tests import test_user_isolation as fixture
from fastapi.testclient import TestClient
from src.api.main import app
from src.core.accounts import COOKIE, identify
from src.core.json_store import read_json, update_json_atomic, write_json_atomic
from src.core.locks import is_user_execution_active, try_user_execution
from src.core.secrets import (
    ENC_PREFIX,
    MASK_SENTINEL,
    decrypt_secret,
    encrypt_secret,
    is_encrypted,
    migrate_plaintext_secrets,
)
from src.core.user_context import STORAGE_ROOT, current_settings, current_user
from config.settings import load_user_settings


def _make_mock_locator(count_val=0, visible_val=False, text_val=""):
    loc = MagicMock()
    loc.count = AsyncMock(return_value=count_val)
    loc.first = loc
    loc.is_visible = AsyncMock(return_value=visible_val)
    loc.click = AsyncMock()
    loc.inner_text = AsyncMock(return_value=text_val)
    return loc


class Phase1HardeningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client_a = TestClient(app)
        cls.email_a = f"p1-a-{uuid.uuid4().hex}@example.test"
        assert cls.client_a.post(
            "/api/auth/register",
            json={"name": "Phase1 User A", "email": cls.email_a, "password": "phase1-test-pw-a"},
        ).status_code == 200
        cls.uid_a = identify(cls.client_a.cookies.get(COOKIE))["id"]

        cls.client_b = TestClient(app)
        cls.email_b = f"p1-b-{uuid.uuid4().hex}@example.test"
        assert cls.client_b.post(
            "/api/auth/register",
            json={"name": "Phase1 User B", "email": cls.email_b, "password": "phase1-test-pw-b"},
        ).status_code == 200
        cls.uid_b = identify(cls.client_b.cookies.get(COOKIE))["id"]

    def test_01_portal_settings_endpoint_uses_sso_manager(self):
        resp = self.client_a.get("/api/settings/portals")
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        for platform in ("naukri", "bayt", "indeed", "cutshort", "wellfound", "hirist"):
            self.assertIn(f"{platform}_has_session", data)
            self.assertIn(f"{platform}_sso", data)

    def test_02_ats_submit_and_verify_requires_positive_evidence(self):
        from src.automation.ats_engine import AdaptiveExternalApplyEngine

        async def _run():
            def _build_case(
                has_submit=True,
                body_text="",
                has_captcha=False,
                has_error=False,
                has_login=False,
                url_after="https://boards.greenhouse.io/acme/jobs/123",
            ):
                page = MagicMock()
                page.url = "https://boards.greenhouse.io/acme/jobs/123"
                page.wait_for_timeout = AsyncMock()
                page.screenshot = AsyncMock()
                clicked = {"done": False}
                page.inner_text = AsyncMock(side_effect=lambda *a: body_text if clicked["done"] else "Application form")

                async def _click_and_maybe_nav():
                    clicked["done"] = True
                    page.url = url_after

                submit_btn = MagicMock()
                submit_btn.is_visible = AsyncMock(return_value=has_submit)
                submit_btn.scroll_into_view_if_needed = AsyncMock()
                submit_btn.click = AsyncMock(side_effect=_click_and_maybe_nav)

                async def _query_selector(sel):
                    s = sel.lower()
                    if "password" in s:
                        return object() if has_login else None
                    if "captcha" in s or "recaptcha" in s or "turnstile" in s:
                        return object() if has_captcha else None
                    return None

                async def _evaluate(script, *args):
                    if ":invalid" in str(script):
                        return has_error
                    return body_text

                page.query_selector = AsyncMock(side_effect=_query_selector)
                page.evaluate = AsyncMock(side_effect=_evaluate)
                engine = AdaptiveExternalApplyEngine(page, {"personal": {}})
                return engine, (submit_btn if has_submit else None), submit_btn

            # 1. Missing submit button -> failed
            eng, btn, _ = _build_case(has_submit=False)
            res_missing = await eng._submit_and_verify(btn, "greenhouse", dry_run=False)
            self.assertEqual(res_missing["status"], "failed")

            # 2. CAPTCHA present -> failed
            eng, btn, _ = _build_case(has_submit=True, has_captcha=True)
            res_captcha = await eng._submit_and_verify(btn, "greenhouse", dry_run=False)
            self.assertEqual(res_captcha["status"], "failed")

            # 3. Validation error present -> failed
            eng, btn, _ = _build_case(has_submit=True, has_error=True)
            res_err = await eng._submit_and_verify(btn, "ashby", dry_run=False)
            self.assertEqual(res_err["status"], "failed")

            # 4. Login wall -> failed
            eng, btn, _ = _build_case(has_submit=True, has_login=True)
            res_login = await eng._submit_and_verify(btn, "smartrecruiters", dry_run=False)
            self.assertEqual(res_login["status"], "failed")

            # 5. Ambiguous outcome (no confirmation text, same URL) -> failed
            eng, btn, _ = _build_case(has_submit=True, body_text="Please fill out your details")
            res_ambig = await eng._submit_and_verify(btn, "greenhouse", dry_run=False)
            self.assertEqual(res_ambig["status"], "failed")

            # 6. Positive confirmation -> applied
            eng, btn, _ = _build_case(
                has_submit=True,
                body_text="Thank you for applying! Your application has been submitted.",
            )
            res_ok = await eng._submit_and_verify(btn, "greenhouse", dry_run=False)
            self.assertEqual(res_ok["status"], "applied")

            # 7. Dry run -> preserves dry_run behavior without clicking submit
            eng, btn, raw_btn = _build_case(has_submit=True)
            res_dry = await eng._submit_and_verify(btn, "greenhouse", dry_run=True)
            self.assertIn(res_dry["status"], ("applied", "dry_run"))
            raw_btn.click.assert_not_called()

        tok = current_user.set(self.uid_a)
        stok = current_settings.set(load_user_settings(self.uid_a))
        try:
            asyncio.run(_run())
        finally:
            current_settings.reset(stok)
            current_user.reset(tok)

    def test_03_execution_guards_409_busy_user_isolation_and_release(self):
        # Hold lock for user A
        with try_user_execution(self.uid_a, "apply_pipeline") as acquired:
            self.assertTrue(acquired)
            self.assertTrue(is_user_execution_active(self.uid_a, "apply_pipeline"))
            self.assertFalse(is_user_execution_active(self.uid_b, "apply_pipeline"))

            # User A endpoints must return 409 Conflict
            r1 = self.client_a.post("/api/naukri/scrape-and-apply", json={"dry_run": True})
            self.assertEqual(r1.status_code, 409)

            r2 = self.client_a.post("/api/jobs/retry-failed", json={"dry_run": True})
            self.assertEqual(r2.status_code, 409)

            r3 = self.client_a.post("/api/cron/run-now")
            self.assertEqual(r3.status_code, 409)

            r4 = self.client_a.post(
                "/api/naukri/resolve-question",
                json={"job_id": "question-job", "question": "May we contact you?", "answer": "No", "dry_run": True},
            )
            self.assertEqual(r4.status_code, 409)

            r5 = self.client_a.post(
                "/api/naukri/auto-apply",
                json={"job_url": "https://www.naukri.com/job-listings-1", "dry_run": True},
            )
            self.assertEqual(r5.status_code, 409)

            r6 = self.client_a.post(
                "/api/auto-apply/run",
                json={"url": "https://www.naukri.com/job-listings-1", "dry_run": True},
            )
            self.assertEqual(r6.status_code, 409)

            # User B can acquire independently
            with try_user_execution(self.uid_b, "apply_pipeline") as acquired_b:
                self.assertTrue(acquired_b)

        # Released after normal exit
        self.assertFalse(is_user_execution_active(self.uid_a, "apply_pipeline"))

        # Released on exception
        with self.assertRaises(RuntimeError):
            with try_user_execution(self.uid_a, "apply_pipeline") as acq:
                self.assertTrue(acq)
                raise RuntimeError("boom")
        self.assertFalse(is_user_execution_active(self.uid_a, "apply_pipeline"))

        # Released on asyncio.CancelledError
        async def _cancel_test():
            with try_user_execution(self.uid_a, "apply_pipeline") as acq:
                self.assertTrue(acq)
                raise asyncio.CancelledError()

        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(_cancel_test())
        self.assertFalse(is_user_execution_active(self.uid_a, "apply_pipeline"))

    def test_04_json_store_concurrent_updates_no_lost_writes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "concurrent_ledger.json"
            write_json_atomic(target, {})

            errors = []

            def _worker(idx: int):
                try:
                    update_json_atomic(target, lambda cur: {**cur, f"job_{idx}": {"id": idx}})
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(24)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            final_data = read_json(target, default={})
            self.assertEqual(len(final_data), 24)
            for i in range(24):
                self.assertEqual(final_data[f"job_{i}"]["id"], i)

    def test_05_secrets_encryption_migration_masking_clear_and_bad_key(self):
        # Write plaintext secret directly to user B's settings.json
        settings_path = STORAGE_ROOT / "users" / self.uid_b / "settings.json"
        write_json_atomic(
            settings_path,
            {
                "GROQ_API_KEY": "plaintext-groq-secret",
                "NAUKRI_PASSWORD": "plaintext-naukri-pass",
                "OLLAMA_MODEL": "qwen2.5:14b",
            },
        )

        # Loading user settings migrates plaintext -> enc:v1: on disk and decrypts in memory
        loaded = load_user_settings(self.uid_b)
        self.assertEqual(loaded.GROQ_API_KEY, "plaintext-groq-secret")
        self.assertEqual(loaded.NAUKRI_PASSWORD, "plaintext-naukri-pass")

        on_disk = read_json(settings_path, default={})
        self.assertTrue(is_encrypted(on_disk["GROQ_API_KEY"]))
        self.assertTrue(is_encrypted(on_disk["NAUKRI_PASSWORD"]))
        self.assertNotIn("plaintext-groq-secret", json.dumps(on_disk))

        # Idempotent migration does not double-encrypt
        migrated_again, changed = migrate_plaintext_secrets(on_disk)
        self.assertFalse(changed)
        self.assertEqual(migrated_again["GROQ_API_KEY"], on_disk["GROQ_API_KEY"])
        self.assertEqual(decrypt_secret(migrated_again["GROQ_API_KEY"]), "plaintext-groq-secret")

        # GET responses mask secrets and expose *_configured flags
        api_resp = self.client_b.get("/api/settings/apis")
        self.assertEqual(api_resp.status_code, 200)
        api_json = api_resp.json()
        self.assertEqual(api_json["groq_api_key"], MASK_SENTINEL)
        self.assertTrue(api_json["groq_api_key_configured"])
        self.assertNotIn("plaintext-groq-secret", api_resp.text)

        portal_resp = self.client_b.get("/api/settings/portals")
        self.assertEqual(portal_resp.status_code, 200)
        portal_json = portal_resp.json()
        self.assertEqual(portal_json["naukri_password"], MASK_SENTINEL)
        self.assertTrue(portal_json["naukri_password_configured"])
        self.assertNotIn("plaintext-naukri-pass", portal_resp.text)

        # Posting masked sentinel preserves existing secret
        self.assertEqual(
            self.client_b.post("/api/settings/apis", json={"groq_api_key": MASK_SENTINEL}).status_code,
            200,
        )
        self.assertEqual(load_user_settings(self.uid_b).GROQ_API_KEY, "plaintext-groq-secret")

        # Posting empty string explicitly clears secret
        self.assertEqual(
            self.client_b.post("/api/settings/apis", json={"groq_api_key": ""}).status_code,
            200,
        )
        self.assertEqual(load_user_settings(self.uid_b).GROQ_API_KEY, "")
        self.assertEqual(self.client_b.get("/api/settings/apis").json()["groq_api_key"], "")

        # Bad/invalid master key must fail closed without overwriting settings.json
        before_raw = settings_path.read_text(encoding="utf-8")
        with patch.dict(os.environ, {"JOBBLITZ_MASTER_KEY": "not-a-valid-fernet-key"}):
            with self.assertRaises(RuntimeError):
                encrypt_secret("another-secret")
            with self.assertRaises(RuntimeError):
                load_user_settings(self.uid_b)
        self.assertEqual(settings_path.read_text(encoding="utf-8"), before_raw)

    def test_06_naukri_session_health_expiry_vs_network_error(self):
        from src.automation.naukri_scraper import NaukriJobScraper
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine

        tok = current_user.set(self.uid_a)
        user_cfg = load_user_settings(self.uid_a)
        stok = current_settings.set(user_cfg)
        try:
            scraper = NaukriJobScraper(headless=True)
            state_file = user_cfg.SESSIONS_DIR / "naukri_state.json"

            # 1. Expired auth cookie -> unhealthy (session_expired)
            write_json_atomic(
                state_file,
                {
                    "cookies": [
                        {
                            "name": "nauk_at",
                            "domain": ".naukri.com",
                            "value": "expired-token",
                            "expires": time.time() - 3600,
                        }
                    ]
                },
            )
            health_expired = scraper.check_session_health()
            self.assertFalse(health_expired["healthy"])
            self.assertEqual(health_expired["reason"], "session_expired")

            # scrape_recent_jobs aborts safely without launching Playwright
            jobs = asyncio.run(scraper.scrape_recent_jobs(max_age_days=2))
            self.assertEqual(jobs, [])
            self.assertIsNotNone(scraper.last_session_health)
            self.assertFalse(scraper.last_session_health["healthy"])

            # 2. Valid non-expired cookie -> healthy at cookie pre-check
            write_json_atomic(
                state_file,
                {
                    "cookies": [
                        {
                            "name": "nauk_at",
                            "domain": ".naukri.com",
                            "value": "valid-token",
                            "expires": time.time() + 7200,
                        }
                    ]
                },
            )
            health_ok = scraper.check_session_health()
            self.assertTrue(health_ok["healthy"])

            # 3. DOM login wall vs network error in check_page_authenticated
            engine = NaukriAutoApplyEngine(headless=True, dry_run=True)

            login_page = MagicMock()
            login_page.url = "https://www.naukri.com/nlogin/login"
            login_page.query_selector = AsyncMock(return_value=True)
            login_page.evaluate = AsyncMock(return_value="Login to Naukri")
            res_login = asyncio.run(engine.check_page_authenticated(login_page))
            self.assertFalse(res_login["healthy"])
            self.assertEqual(res_login["reason"], "session_expired")

            net_page = MagicMock()
            net_page.url = "https://www.naukri.com/job-listings-123"
            net_page.query_selector = AsyncMock(side_effect=TimeoutError("net::ERR_TIMED_OUT"))
            net_page.evaluate = AsyncMock(side_effect=TimeoutError("net::ERR_TIMED_OUT"))
            res_net = asyncio.run(engine.check_page_authenticated(net_page))
            self.assertFalse(res_net["healthy"])
            self.assertEqual(res_net["reason"], "network_error")

            # 4. chrome-error:// and browser error text -> network_error (not session_expired)
            chrome_err_page = MagicMock()
            chrome_err_page.url = "chrome-error://chromewebdata/"
            res_chrome = asyncio.run(engine.check_page_authenticated(chrome_err_page))
            self.assertFalse(res_chrome["healthy"])
            self.assertEqual(res_chrome["reason"], "network_error")

            dns_err_page = MagicMock()
            dns_err_page.url = "https://www.naukri.com/job-listings-123"
            dns_err_page.query_selector = AsyncMock(return_value=None)
            dns_err_page.evaluate = AsyncMock(return_value="This site can’t be reached ERR_NAME_NOT_RESOLVED")
            res_dns = asyncio.run(engine.check_page_authenticated(dns_err_page))
            self.assertFalse(res_dns["healthy"])
            self.assertEqual(res_dns["reason"], "network_error")
        finally:
            current_settings.reset(stok)
            current_user.reset(tok)

    def test_07_phase1_1_concurrent_http_worker_cancel_and_single_process(self):
        from src.automation.browser_factory import safe_playwright_exec
        from src.core.locks import enforce_single_process

        # 1. Single-process enforcement rejects WEB_CONCURRENCY > 1
        with patch.dict(os.environ, {"WEB_CONCURRENCY": "2"}):
            with self.assertRaises(RuntimeError):
                enforce_single_process()

        # 2. Real concurrent HTTP requests: first holds execution, second gets 409, user B succeeds
        entered = threading.Event()
        release = threading.Event()

        async def _slow_scrape(*args, **kwargs):
            entered.set()
            release.wait(timeout=5)
            return {"status": "cycle_completed", "jobs_targeted": 0}

        results = {}
        with patch("src.api.main._execute_scrape_and_apply", side_effect=_slow_scrape):
            def _req_a1():
                results["a1"] = self.client_a.post("/api/naukri/scrape-and-apply", json={"dry_run": True}).status_code

            t1 = threading.Thread(target=_req_a1)
            t1.start()
            self.assertTrue(entered.wait(timeout=3))
            results["a2"] = self.client_a.post("/api/naukri/scrape-and-apply", json={"dry_run": True}).status_code
            release.set()
            t1.join(timeout=5)

        self.assertEqual(results["a1"], 200)
        self.assertEqual(results["a2"], 409)

        # 3. Worker-thread completion before lock release on asyncio.CancelledError
        worker_started = threading.Event()
        allow_worker_exit = threading.Event()
        worker_finished = threading.Event()

        async def _blocking_coro():
            worker_started.set()
            allow_worker_exit.wait(timeout=5)
            worker_finished.set()
            return "ok"

        async def _run_cancel():
            async def _guarded():
                with try_user_execution(self.uid_a, "apply_pipeline") as acq:
                    self.assertTrue(acq)
                    return await safe_playwright_exec(_blocking_coro)

            task = asyncio.create_task(_guarded())
            while not worker_started.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.sleep(0.05)
            # Lock must STILL be held because worker thread hasn't exited yet
            self.assertTrue(is_user_execution_active(self.uid_a, "apply_pipeline"))
            self.assertFalse(worker_finished.is_set())
            allow_worker_exit.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(worker_finished.is_set())
            self.assertFalse(is_user_execution_active(self.uid_a, "apply_pipeline"))

        asyncio.run(_run_cancel())

    def test_08_phase1_1_retry_preserves_deletes_and_skips_uncertain(self):
        from src.api.main import _execute_retry_failed_jobs
        from src.automation.cutshort_scraper import CutshortJobScraper
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.naukri_scraper import NaukriJobScraper
        from src.core.profile_repository import ProfileRepository

        tok = current_user.set(self.uid_a)
        user_cfg = load_user_settings(self.uid_a)
        stok = current_settings.set(user_cfg)
        try:
            scraper = NaukriJobScraper(headless=True)
            write_json_atomic(
                scraper.APPLIED_LEDGER_PATH,
                {
                    "j_retry": {"job_id": "j_retry", "title": "Dev", "company": "Acme", "url": "https://naukri.com/j1", "status": "failed", "retry_count": 0},
                    "j_other": {"job_id": "j_other", "title": "Other", "company": "Beta", "url": "https://naukri.com/j2", "status": "applied"},
                    "j_uncertain": {"job_id": "j_uncertain", "title": "Unc", "company": "Gamma", "url": "https://naukri.com/j3", "status": "failed", "uncertain": True},
                },
            )

            async def _mock_apply(*args, **kwargs):
                # Concurrently delete j_other AND j_retry while retry is in flight
                update_json_atomic(scraper.APPLIED_LEDGER_PATH, lambda cur: {k: v for k, v in cur.items() if k not in ("j_other", "j_retry")})
                return {"status": "applied", "message": "done"}

            with patch.object(NaukriAutoApplyEngine, "apply_to_job", side_effect=_mock_apply) as m_apply:
                res = asyncio.run(_execute_retry_failed_jobs(dry_run=True))

            # j_uncertain must NOT be retried; only j_retry was targeted
            self.assertEqual(res["retried_count"], 1)
            self.assertEqual(m_apply.await_count, 1)
            final_ledger = read_json(scraper.APPLIED_LEDGER_PATH, default={})
            self.assertNotIn("j_other", final_ledger)
            self.assertNotIn("j_retry", final_ledger)
            self.assertIn("j_uncertain", final_ledger)

            # Cutshort delta record preserves concurrent applied status
            cs = CutshortJobScraper()
            cs.record_ledger_entry("cs_1", {"job_id": "cs_1", "status": "applied"})
            cs.record_ledger_entry("cs_1", {"job_id": "cs_1", "status": "failed"})
            self.assertEqual(cs.load_ledger()["cs_1"]["status"], "applied")

            # ProfileRepository concurrent save safety (propagate ContextVars into worker threads)
            import contextvars
            prof_errors = []

            def _save_prof(i: int):
                try:
                    p = ProfileRepository().load()
                    p["personal"][f"k_{i}"] = i
                    ProfileRepository().save(p)
                except Exception as exc:
                    prof_errors.append(exc)

            threads = [
                threading.Thread(target=contextvars.copy_context().run, args=(_save_prof, i))
                for i in range(6)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(prof_errors, [])
            self.assertIsInstance(ProfileRepository().load(), dict)
        finally:
            current_settings.reset(stok)
            current_user.reset(tok)

    def test_09_phase1_1_ats_preexisting_text_lever_universal_and_portal_secrets(self):
        from src.automation.ats_engine import AdaptiveExternalApplyEngine

        tok = current_user.set(self.uid_a)
        stok = current_settings.set(load_user_settings(self.uid_a))
        try:
            async def _run():
                # 1. Preexisting confirmation text + generic ?status=complete URL must be rejected
                page = MagicMock()
                page.url = "https://boards.greenhouse.io/acme/jobs/1"
                page.inner_text = AsyncMock(return_value="Note: Thank you for applying before Friday.")
                page.query_selector = AsyncMock(return_value=None)
                page.evaluate = AsyncMock(return_value=False)

                btn = MagicMock()
                btn.is_visible = AsyncMock(return_value=True)
                btn.scroll_into_view_if_needed = AsyncMock()

                async def _nav_generic():
                    page.url = "https://boards.greenhouse.io/acme/jobs/1?status=complete"

                btn.click = AsyncMock(side_effect=_nav_generic)
                eng = AdaptiveExternalApplyEngine(page, {"personal": {}})
                res = await eng._submit_and_verify(btn, "greenhouse", dry_run=False)
                self.assertEqual(res["status"], "failed")
                self.assertTrue(res.get("uncertain"))

                # 2. _apply_lever_flow routes through _submit_and_verify (missing submit -> failed)
                lever_page = MagicMock()
                lever_page.url = "https://jobs.lever.co/acme/1"
                lever_page.query_selector = AsyncMock(return_value=None)
                lever_page.query_selector_all = AsyncMock(return_value=[])
                lever_page.wait_for_selector = AsyncMock(side_effect=TimeoutError("no file"))
                lever_eng = AdaptiveExternalApplyEngine(lever_page, {"personal": {}})
                lever_res = await lever_eng._apply_lever_flow(Path("missing.pdf"), is_dubai=False, dry_run=False)
                self.assertEqual(lever_res["status"], "failed")

                # 3. _execute_universal_multistep_flow routes live submit through _submit_and_verify
                uni_page = MagicMock()
                uni_page.url = "https://careers.acme.test/apply"
                uni_page.wait_for_load_state = AsyncMock()
                uni_page.inner_text = AsyncMock(return_value="Application Form")
                uni_page.query_selector = AsyncMock(return_value=None)
                uni_page.query_selector_all = AsyncMock(return_value=[])
                uni_page.evaluate = AsyncMock(return_value=False)
                uni_page.screenshot = AsyncMock()
                uni_btn = MagicMock()
                uni_btn.is_visible = AsyncMock(return_value=True)
                uni_btn.scroll_into_view_if_needed = AsyncMock()
                uni_btn.click = AsyncMock()
                uni_eng = AdaptiveExternalApplyEngine(uni_page, {"personal": {}})
                uni_eng._has_form_fields = AsyncMock(return_value=True)
                uni_eng._fill_standard_contact_fields = AsyncMock()
                uni_eng._upload_file = AsyncMock(return_value=True)
                uni_eng._adaptively_answer_visible_questions = AsyncMock(return_value={"answered": [], "unknown": []})
                uni_eng._accept_all_consent_checkboxes = AsyncMock()
                uni_eng._find_submit_button = AsyncMock(return_value=uni_btn)
                uni_res = await uni_eng._execute_universal_multistep_flow(Path("missing.pdf"), False, dry_run=False, max_steps=1)
                self.assertEqual(uni_res["status"], "failed")
                self.assertTrue(uni_res.get("uncertain"))

            asyncio.run(_run())
        finally:
            current_settings.reset(stok)
            current_user.reset(tok)

        # 4. Omitted/None secret preserves value; portal password preserve/clear; corrupt/missing .secret.key fails closed
        self.assertEqual(self.client_a.post("/api/settings/portals", json={"naukri_password": "secret-naukri-pw"}).status_code, 200)
        self.assertEqual(self.client_a.post("/api/settings/portals", json={"naukri_password": MASK_SENTINEL}).status_code, 200)
        self.assertEqual(load_user_settings(self.uid_a).NAUKRI_PASSWORD, "secret-naukri-pw")
        self.assertEqual(self.client_a.post("/api/settings/portals", json={"naukri_password": None}).status_code, 200)
        self.assertEqual(load_user_settings(self.uid_a).NAUKRI_PASSWORD, "secret-naukri-pw")
        self.assertEqual(self.client_a.post("/api/settings/portals", json={"naukri_password": ""}).status_code, 200)
        self.assertEqual(load_user_settings(self.uid_a).NAUKRI_PASSWORD, "")

        # Corrupt .secret.key on disk fails closed
        key_file = STORAGE_ROOT / ".secret.key"
        orig_key = key_file.read_text(encoding="utf-8") if key_file.exists() else None
        try:
            key_file.write_text("corrupt-key-data", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                encrypt_secret("x")
        finally:
            if orig_key is not None:
                key_file.write_text(orig_key, encoding="utf-8")

    def test_10_phase1_2_uncertain_propagation_persistence_and_exception_guard(self):
        from src.automation.ats_engine import AdaptiveExternalApplyEngine
        from src.automation.cutshort_scraper import CutshortJobScraper
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.naukri_scraper import NaukriJobScraper
        from src.automation.portal_apply_engine import MultiPortalApplyEngine

        tok = current_user.set(self.uid_a)
        stok = current_settings.set(load_user_settings(self.uid_a))
        try:
            # 1. Path 3 propagates uncertain=True from AdaptiveExternalApplyEngine
            async def _test_path3():
                eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
                page = MagicMock()
                page.url = "https://boards.greenhouse.io/acme/jobs/1"
                page.screenshot = AsyncMock()
                page.query_selector = AsyncMock(return_value=None)
                page.wait_for_load_state = AsyncMock()
                ctx = MagicMock()
                ctx.pages = [page]
                ctx.wait_for_event = AsyncMock()
                with patch(
                    "src.core.profile_repository.ProfileRepository.get_persistent_resume_path",
                    return_value=Path("fixture.pdf"),
                ), patch.object(
                    AdaptiveExternalApplyEngine,
                    "apply_adaptively",
                    new=AsyncMock(return_value={"portal_type": "greenhouse", "status": "failed", "uncertain": True, "message": "unconfirmed"}),
                ):
                    return await eng._execute_path_3_external(
                        context=ctx,
                        page=page,
                        is_dubai=False,
                        dry_run=False,
                        timestamp="20261204",
                        job_info={"job_id": "n_p3_1", "title": "Eng", "company": "Acme"},
                    )

            p3_res = asyncio.run(_test_path3())
            self.assertEqual(p3_res["status"], "failed")
            self.assertTrue(p3_res.get("uncertain"))

            # 2. MultiPortalApplyEngine propagates uncertain=True
            async def _test_portal():
                mpe = MultiPortalApplyEngine(platform="indeed", headless=True, dry_run=False)
                page = MagicMock()
                page.url = "https://boards.greenhouse.io/acme/jobs/2"
                page.screenshot = AsyncMock()
                with patch(
                    "src.core.profile_repository.ProfileRepository.get_persistent_resume_path",
                    return_value=Path("fixture.pdf"),
                ), patch.object(
                    AdaptiveExternalApplyEngine,
                    "apply_adaptively",
                    new=AsyncMock(return_value={"portal_type": "greenhouse", "status": "failed", "uncertain": True, "message": "unconfirmed"}),
                ):
                    return await mpe._apply_universal(MagicMock(), page, False, False, "20261204", {"job_id": "ind_1"})

            mpe_res = asyncio.run(_test_portal())
            self.assertEqual(mpe_res["status"], "failed")
            self.assertTrue(mpe_res.get("uncertain"))

            # 3. Cutshort scraper persists uncertain across reload and blocks auto-retry
            cs = CutshortJobScraper()
            fake_jobs = [{"job_id": "cs_unc_1", "title": "AI", "company": "Startup", "url": "https://cutshort.io/job/1", "location": "Pune"}]
            with patch.object(cs, "scrape_jobs", new=AsyncMock(return_value=fake_jobs)), patch.object(
                NaukriAutoApplyEngine,
                "apply_to_job",
                new=AsyncMock(return_value={"status": "failed", "uncertain": True, "message": "unconfirmed"}),
            ):
                asyncio.run(cs.run_autonomous_apply_cycle(max_jobs_to_apply=1, dry_run=False))

            reloaded = CutshortJobScraper().load_ledger()
            self.assertTrue(reloaded["cs_unc_1"].get("uncertain"))

            with patch.object(cs, "scrape_jobs", new=AsyncMock(return_value=fake_jobs)), patch.object(
                NaukriAutoApplyEngine,
                "apply_to_job",
                new=AsyncMock(return_value={"status": "applied"}),
            ) as second_apply:
                asyncio.run(cs.run_autonomous_apply_cycle(max_jobs_to_apply=1, dry_run=False))
                self.assertEqual(second_apply.await_count, 0)

            # 4. Naukri exception path never overwrites existing applied/submitted/uncertain records
            ns = NaukriJobScraper(headless=True)
            ns._record_ledger_entry("n_keep_1", {"job_id": "n_keep_1", "status": "applied"})
            ns._record_ledger_entry("n_keep_1", {"job_id": "n_keep_1", "status": "failed", "message": "exception"})
            self.assertEqual(ns.load_applied_ledger()["n_keep_1"]["status"], "applied")
        finally:
            current_settings.reset(stok)
            current_user.reset(tok)

    def test_11_phase1_2_subprocess_process_lock_and_acl_fail_closed(self):
        import subprocess
        import sys
        from src.core.secrets import get_fernet

        with tempfile.TemporaryDirectory() as root1, tempfile.TemporaryDirectory() as root2:
            holder_code = (
                "import sys, time; "
                "from pathlib import Path; "
                "from src.core.locks import acquire_process_lock; "
                "acquire_process_lock(Path(sys.argv[1])); "
                "print('LOCKED', flush=True); "
                "sys.stdin.readline()"
            )
            contender_code = (
                "import sys; "
                "from pathlib import Path; "
                "from src.core.locks import acquire_process_lock; "
                "acquire_process_lock(Path(sys.argv[1])); "
                "print('ACQUIRED', flush=True)"
            )
            p1 = subprocess.Popen(
                [sys.executable, "-c", holder_code, root1],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                line = p1.stdout.readline().strip()
                self.assertEqual(line, "LOCKED")

                # Same storage root in second process must fail fast
                p2 = subprocess.run(
                    [sys.executable, "-c", contender_code, root1],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertNotEqual(p2.returncode, 0)
                self.assertIn("storage lock", p2.stderr)

                # Different storage root succeeds independently
                p3 = subprocess.run(
                    [sys.executable, "-c", contender_code, root2],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(p3.returncode, 0, p3.stderr)
                self.assertIn("ACQUIRED", p3.stdout)
            finally:
                p1.stdin.write("exit\n")
                p1.stdin.flush()
                p1.wait(timeout=5)

            # After holder exits, another process can acquire root1
            p4 = subprocess.run(
                [sys.executable, "-c", contender_code, root1],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(p4.returncode, 0, p4.stderr)

        # Windows icacls failure fails closed without leaving unprotected .secret.key
        with tempfile.TemporaryDirectory() as key_root:
            with patch.dict(os.environ, {"JOB_HUNT_STORAGE_ROOT": key_root, "JOBBLITZ_MASTER_KEY": ""}):
                if os.name == "nt":
                    fake_proc = MagicMock(returncode=1)
                    with patch("src.core.secrets.subprocess.run", return_value=fake_proc):
                        with self.assertRaises(RuntimeError):
                            get_fernet()
                else:
                    with patch("src.core.secrets.os.chmod", side_effect=OSError("chmod denied")):
                        with self.assertRaises(RuntimeError):
                            get_fernet()
                self.assertFalse((Path(key_root) / ".secret.key").exists())



if __name__ == "__main__":
    unittest.main()
