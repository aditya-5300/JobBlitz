"""Phase 2.1 regression tests reproducing P2-DEF-01..04, Alembic upgrades/rollbacks, and concurrency."""
import asyncio
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from config.settings import load_user_settings
from src.core.db.engine import dispose_all_engines, get_engine, get_session, init_db
from src.core.db.models import JobQueueItem, utc_now
from src.core.db.store import (
    claim_next_job,
    claim_specific_job,
    complete_job_lease,
    enqueue_job,
    list_active_cron_users,
    list_queue_items,
    load_applications,
    load_cron_state,
    reconcile_uncertain_job,
    recover_expired_leases,
    renew_job_lease,
    save_cron_state,
    upsert_application,
)
from src.core.user_context import current_settings, current_user


class Phase21RegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._prev_storage = os.environ.get("JOB_HUNT_STORAGE_ROOT")
        cls._prev_db_url = os.environ.get("JOBBLITZ_DATABASE_URL")
        cls._tmp_dir = Path(tempfile.mkdtemp(prefix="jobblitz_p21_"))
        os.environ["JOB_HUNT_STORAGE_ROOT"] = str(cls._tmp_dir)
        os.environ.pop("JOBBLITZ_DATABASE_URL", None)
        dispose_all_engines()
        init_db()
        cls.uid = "p21_user_a"
        cls.uid_b = "p21_user_b"
        (cls._tmp_dir / "users" / cls.uid / "data").mkdir(parents=True, exist_ok=True)
        (cls._tmp_dir / "users" / cls.uid_b / "data").mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls) -> None:
        dispose_all_engines()
        if cls._prev_storage is None:
            os.environ.pop("JOB_HUNT_STORAGE_ROOT", None)
        else:
            os.environ["JOB_HUNT_STORAGE_ROOT"] = cls._prev_storage
        if cls._prev_db_url is not None:
            os.environ["JOBBLITZ_DATABASE_URL"] = cls._prev_db_url
        shutil.rmtree(cls._tmp_dir, ignore_errors=True)

    def _run_in_user_scope(self, uid: str, fn):
        tok = current_user.set(uid)
        stok = current_settings.set(load_user_settings(uid))
        try:
            return fn()
        finally:
            current_settings.reset(stok)
            current_user.reset(tok)

    def test_01_p2_def_01_dry_run_never_blocks_live_or_overwrites_live(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.naukri_scraper import NaukriJobScraper

        jid = "p21_dry_to_live_1"
        upsert_application(
            self.uid,
            jid,
            {
                "job_id": jid,
                "title": "GenAI Engineer",
                "company": "Acme AI",
                "url": "https://naukri.com/job/p21_dry_to_live_1",
                "location": "Pune",
                "status": "applied",
                "dry_run": True,
            },
            portal="naukri",
        )

        # Dry-run enqueue is deduplicated, but Live Mode enqueue is allowed
        dry_enq = enqueue_job(self.uid, jid, portal="naukri", dry_run=True, payload={"title": "GenAI Engineer"})
        self.assertFalse(dry_enq["enqueued"])
        live_enq = enqueue_job(self.uid, jid, portal="naukri", dry_run=False, payload={"title": "GenAI Engineer"})
        self.assertTrue(live_enq["enqueued"])

        # Complete the queued item cleanly before running scraper cycle
        claim = claim_specific_job(self.uid, jid, worker_id="cleanup", dry_run=False)
        self.assertIsNotNone(claim)
        self.assertTrue(complete_job_lease(self.uid, claim["queue_id"], "cleanup", "completed"))

        # Run real NaukriJobScraper.run_autonomous_apply_cycle in Live Mode (dry_run=False)
        fake_jobs = [
            {
                "job_id": jid,
                "title": "GenAI Engineer",
                "company": "Acme AI",
                "url": "https://naukri.com/job/p21_dry_to_live_1",
                "location": "Pune",
                "age_days": 1,
                "date_posted_str": "1 day ago",
            }
        ]

        async def _run():
            scraper = NaukriJobScraper(headless=True)
            with patch.object(scraper, "scrape_recent_jobs", new=AsyncMock(return_value=fake_jobs)), patch.object(
                NaukriAutoApplyEngine,
                "apply_to_job",
                new=AsyncMock(return_value={"status": "applied", "path": "path_1", "message": "Live applied"}),
            ):
                return await scraper.run_autonomous_apply_cycle(max_jobs_to_apply=5, dry_run=False)

        res = self._run_in_user_scope(self.uid, lambda: asyncio.run(_run()))
        self.assertEqual(res["jobs_targeted"], 1)
        apps = load_applications(self.uid)
        self.assertEqual(apps[jid]["status"], "applied")
        self.assertFalse(apps[jid]["dry_run"])

        # Confirmed live application cannot be overwritten by a dry_run or failed record
        self.assertFalse(
            upsert_application(
                self.uid,
                jid,
                {"job_id": jid, "status": "applied", "dry_run": True, "message": "dry overwrite"},
                portal="naukri",
            )
        )
        self.assertFalse(
            upsert_application(
                self.uid,
                jid,
                {"job_id": jid, "status": "failed", "dry_run": False, "message": "fail overwrite"},
                portal="naukri",
            )
        )
        self.assertFalse(load_applications(self.uid)[jid]["dry_run"])

    def test_02_p2_def_02_lease_renewal_stale_worker_and_uncertain_recovery(self):
        jid = "p21_lease_uncertain_1"
        enqueue_job(self.uid, jid, portal="naukri", dry_run=False, payload={"title": "LLM Lead"})
        claim = claim_next_job(self.uid, worker_id="worker_a", lease_seconds=60)
        self.assertIsNotNone(claim)

        # Renewal succeeds for owner and fails for stale worker
        self.assertTrue(renew_job_lease(self.uid, claim["queue_id"], "worker_a", lease_seconds=120))
        self.assertFalse(renew_job_lease(self.uid, claim["queue_id"], "worker_stale", lease_seconds=120))

        # Stale worker cannot complete lease
        self.assertFalse(complete_job_lease(self.uid, claim["queue_id"], "worker_stale", "completed"))

        # Simulate crash / expired lease -> must become 'uncertain' (never 'queued')
        with get_session(immediate=True) as s:
            row = s.get(JobQueueItem, claim["queue_id"])
            row.lease_expires_at = utc_now() - timedelta(seconds=5)

        recovered = recover_expired_leases(self.uid)
        self.assertEqual(recovered, 1)

        # Original worker is now rejected as stale because lease expired
        self.assertFalse(complete_job_lease(self.uid, claim["queue_id"], "worker_a", "completed"))

        # Both queue item and application record are 'uncertain' and blocked from auto-retry
        q_items = [q for q in list_queue_items(self.uid) if q["job_id"] == jid]
        self.assertEqual(q_items[0]["status"], "uncertain")
        apps = load_applications(self.uid)
        self.assertTrue(apps[jid]["uncertain"])
        self.assertEqual(apps[jid]["status"], "uncertain")
        self.assertFalse(enqueue_job(self.uid, jid, portal="naukri", dry_run=False)["enqueued"])
        self.assertIsNone(claim_specific_job(self.uid, jid, worker_id="worker_b", dry_run=False))

        # Explicit reconciliation allows retry
        self.assertTrue(reconcile_uncertain_job(self.uid, jid, resolution="mark_failed"))
        self.assertFalse(load_applications(self.uid)[jid].get("uncertain", False))
        self.assertTrue(enqueue_job(self.uid, jid, portal="naukri", dry_run=False)["enqueued"])

    def test_03_p2_def_02_cancellation_marks_uncertain(self):
        from src.automation.apply_cycle_helper import execute_leased_apply_cycle

        jid = "p21_cancel_1"
        job = {"job_id": jid, "title": "Cancelled Role", "company": "Beta", "url": "https://naukri.com/c1", "location": "Pune"}
        records = {}

        def _rec(k, entry):
            upsert_application(self.uid, k, entry, portal="naukri")
            records[k] = entry
            return records

        async def _cancel_apply(_job):
            raise asyncio.CancelledError()

        async def _run():
            await execute_leased_apply_cycle(
                apply_queue=[job],
                ledger={},
                portal="naukri",
                source_workflow="batch_apply",
                dry_run=False,
                excluded_companies=[],
                apply_fn=_cancel_apply,
                record_fn=_rec,
                delay_seconds=0.0,
            )

        with self.assertRaises(asyncio.CancelledError):
            self._run_in_user_scope(self.uid, lambda: asyncio.run(_run()))

        self.assertTrue(load_applications(self.uid)[jid]["uncertain"])
        self.assertEqual(load_applications(self.uid)[jid]["status"], "uncertain")

    def test_04_p2_def_03_concurrent_scraper_loops_and_secondary_portals(self):
        from src.automation.cutshort_scraper import CutshortJobScraper
        from src.automation.hirist_scraper import HiristJobScraper
        from src.automation.indeed_scraper import IndeedJobScraper
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.naukri_scraper import NaukriJobScraper
        from src.automation.wellfound_scraper import WellfoundJobScraper

        shared_job = {
            "job_id": "p21_shared_1",
            "title": "AI Architect",
            "company": "SharedCorp",
            "url": "https://naukri.com/shared_1",
            "location": "Pune",
            "age_days": 1,
            "date_posted_str": "Today",
        }
        job_b = {
            "job_id": "p21_indep_2",
            "title": "ML Engineer",
            "company": "IndepCorp",
            "url": "https://naukri.com/indep_2",
            "location": "Pune",
            "age_days": 1,
            "date_posted_str": "Today",
        }

        entered_shared = threading.Event()
        release_shared = threading.Event()
        applied_urls = []
        url_lock = threading.Lock()

        async def _mock_apply(self_engine, job_url: str, **kwargs):
            with url_lock:
                applied_urls.append(job_url)
            if job_url == shared_job["url"]:
                entered_shared.set()
                await asyncio.to_thread(release_shared.wait, 5)
            return {"status": "applied", "path": "path_1", "message": "ok"}

        results = {}

        def _run_batch():
            async def _coro():
                s = NaukriJobScraper(headless=True)
                with patch.object(s, "scrape_recent_jobs", new=AsyncMock(return_value=[shared_job])):
                    return await s.run_autonomous_apply_cycle(max_jobs_to_apply=5, dry_run=False, source_workflow="batch_apply")
            results["batch"] = self._run_in_user_scope(self.uid, lambda: asyncio.run(_coro()))

        def _run_autopilot():
            entered_shared.wait(timeout=5)
            async def _coro():
                s = NaukriJobScraper(headless=True)
                with patch.object(s, "scrape_recent_jobs", new=AsyncMock(return_value=[shared_job, job_b])):
                    return await s.run_autonomous_apply_cycle(max_jobs_to_apply=5, dry_run=False, source_workflow="autopilot")
            results["autopilot"] = self._run_in_user_scope(self.uid, lambda: asyncio.run(_coro()))

        with patch.object(NaukriAutoApplyEngine, "apply_to_job", new=_mock_apply):
            t1 = threading.Thread(target=_run_batch)
            t2 = threading.Thread(target=_run_autopilot)
            t1.start()
            t2.start()
            self.assertTrue(entered_shared.wait(timeout=5))
            # Give autopilot time to skip shared_job and process job_b independently
            t2.join(timeout=5)
            release_shared.set()
            t1.join(timeout=5)

        # shared_job must be applied ONLY ONCE across both concurrent loops; job_b still completes independently
        self.assertEqual(applied_urls.count(shared_job["url"]), 1)
        self.assertEqual(applied_urls.count(job_b["url"]), 1)

        # Secondary portals (Cutshort, Indeed, Wellfound, Hirist) must also use SQLite leases
        secondary_cases = [
            ("cutshort", CutshortJobScraper, "cs_p21_1", "https://cutshort.io/job/1"),
            ("indeed", IndeedJobScraper, "ind_p21_1", "https://indeed.com/viewjob?jk=1"),
            ("wellfound", WellfoundJobScraper, "wf_p21_1", "https://wellfound.com/jobs/1"),
            ("hirist", HiristJobScraper, "hirist_p21_1", "https://hirist.tech/j/1"),
        ]
        for portal, cls_type, jid, url in secondary_cases:
            fake = [{"job_id": jid, "title": f"{portal} AI", "company": "Co", "url": url, "location": "Pune", "source": portal, "age_days": 1}]
            # Pre-lease the job to simulate a concurrent worker holding it
            claim = claim_specific_job(self.uid, jid, worker_id="other_worker", portal=portal, dry_run=True)
            self.assertIsNotNone(claim)

            async def _run_sec():
                sc = cls_type(headless=True)
                if portal == "cutshort":
                    with patch.object(sc, "scrape_jobs", new=AsyncMock(return_value=fake)):
                        return await sc.run_autonomous_apply_cycle(max_jobs_to_apply=5, dry_run=True, source_workflow="autopilot")
                if portal == "hirist":
                    with patch.object(sc, "scrape_jobs", new=AsyncMock(return_value=fake)):
                        return await sc.run_autonomous_apply_cycle(max_jobs_to_apply=5, dry_run=True, source_workflow="autopilot")
                mod = f"src.automation.{portal}_scraper"
                scrape_fn = f"_scrape_{portal}_jobs"
                with patch(f"{mod}.{scrape_fn}", return_value=fake):
                    return await sc.run_autonomous_apply_cycle(max_jobs_to_apply=5, dry_run=True, source_workflow="autopilot")

            sec_res = self._run_in_user_scope(self.uid, lambda: asyncio.run(_run_sec()))
            # Because another worker held the lease, secondary scraper skipped applying!
            self.assertEqual(len(sec_res["applications_executed"]), 0)
            complete_job_lease(self.uid, claim["queue_id"], "other_worker", "completed")

    def test_05_p2_def_04_scheduler_cooldown_and_disabled_preservation(self):
        from src.automation.hourly_apply_cron import HourlyApplyCron

        future_next = (datetime.now() + timedelta(seconds=180)).isoformat()
        save_cron_state(
            self.uid,
            {
                "is_running": True,
                "dry_run": True,
                "active_portals": ["naukri"],
                "last_run": datetime.now().isoformat(),
                "next_run": future_next,
                "total_cycles": 2,
            },
        )

        def _check_delay():
            cron = HourlyApplyCron()
            return cron._compute_initial_delay_seconds(), cron.dry_run, cron.next_run

        delay, dry_mode, next_run = self._run_in_user_scope(self.uid, _check_delay)
        self.assertGreater(delay, 120.0)
        self.assertTrue(dry_mode)
        self.assertEqual(next_run, future_next)

        # Disabled schedules must never appear in startup recovery
        save_cron_state(self.uid, {"is_running": False})
        active_users = [r for r in list_active_cron_users() if r["user_id"] == self.uid]
        self.assertEqual(len(active_users), 0)

    def test_06_alembic_upgrade_downgrade_partial_unique_index_and_user_isolation(self):
        iso_dir = Path(tempfile.mkdtemp(prefix="jobblitz_alembic_"))
        try:
            db_file = iso_dir / "fresh.sqlite3"
            url = f"sqlite:///{db_file.as_posix()}"
            cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
            cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
            cfg.set_main_option("sqlalchemy.url", url)

            command.upgrade(cfg, "head")
            eng = get_engine(url)
            tables = set(inspect(eng).get_table_names())
            self.assertTrue({"applications", "job_queue", "pending_questions", "cron_state", "alembic_version"}.issubset(tables))

            # Verify partial unique index prevents duplicate active ('queued', 'leased') claims at DB level
            with eng.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO job_queue (user_id, job_id, portal, source_workflow, title, company, url, location, status, priority, attempts, max_attempts, created_at, updated_at) "
                        "VALUES ('u1', 'j1', 'naukri', 'batch_apply', 'T', 'C', 'U', 'L', 'queued', 0, 0, 3, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    )
                )
            with self.assertRaises(IntegrityError):
                with eng.begin() as conn:
                    conn.execute(
                        text(
                            "INSERT INTO job_queue (user_id, job_id, portal, source_workflow, title, company, url, location, status, priority, attempts, max_attempts, created_at, updated_at) "
                            "VALUES ('u1', 'j1', 'naukri', 'autopilot', 'T', 'C', 'U', 'L', 'leased', 0, 1, 3, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                        )
                    )

            # Downgrade to 0001 and re-upgrade to head
            command.downgrade(cfg, "0001_phase2_initial")
            command.upgrade(cfg, "head")
            dispose_all_engines()
        finally:
            shutil.rmtree(iso_dir, ignore_errors=True)

        # Verify user isolation on queue & applications
        enqueue_job(self.uid, "iso_job_1", dry_run=True, payload={"title": "User A Job"})
        self.assertEqual([q for q in list_queue_items(self.uid_b) if q["job_id"] == "iso_job_1"], [])

    def test_07_browser_factory_concurrent_state_access_safe(self):
        from src.automation.browser_factory import BrowserFactory, _get_state_lock

        bf = self._run_in_user_scope(self.uid, lambda: BrowserFactory("naukri", headless=True))
        state_path = self._tmp_dir / "users" / self.uid / "sessions" / "naukri_state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        bf.state_file = state_path
        lock = _get_state_lock(state_path)
        with lock:
            state_path.write_text(json.dumps({"cookies": [{"name": "sid", "value": "abc"}], "origins": []}), encoding="utf-8")

        errors = []

        def _reader():
            try:
                for _ in range(25):
                    data = bf._read_saved_state_dict()
                    if data is None or not data.get("cookies"):
                        errors.append("read_none")
            except Exception as exc:
                errors.append(str(exc))

        def _writer():
            try:
                for i in range(25):
                    tmp = state_path.with_name(f"naukri_state.json.{i}.tmp")
                    tmp.write_text(json.dumps({"cookies": [{"name": "sid", "value": f"v{i}"}], "origins": []}), encoding="utf-8")
                    BrowserFactory._atomic_replace_state(tmp, state_path)
            except Exception as exc:
                errors.append(str(exc))

        t1 = threading.Thread(target=_reader)
        t2 = threading.Thread(target=_writer)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        self.assertEqual(errors, [])

    def test_08_status_specific_claim_messages_and_cancel_propagation(self):
        from src.api.main import _execute_scrape_and_apply
        from src.automation.indeed_scraper import IndeedJobScraper
        from src.automation.pending_questions_manager import PendingQuestionsManager

        # 1. Active lease -> Processing message
        jid_busy = "msg_busy_1"
        upsert_application(
            self.uid,
            jid_busy,
            {"job_id": jid_busy, "url": "https://naukri.com/msg_busy_1", "status": "failed", "dry_run": False},
            portal="naukri",
        )
        c_busy = claim_specific_job(
            self.uid,
            jid_busy,
            worker_id="w_active",
            dry_run=False,
            payload={"url": "https://naukri.com/msg_busy_1"},
        )
        self.assertIsNotNone(c_busy)

        async def _reapply(jid):
            return await PendingQuestionsManager().resolve_and_reapply(jid, "Notice Period", "30 days", dry_run=False)

        res_busy = self._run_in_user_scope(self.uid, lambda: asyncio.run(_reapply(jid_busy)))
        self.assertEqual(res_busy["status"], "busy_job")
        self.assertEqual(res_busy["message"], "Another workflow is currently applying to this job. Please try again later.")
        complete_job_lease(self.uid, c_busy["queue_id"], "w_active", "completed")

        # 2. Uncertain record -> Uncertain message
        jid_unc = "msg_unc_1"
        upsert_application(
            self.uid,
            jid_unc,
            {"job_id": jid_unc, "url": "https://naukri.com/msg_unc_1", "status": "uncertain", "uncertain": True, "dry_run": False},
            portal="naukri",
        )
        res_unc = self._run_in_user_scope(self.uid, lambda: asyncio.run(_reapply(jid_unc)))
        self.assertEqual(res_unc["status"], "uncertain")
        self.assertEqual(
            res_unc["message"],
            "The previous application attempt could not be verified. Please review the application status before retrying.",
        )

        # 3. Confirmed live applied record -> Applied message
        jid_app = "msg_app_1"
        upsert_application(
            self.uid,
            jid_app,
            {"job_id": jid_app, "url": "https://naukri.com/msg_app_1", "status": "applied", "dry_run": False},
            portal="naukri",
        )
        res_app = self._run_in_user_scope(self.uid, lambda: asyncio.run(_reapply(jid_app)))
        self.assertEqual(res_app["status"], "already_applied")
        self.assertEqual(
            res_app["message"],
            "This job application has already been successfully submitted and verified. No further action is required.",
        )

        # 4. _execute_scrape_and_apply propagates CancelledError cleanly (F2-01)
        async def _cancel_scrape():
            with patch.object(IndeedJobScraper, "run_autonomous_apply_cycle", new=AsyncMock(side_effect=asyncio.CancelledError())):
                await _execute_scrape_and_apply(1, 20, "Pune", True, portals=["indeed"])

        with self.assertRaises(asyncio.CancelledError):
            self._run_in_user_scope(self.uid, lambda: asyncio.run(_cancel_scrape()))

    def test_09_confirmed_live_apply_auto_clears_pending_questions(self):
        from src.automation.pending_questions_manager import PendingQuestionsManager

        jid = "sync_pq_1"

        def _add():
            return PendingQuestionsManager().add_pending_question(
                job_id=jid,
                title="Full Stack .Net Developer",
                company="Target Company",
                url="https://naukri.com/job/sync_pq_1",
                location="Pune",
                question="Are you available for virtual interview tomorrow?",
                choices=["Yes", "No"],
            )

        self._run_in_user_scope(self.uid, _add)
        self.assertIn(jid, self._run_in_user_scope(self.uid, lambda: PendingQuestionsManager().load_pending()))

        # Dry-run or uncertain application must NOT clear the pending question
        upsert_application(
            self.uid,
            jid,
            {"job_id": jid, "status": "applied", "dry_run": True},
            portal="naukri",
        )
        self.assertIn(jid, self._run_in_user_scope(self.uid, lambda: PendingQuestionsManager().load_pending()))

        # Confirmed live submission MUST automatically remove the job from Action Center
        upsert_application(
            self.uid,
            jid,
            {"job_id": jid, "status": "applied", "dry_run": False},
            portal="naukri",
        )
        self.assertNotIn(jid, self._run_in_user_scope(self.uid, lambda: PendingQuestionsManager().load_pending()))

        # Attempting to re-add a pending question for a confirmed live job must be ignored
        self._run_in_user_scope(self.uid, _add)
        self.assertNotIn(jid, self._run_in_user_scope(self.uid, lambda: PendingQuestionsManager().load_pending()))

    def test_10_phase2_2_strict_post_submit_and_affected_adapters(self):
        from unittest.mock import MagicMock
        from src.automation.ats_engine import strict_post_submit_verify
        from src.automation.portal_apply_engine import MultiPortalApplyEngine

        def _make_page(pre_url, post_url, pre_body, post_body, has_pw=False, has_captcha=False, has_invalid=False):
            page = MagicMock()
            page.url = pre_url
            bodies = [pre_body, post_body]
            urls = [pre_url, post_url]

            async def _inner_text(_sel):
                return bodies.pop(0) if len(bodies) > 1 else bodies[0]

            async def _qs(sel):
                if "password" in sel:
                    return MagicMock() if has_pw else None
                if "captcha" in sel or "recaptcha" in sel:
                    return MagicMock() if has_captcha else None
                return None

            async def _eval(_script):
                return has_invalid

            page.inner_text = _inner_text
            page.query_selector = _qs
            page.evaluate = _eval

            btn = MagicMock()
            btn.is_visible = AsyncMock(return_value=True)
            btn.scroll_into_view_if_needed = AsyncMock(return_value=None)

            async def _click():
                page.url = urls[1]

            btn.click = _click
            return page, btn

        # Missing submit button -> failed
        p_miss, _ = _make_page("https://x.com/apply", "https://x.com/apply", "", "")
        res_miss = asyncio.run(strict_post_submit_verify(p_miss, None, "workday", dry_run=False))
        self.assertEqual(res_miss["status"], "failed")

        # Pre-existing phrase + generic redirect -> uncertain (not applied)
        p_pre, b_pre = _make_page(
            "https://x.com/apply",
            "https://x.com/dashboard",
            "Thank you for applying with us earlier.",
            "Thank you for applying with us earlier.",
        )
        res_pre = asyncio.run(strict_post_submit_verify(p_pre, b_pre, "cutshort", dry_run=False))
        self.assertTrue(res_pre.get("uncertain"))
        self.assertNotEqual(res_pre["status"], "applied")

        # Newly appeared confirmation phrase -> applied
        p_ok, b_ok = _make_page(
            "https://x.com/apply",
            "https://x.com/apply",
            "Submit your resume",
            "Your application has been submitted successfully.",
        )
        res_ok = asyncio.run(strict_post_submit_verify(p_ok, b_ok, "hirist", dry_run=False))
        self.assertEqual(res_ok["status"], "applied")

        # Indeed modal exiting without reaching Submit button -> failed (not applied)
        async def _indeed_no_submit():
            eng = self._run_in_user_scope(self.uid, lambda: MultiPortalApplyEngine(platform="indeed", headless=True, dry_run=False))
            fake_page = MagicMock()
            fake_page.query_selector = AsyncMock(return_value=None)
            return await eng._step_through_indeed_modal(fake_page, Path("nonexistent.pdf"), dry_run=False)

        with patch("asyncio.sleep", new=AsyncMock(return_value=None)):
            ind_res = asyncio.run(_indeed_no_submit())
        self.assertEqual(ind_res["status"], "failed")

    def test_11_phase2_2_lease_heartbeat_reconcile_auth_and_dry_run_to_live_failure(self):
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.automation.apply_cycle_helper import LeaseLostError, run_with_lease_heartbeat

        # 1. Lease renewal heartbeat extends active lease
        jid_hb = "p22_hb_1"
        c_hb = claim_specific_job(self.uid, jid_hb, worker_id="w_hb", lease_seconds=30, dry_run=False)
        self.assertIsNotNone(c_hb)

        async def _long_ok():
            await asyncio.sleep(0.15)
            return {"status": "applied"}

        res_hb = asyncio.run(
            run_with_lease_heartbeat(
                uid=self.uid,
                queue_id=c_hb["queue_id"],
                worker_id="w_hb",
                coro=_long_ok(),
                lease_seconds=120,
                heartbeat_interval=0.05,
            )
        )
        self.assertEqual(res_hb["status"], "applied")
        complete_job_lease(self.uid, c_hb["queue_id"], "w_hb", "completed")

        # 2. Lost ownership triggers LeaseLostError
        jid_lost = "p22_hb_lost"
        c_lost = claim_specific_job(self.uid, jid_lost, worker_id="w_owner", lease_seconds=30, dry_run=False)
        self.assertIsNotNone(c_lost)

        async def _long_cancelled():
            await asyncio.sleep(5)
            return {"status": "applied"}

        with self.assertRaises(LeaseLostError):
            asyncio.run(
                run_with_lease_heartbeat(
                    uid=self.uid,
                    queue_id=c_lost["queue_id"],
                    worker_id="w_stale_wrong",
                    coro=_long_cancelled(),
                    lease_seconds=30,
                    heartbeat_interval=0.02,
                )
            )
        complete_job_lease(self.uid, c_lost["queue_id"], "w_owner", "failed")

        # 3. F2-03: prior dry_run=True applied does NOT hide subsequent dry_run=False failure
        jid_f203 = "p22_f203_1"
        upsert_application(self.uid, jid_f203, {"job_id": jid_f203, "status": "applied", "dry_run": True}, portal="naukri")
        self.assertTrue(
            upsert_application(
                self.uid,
                jid_f203,
                {"job_id": jid_f203, "status": "failed", "dry_run": False, "retry_count": 1, "error_message": "live err"},
                portal="naukri",
            )
        )
        rec_f203 = load_applications(self.uid)[jid_f203]
        self.assertEqual(rec_f203["status"], "failed")
        self.assertFalse(rec_f203["dry_run"])
        self.assertEqual(rec_f203["retry_count"], 1)

        # 4. Authenticated, user-isolated POST /api/jobs/reconcile
        from src.core.accounts import COOKIE, identify
        import uuid as _uuid

        unauth_client = TestClient(app)
        self.assertEqual(
            unauth_client.post("/api/jobs/reconcile", json={"job_id": "any", "resolution": "mark_applied"}).status_code,
            401,
        )

        client_a = TestClient(app)
        email_a = f"p22-a-{_uuid.uuid4().hex[:8]}@example.test"
        self.assertEqual(
            client_a.post("/api/auth/register", json={"name": "User A", "email": email_a, "password": "Password123!"}).status_code,
            200,
        )
        uid_a = identify(client_a.cookies.get(COOKIE))["id"]

        client_b = TestClient(app)
        email_b = f"p22-b-{_uuid.uuid4().hex[:8]}@example.test"
        self.assertEqual(
            client_b.post("/api/auth/register", json={"name": "User B", "email": email_b, "password": "Password123!"}).status_code,
            200,
        )

        jid_rec = "p22_rec_auth_1"
        upsert_application(
            uid_a,
            jid_rec,
            {"job_id": jid_rec, "status": "uncertain", "uncertain": True, "dry_run": False},
            portal="naukri",
        )
        resp_b = client_b.post("/api/jobs/reconcile", json={"job_id": jid_rec, "resolution": "mark_applied"})
        self.assertEqual(resp_b.status_code, 404)

        resp_a = client_a.post("/api/jobs/reconcile", json={"job_id": jid_rec, "resolution": "mark_applied"})
        self.assertEqual(resp_a.status_code, 200)
        self.assertEqual(load_applications(uid_a)[jid_rec]["status"], "applied")

    def test_12_phase2_2_canonical_identity_mirror_and_dashboard_classifier(self):
        from src.automation.pending_questions_manager import PendingQuestionsManager
        from src.core.db.store import resolve_canonical_job_id
        from src.core.job_identity import canonicalize_job_id
        from src.core.json_store import read_json

        # Canonical URL normalization + legacy alias reconciliation
        u_clean = "https://www.naukri.com/job-listings-genai-lead-150926505579"
        u_tracked = "https://www.naukri.com/job-listings-genai-lead-150926505579/?utm_source=email&ref=abc"
        self.assertEqual(canonicalize_job_id(u_clean, "naukri"), "150926505579")
        self.assertEqual(canonicalize_job_id(u_tracked, "naukri"), "150926505579")
        self.assertEqual(
            canonicalize_job_id("https://in.indeed.com/viewjob?jk=abc123xyz&utm_source=x", "indeed"),
            "ind_abc123xyz",
        )

        upsert_application(
            self.uid,
            "direct_oldalias01",
            {"job_id": "direct_oldalias01", "url": u_tracked, "status": "applied", "dry_run": False},
            portal="naukri",
        )
        resolved = resolve_canonical_job_id(self.uid, url=u_clean, portal="naukri")
        self.assertEqual(resolved, "150926505579")
        self.assertIn("150926505579", load_applications(self.uid))

        # pending_questions.json mirror stays consistent with SQLite
        def _check_mirror():
            mgr = PendingQuestionsManager()
            res = mgr.add_pending_question(
                job_id="150926505579",
                title="GenAI Lead",
                company="Acme",
                url=u_clean,
                location="Pune",
                question="Notice Period",
            )
            mirror = read_json(mgr.FILE_PATH, default={})
            return res, mirror

        res, mirror = self._run_in_user_scope(self.uid, _check_mirror)
        self.assertEqual(res["status"], "ignored_already_applied")
        self.assertNotIn("150926505579", mirror)

        # Dashboard classifyLedgerJob excludes uncertain/processing and exposes Uncertain filter
        html_text = (Path(__file__).resolve().parents[1] / "src" / "api" / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn("const isUncertain = (rawStatus === 'uncertain' || Boolean(j.uncertain));", html_text)
        self.assertIn("chip-count-uncertain", html_text)
        self.assertIn("reconcileUncertainJob", html_text)

    def test_13_phase2_3_retry_heartbeat_reconcile_guard_and_secondary_hold(self):
        from fastapi.testclient import TestClient
        from src.api.main import _execute_retry_failed_jobs, app
        from src.automation.apply_cycle_helper import LeaseLostError, execute_leased_apply_cycle
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.core.accounts import COOKIE, identify
        import uuid as _uuid

        # 1. REL-03: reconcile_uncertain_job rejects non-uncertain records without modifying them
        for st in ("applied", "failed", "needs_user_answer"):
            jid_non_unc = f"p23_non_unc_{st}"
            upsert_application(
                self.uid,
                jid_non_unc,
                {"job_id": jid_non_unc, "status": st, "uncertain": False, "dry_run": False},
                portal="naukri",
            )
            self.assertFalse(reconcile_uncertain_job(self.uid, jid_non_unc, resolution="mark_applied"))
            self.assertEqual(load_applications(self.uid)[jid_non_unc]["status"], st)

        # 2. REL-01: _execute_retry_failed_jobs uses run_with_lease_heartbeat and handles LeaseLostError & CancelledError
        uid_r = f"p23_retry_{_uuid.uuid4().hex[:8]}"
        (self._tmp_dir / "users" / uid_r / "data").mkdir(parents=True, exist_ok=True)
        jid_r1 = "150926509999"
        upsert_application(
            uid_r,
            jid_r1,
            {"job_id": jid_r1, "title": "AI", "company": "Co", "url": f"https://www.naukri.com/job-listings-ai-{jid_r1}", "status": "failed", "retry_count": 0, "dry_run": False},
            portal="naukri",
        )
        with patch("src.automation.apply_cycle_helper.run_with_lease_heartbeat", new=AsyncMock(side_effect=LeaseLostError("lost lease"))):
            res_lost = self._run_in_user_scope(uid_r, lambda: asyncio.run(_execute_retry_failed_jobs(dry_run=False)))
        self.assertEqual(res_lost["jobs_retried"][0]["status"], "uncertain")
        self.assertTrue(load_applications(uid_r)[jid_r1]["uncertain"])

        jid_r2 = "150926508888"
        upsert_application(
            uid_r,
            jid_r2,
            {"job_id": jid_r2, "title": "AI2", "company": "Co2", "url": f"https://www.naukri.com/job-listings-ai2-{jid_r2}", "status": "failed", "retry_count": 0, "dry_run": False},
            portal="naukri",
        )
        with patch.object(NaukriAutoApplyEngine, "apply_to_job", new=AsyncMock(side_effect=asyncio.CancelledError())):
            with self.assertRaises(asyncio.CancelledError):
                self._run_in_user_scope(uid_r, lambda: asyncio.run(_execute_retry_failed_jobs(dry_run=False)))
        self.assertTrue(load_applications(uid_r)[jid_r2]["uncertain"])

        # 3. REL-02: Secondary live automation is disabled across entry points
        client = TestClient(app)
        email = f"p23-{_uuid.uuid4().hex[:8]}@example.test"
        self.assertEqual(
            client.post("/api/auth/register", json={"name": "P23 User", "email": email, "password": "Password123!"}).status_code,
            200,
        )
        resp_hold = client.post(
            "/api/auto-apply/run",
            json={"url": "https://in.indeed.com/viewjob?jk=abc123", "location": "Pune", "dry_run": False},
        )
        self.assertEqual(resp_hold.status_code, 403)
        self.assertEqual(resp_hold.json()["status"], "disabled_on_hold")

        # MultiPortalApplyEngine blocks secondary live automation (ON HOLD)
        from src.automation.portal_apply_engine import MultiPortalApplyEngine

        mpe_res = self._run_in_user_scope(
            self.uid,
            lambda: asyncio.run(
                MultiPortalApplyEngine(platform="indeed", headless=True, dry_run=False).apply_to_job(
                    job_url="https://in.indeed.com/viewjob?jk=abc123",
                    dry_run=False,
                )
            ),
        )
        self.assertEqual(mpe_res["status"], "failed")
        self.assertIn("ON HOLD", mpe_res["message"])

        # 4. Naukri duplicate prevention across direct apply (tracked URL) and canonical job_id
        uid_c = identify(client.cookies.get(COOKIE))["id"]
        naukri_id = "150926507777"
        upsert_application(
            uid_c,
            naukri_id,
            {"job_id": naukri_id, "url": f"https://www.naukri.com/job-listings-role-{naukri_id}", "status": "applied", "dry_run": False},
            portal="naukri",
        )
        resp_dup = client.post(
            "/api/naukri/auto-apply",
            json={"job_url": f"https://www.naukri.com/job-listings-role-{naukri_id}/?utm_source=digest", "location": "Pune", "dry_run": False},
        )
        self.assertEqual(resp_dup.status_code, 409)
        self.assertEqual(resp_dup.json()["status"], "already_applied")


if __name__ == "__main__":
    unittest.main()
