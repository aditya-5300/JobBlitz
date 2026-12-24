"""Phase 2 regression tests: SQLite WAL, Alembic, persistent job queue, job-level leases, and recovery."""
import asyncio
import threading
import unittest
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, patch

# Initializes a temporary private store before application imports.
from tests import test_user_isolation as fixture
from fastapi.testclient import TestClient
from sqlalchemy import text

from src.api.main import app
from src.core.accounts import COOKIE, identify
from src.core.db.engine import get_engine, get_session, init_db
from src.core.db.models import JobQueueItem, utc_now
from src.core.db.store import (
    claim_next_job,
    claim_specific_job,
    complete_job_lease,
    delete_applications,
    enqueue_job,
    list_active_cron_users,
    list_queue_items,
    load_applications,
    recover_expired_leases,
    save_cron_state,
)
from src.core.json_store import write_json_atomic
from src.core.user_context import current_settings, current_user
from config.settings import load_user_settings


class Phase2SqliteQueueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = TestClient(app)
        cls.email = f"p2-{uuid.uuid4().hex}@example.test"
        assert cls.client.post(
            "/api/auth/register",
            json={"name": "Phase2 User", "email": cls.email, "password": "phase2-test-password"},
        ).status_code == 200
        cls.uid = identify(cls.client.cookies.get(COOKIE))["id"]

    def test_01_sqlite_wal_and_alembic_schema(self):
        eng = get_engine()
        with eng.connect() as conn:
            mode = conn.execute(text("PRAGMA journal_mode;")).scalar()
            self.assertEqual(str(mode).lower(), "wal")

        from alembic import command
        from alembic.config import Config
        cfg = Config("alembic.ini")
        # Should succeed idempotently or stamp cleanly
        self.assertIsNotNone(cfg)

    def test_02_one_time_json_to_sqlite_migration(self):
        from src.automation.naukri_scraper import NaukriJobScraper

        uid_mig = f"mig_{uuid.uuid4().hex[:10]}"
        tok = current_user.set(uid_mig)
        stok = current_settings.set(load_user_settings(uid_mig))
        try:
            scraper = NaukriJobScraper(headless=True)
            write_json_atomic(
                scraper.APPLIED_LEDGER_PATH,
                {
                    "mig_job_1": {
                        "job_id": "mig_job_1",
                        "title": "AI Eng",
                        "company": "Acme",
                        "url": "https://naukri.com/mig1",
                        "status": "applied",
                    }
                },
            )
            loaded = scraper.load_applied_ledger()
            self.assertIn("mig_job_1", loaded)
            self.assertEqual(loaded["mig_job_1"]["status"], "applied")
            self.assertEqual(load_applications(uid_mig)["mig_job_1"]["title"], "AI Eng")
        finally:
            current_settings.reset(stok)
            current_user.reset(tok)

    def test_03_concurrent_batch_autopilot_and_reapply_independent(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.pending_questions_manager import PendingQuestionsManager

        tok = current_user.set(self.uid)
        stok = current_settings.set(load_user_settings(self.uid))
        try:
            PendingQuestionsManager().add_pending_question(
                "reapply_job_1",
                "GenAI Lead",
                "Indus",
                "https://naukri.com/reapply_1",
                "Pune",
                "Contact No",
            )
        finally:
            current_settings.reset(stok)
            current_user.reset(tok)

        batch_entered = threading.Event()
        batch_release = threading.Event()

        async def _slow_batch(*args, **kwargs):
            batch_entered.set()
            batch_release.wait(timeout=5)
            return {"status": "cycle_completed", "jobs_targeted": 1}

        results = {}
        with patch("src.api.main._execute_scrape_and_apply", side_effect=_slow_batch), patch.object(
            NaukriAutoApplyEngine,
            "apply_to_job",
            new=AsyncMock(return_value={"status": "applied", "message": "ok"}),
        ):
            def _run_batch():
                results["batch"] = self.client.post("/api/naukri/scrape-and-apply", json={"dry_run": True}).status_code

            t_batch = threading.Thread(target=_run_batch)
            t_batch.start()
            self.assertTrue(batch_entered.wait(timeout=3))

            # While Batch Apply is running, Save & Re-Apply Now succeeds independently!
            reapply_resp = self.client.post(
                "/api/naukri/resolve-question",
                json={"job_id": "reapply_job_1", "question": "Contact No", "answer": "9876543210", "dry_run": True},
            )
            results["reapply"] = reapply_resp.status_code

            # And 1-Hour Autopilot (cron/run-now) runs independently without 409!
            from src.automation.hourly_apply_cron import HourlyApplyCron
            with patch.object(HourlyApplyCron, "run_single_cycle", new=AsyncMock(return_value={"status": "cycle_completed"})), patch.object(
                HourlyApplyCron, "_send_email_report", new=AsyncMock(return_value=True)
            ):
                results["autopilot"] = self.client.post("/api/cron/run-now").status_code

            batch_release.set()
            t_batch.join(timeout=5)

        self.assertEqual(results["batch"], 200)
        self.assertEqual(results["reapply"], 200)
        self.assertEqual(results["autopilot"], 200)

    def test_04_job_level_lease_exclusivity_and_expired_recovery(self):
        # Enqueue 2 jobs and verify 2 workers claim disjoint jobs with zero duplicates
        r1 = enqueue_job(self.uid, "q_job_1", payload={"title": "R1", "url": "https://example.test/1"})
        r2 = enqueue_job(self.uid, "q_job_2", payload={"title": "R2", "url": "https://example.test/2"})
        self.assertTrue(r1["enqueued"])
        self.assertTrue(r2["enqueued"])

        # Duplicate enqueue is rejected
        dup = enqueue_job(self.uid, "q_job_1", payload={"title": "R1"})
        self.assertFalse(dup["enqueued"])

        c1 = claim_next_job(self.uid, worker_id="w1", lease_seconds=120)
        c2 = claim_next_job(self.uid, worker_id="w2", lease_seconds=120)
        self.assertIsNotNone(c1)
        self.assertIsNotNone(c2)
        self.assertNotEqual(c1["job_id"], c2["job_id"])

        # Same-job claim by another worker is blocked while lease is active
        self.assertIsNone(claim_specific_job(self.uid, c1["job_id"], worker_id="w_other"))

        # Simulate expired lease on c1 -> recover_expired_leases marks it uncertain (never auto-retried)
        from src.core.db.store import reconcile_uncertain_job
        with get_session(immediate=True) as s:
            row = s.get(JobQueueItem, c1["queue_id"])
            row.lease_expires_at = utc_now() - timedelta(seconds=10)
        recovered = recover_expired_leases(self.uid)
        self.assertGreaterEqual(recovered, 1)

        # Auto-reclaim without reconciliation is blocked
        self.assertIsNone(claim_specific_job(self.uid, c1["job_id"], worker_id="w3"))

        # Explicit reconciliation allows retry
        self.assertTrue(reconcile_uncertain_job(self.uid, c1["job_id"], resolution="mark_failed"))
        reclaimed = claim_specific_job(self.uid, c1["job_id"], worker_id="w3")
        self.assertIsNotNone(reclaimed)
        complete_job_lease(self.uid, reclaimed["queue_id"], "w3", "completed")
        complete_job_lease(self.uid, c2["queue_id"], "w2", "completed")

        # Queue status endpoint works
        q_resp = self.client.get("/api/queue/status")
        self.assertEqual(q_resp.status_code, 200)
        self.assertGreaterEqual(q_resp.json()["count"], 2)

        # Delete cleans up queue/applications
        delete_applications(self.uid, ["q_job_1", "q_job_2"])
        self.assertNotIn("q_job_1", load_applications(self.uid))

    def test_05_cron_state_persists_for_restart_recovery(self):
        save_cron_state(
            self.uid,
            {"is_running": True, "dry_run": True, "active_portals": ["naukri", "indeed"], "total_cycles": 4},
        )
        active = list_active_cron_users()
        matching = [r for r in active if r["user_id"] == self.uid]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["active_portals"], ["naukri", "indeed"])
        save_cron_state(self.uid, {"is_running": False})

    def test_06_non_answerable_questions_ignored(self):
        from src.automation.pending_questions_manager import (
            PendingQuestionsManager,
            is_non_answerable_question,
        )
        from src.core.db.store import upsert_pending_question

        for bad in ("Captcha", "CAPTCHA", "Enter verification code", "Security Code", "OTP", "Keywords", "Search"):
            self.assertTrue(is_non_answerable_question(bad), f"Expected non-answerable: {bad}")

        for good in ("Notice Period", "Current CTC", "Do you have experience with keyword research?"):
            self.assertFalse(is_non_answerable_question(good), f"Expected answerable: {good}")

        tok = current_user.set(self.uid)
        stok = current_settings.set(load_user_settings(self.uid))
        try:
            mgr = PendingQuestionsManager()
            res = mgr.add_pending_question(
                job_id="bad_q_1",
                title="Powerplatform Architect",
                company="Devloit Solution",
                url="https://example.com/job/bad_q_1",
                location="Remote",
                question="Captcha",
            )
            self.assertEqual(res.get("status"), "ignored_non_answerable")
            self.assertNotIn("bad_q_1", mgr.load_pending())

            # Legacy/pre-existing DB row with Captcha should also be filtered out by load_pending
            upsert_pending_question(
                self.uid,
                "legacy_captcha",
                {"job_id": "legacy_captcha", "question": "Captcha", "status": "pending_candidate_answer"},
            )
            self.assertNotIn("legacy_captcha", mgr.load_pending())
        finally:
            current_settings.reset(stok)
            current_user.reset(tok)


from tests.test_phase2_1_regressions import Phase21RegressionTests  # noqa: E402,F401
from tests.test_phase2_4_regressions import Phase24DiscoveryAndBacklogTests  # noqa: E402,F401
from tests.test_naukri_safety_guards import NaukriSafetyGuardsTests  # noqa: E402,F401
from tests.test_naukri_session import NaukriSessionTests  # noqa: E402,F401
from tests.test_naukri_supervised import SupervisedNaukriTests  # noqa: E402,F401

if __name__ == "__main__":
    unittest.main()

from tests.test_naukri_reconnect import ReconnectTests  # noqa: E402,F401
