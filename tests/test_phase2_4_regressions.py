import asyncio
import json
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import test_user_isolation as fixture
from config.settings import Settings, load_user_settings
from src.automation.hourly_apply_cron import HourlyApplyCron
from src.automation.naukri_scraper import NaukriJobScraper
from src.core.db import engine as db_engine
from src.core.db.models import JobQueueItem
from src.core.db.store import (
    claim_next_job,
    claim_specific_job,
    compute_discovery_priority,
    enqueue_job,
    enqueue_jobs_bulk,
    expire_stale_queued_jobs,
    get_queue_summary,
    load_cron_state,
    load_discovery_state,
    requeue_deferred_jobs,
    save_cron_state,
    save_discovery_state,
    upsert_application,
)
from src.core.search_preferences import apply_naukri_search_filters
from src.core.user_context import current_settings, current_user


class _FakeEl:
    def __init__(self, text="", href=None):
        self._text = text
        self._href = href

    async def inner_text(self):
        return self._text

    async def get_attribute(self, name):
        if name == "href":
            return self._href
        return None


class _FakeCard:
    def __init__(self, title, company, url, date_str, location="Pune", exp="4-7 Yrs"):
        self.els = {
            "a.title, .title": _FakeEl(title, href=url),
            "a.comp-name, .comp-name, .companyInfo a": _FakeEl(company),
            ".job-post-day, .date, [class*='date']": _FakeEl(date_str) if date_str is not None else None,
            ".loc-wrap span, .location, .locWdth": _FakeEl(location),
            ".exp-wrap span, .experience": _FakeEl(exp),
        }

    async def query_selector(self, selector):
        return self.els.get(selector)


class _FakePage:
    def __init__(self, url_to_cards, blocked_urls=None):
        self.url_to_cards = url_to_cards
        self.blocked_urls = set(blocked_urls or ())
        self.url = ""
        self.visited = []

    async def goto(self, url, wait_until="domcontentloaded", timeout=25000):
        self.url = url
        self.visited.append(url)

    async def inner_text(self, selector):
        if self.url in self.blocked_urls:
            return "Verify you are human - CAPTCHA challenge"
        return "Software Jobs on Naukri"

    async def query_selector_all(self, selector):
        return self.url_to_cards.get(self.url, [])


class _FakeFactory:
    def __init__(self, page):
        self.page = page

    async def init_session(self):
        return object(), self.page

    async def close(self):
        return None


class Phase24DiscoveryAndBacklogTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.temp_user_root = Path(self._tmp.name)
        self.uid = f"p24_{uuid.uuid4().hex[:8]}"
        (self.temp_user_root / "users" / self.uid / "data").mkdir(parents=True, exist_ok=True)
        self._tok = current_user.set(self.uid)
        with patch("src.core.user_context.STORAGE_ROOT", self.temp_user_root):
            self._cfg_tok = current_settings.set(load_user_settings(self.uid))

    def tearDown(self):
        current_settings.reset(self._cfg_tok)
        current_user.reset(self._tok)
        self._tmp.cleanup()

    def test_01_configurable_limits_and_saved_live_user_safety(self):
        self.assertEqual(Settings.model_fields["MAX_JOB_AGE_DAYS"].default, 30)
        self.assertEqual(Settings.model_fields["APPLY_LIMIT"].default, 100)
        self.assertEqual(Settings.model_fields["CRON_INTERVAL_SECONDS"].default, 3600)
        self.assertEqual(Settings.model_fields["MAX_PAGES_PER_FEED"].default, 50)
        self.assertEqual(Settings.model_fields["MAX_DISCOVERED_JOBS"].default, 1000)
        self.assertEqual(Settings.model_fields["MAX_QUEUE_BACKLOG"].default, 1000)
        self.assertTrue(Settings.model_fields["CRON_DRY_RUN"].default)

        # Saved live user without explicit APPLY_LIMIT must not be silently bumped to 100
        user_dir = self.temp_user_root / "users" / self.uid
        (user_dir / "settings.json").write_text(json.dumps({"CRON_DRY_RUN": False}), encoding="utf-8")
        with patch("src.core.user_context.STORAGE_ROOT", self.temp_user_root):
            cfg = load_user_settings(self.uid)
        self.assertFalse(cfg.CRON_DRY_RUN)
        self.assertEqual(cfg.APPLY_LIMIT, 5)

        # Explicit user preference is preserved
        (user_dir / "settings.json").write_text(
            json.dumps({"CRON_DRY_RUN": False, "APPLY_LIMIT": 42, "MAX_JOB_AGE_DAYS": 14}),
            encoding="utf-8",
        )
        with patch("src.core.user_context.STORAGE_ROOT", self.temp_user_root):
            cfg2 = load_user_settings(self.uid)
        self.assertEqual(cfg2.APPLY_LIMIT, 42)
        self.assertEqual(cfg2.MAX_JOB_AGE_DAYS, 14)

    def test_02_url_filters_and_date_unknown_priority_buckets(self):
        filtered = apply_naukri_search_filters("https://www.naukri.com/ai-engineer-jobs-in-pune", sort_by_date=True, job_age_days=30)
        paged = NaukriJobScraper._build_paginated_url(filtered, 3)
        self.assertIn("ai-engineer-jobs-in-pune-3?", paged)
        self.assertIn("sort=date", paged)
        self.assertIn("jobAge=30", paged)

        self.assertEqual(NaukriJobScraper.parse_job_age_days_with_meta("Just now"), (0, False))
        self.assertEqual(NaukriJobScraper.parse_job_age_days_with_meta("Yesterday"), (1, False))
        self.assertEqual(NaukriJobScraper.parse_job_age_days_with_meta("30+ Days Ago"), (30, False))
        self.assertEqual(NaukriJobScraper.parse_job_age_days_with_meta("1 month ago"), (30, False))
        self.assertEqual(NaukriJobScraper.parse_job_age_days_with_meta(""), (0, True))
        self.assertEqual(NaukriJobScraper.parse_job_age_days_with_meta("Featured"), (0, True))

        self.assertEqual(compute_discovery_priority(0, False), 100)
        self.assertEqual(compute_discovery_priority(2, False), 80)
        self.assertEqual(compute_discovery_priority(6, False), 60)
        self.assertEqual(compute_discovery_priority(12, False), 40)
        self.assertEqual(compute_discovery_priority(25, False), 20)
        self.assertEqual(compute_discovery_priority(0, True), 10)

    def test_03_round_robin_adaptive_pagination_and_deferred_cursor(self):
        f1 = "https://www.naukri.com/genai-jobs-in-pune"
        f2 = "https://www.naukri.com/llm-jobs-in-pune"
        f1_q = apply_naukri_search_filters(f1, sort_by_date=True, job_age_days=30)
        f2_q = apply_naukri_search_filters(f2, sort_by_date=True, job_age_days=30)

        # Feed 1 has 2 pages (non-chronological old card on p1 shouldn't prematurely stop p2), Feed 2 has 1 page
        url_cards = {
            NaukriJobScraper._build_paginated_url(f1_q, 1): [
                _FakeCard("Old Promoted", "A", "https://www.naukri.com/job-listings-100000000001", "45 Days Ago"),
                _FakeCard("Fresh P1", "B", "https://www.naukri.com/job-listings-100000000002", "Today"),
            ],
            NaukriJobScraper._build_paginated_url(f2_q, 1): [
                _FakeCard("Feed2 P1", "C", "https://www.naukri.com/job-listings-100000000003", "2 Days Ago"),
            ],
            NaukriJobScraper._build_paginated_url(f1_q, 2): [
                _FakeCard("Feed1 P2", "D", "https://www.naukri.com/job-listings-100000000004", "5 Days Ago"),
            ],
        }
        page = _FakePage(url_cards)
        scraper = NaukriJobScraper(headless=True)
        with (
            patch.object(scraper, "check_session_health", return_value={"healthy": True, "reason": "ok"}),
            patch("src.automation.naukri_scraper.BrowserFactory", return_value=_FakeFactory(page)),
            patch("src.automation.naukri_scraper.ProfileRepository.load", return_value={"experience": {"total_years": 5}, "preferences": {"target_locations": ["Pune"]}}),
            patch("src.automation.naukri_scraper.asyncio.sleep", return_value=None),
        ):
            # Shared cap = 2 forces round-robin fairness (1 from f1, 1 from f2) and defers next cursor
            jobs = asyncio.run(
                scraper.scrape_recent_jobs(
                    search_urls=[f1, f2],
                    max_age_days=30,
                    max_results=2,
                    max_pages=50,
                )
            )
            self.assertEqual(len(jobs), 2)
            self.assertEqual({j["feed_index"] for j in jobs}, {0, 1})
            self.assertTrue(scraper.last_discovery_stats["deferred_discovery"])

            # Full scan reaches page 2 of feed 1 despite old promoted card on page 1
            page2 = _FakePage(url_cards)
            with patch("src.automation.naukri_scraper.BrowserFactory", return_value=_FakeFactory(page2)):
                all_jobs = asyncio.run(
                    scraper.scrape_recent_jobs(
                        search_urls=[f1, f2],
                        max_age_days=30,
                        max_results=1000,
                        max_pages=50,
                    )
                )
            self.assertEqual({j["job_id"] for j in all_jobs}, {"100000000002", "100000000003", "100000000004"})

    def test_04_backlog_saturation_anti_starvation_and_expiry(self):
        # Saturation: cap=2, enqueue two 20-prio jobs then a 100-prio job (displaces), then a 10-prio job (rejected with reason)
        r1 = enqueue_job(self.uid, "j1", priority=20, max_queue_backlog=2)
        r2 = enqueue_job(self.uid, "j2", priority=20, max_queue_backlog=2)
        self.assertTrue(r1["enqueued"] and r2["enqueued"])
        r3 = enqueue_job(self.uid, "j3", priority=100, max_queue_backlog=2)
        self.assertTrue(r3["enqueued"])
        self.assertEqual(r3["displaced_job_id"], "j1")
        r4 = enqueue_job(self.uid, "j4", priority=10, max_queue_backlog=2)
        self.assertFalse(r4["enqueued"])
        self.assertEqual(r4["reason"], "queue_backlog_saturated")

        # Anti-starvation: age j2 by 72h -> +60 bonus => effective 80 beats freshly added 40-prio job
        with db_engine.get_session(immediate=True) as s:
            row = s.query(JobQueueItem).filter_by(user_id=self.uid, job_id="j2").first()
            row.created_at = datetime.now(timezone.utc) - timedelta(hours=72)
        enqueue_job(self.uid, "j5", priority=40, max_queue_backlog=5)
        claimed = claim_next_job(self.uid, worker_id="w1")
        self.assertEqual(claimed["job_id"], "j3")  # prio 100 still first
        claimed2 = claim_next_job(self.uid, worker_id="w1")
        self.assertEqual(claimed2["job_id"], "j2")  # aged 20+60=80 beats fresh 40!

        # Expiry: job queued 5 days ago with initial age_days=28 => 33 > 30 => expired
        enqueue_job(self.uid, "j_old", priority=20, payload={"age_days": 28, "date_unknown": False}, max_queue_backlog=10)
        with db_engine.get_session(immediate=True) as s:
            old_row = s.query(JobQueueItem).filter_by(user_id=self.uid, job_id="j_old").first()
            old_row.created_at = datetime.now(timezone.utc) - timedelta(days=5)
        expired_cnt = expire_stale_queued_jobs(self.uid, max_age_days=30)
        self.assertEqual(expired_cnt, 1)

        save_discovery_state(self.uid, {"discovered": 150, "eligible": 120})
        summary = get_queue_summary(self.uid)
        self.assertEqual(summary["discovered"], 150)
        self.assertEqual(summary["eligible"], 120)
        # Displaced (j1) and saturated (j4) are deferred, NOT falsely marked expired!
        self.assertEqual(summary["expired"], 1)
        self.assertEqual(summary["deferred"], 2)

        # When queue slots open, deferred jobs re-enter queued cleanly
        promoted = requeue_deferred_jobs(self.uid, max_queue_backlog=10)
        self.assertEqual(promoted, 2)
        summary2 = get_queue_summary(self.uid)
        self.assertEqual(summary2["deferred"], 0)

    def test_05_scheduler_overlap_guard_and_captcha_safe_stop(self):
        cron = HourlyApplyCron()
        cron._cycle_in_progress = True
        res = asyncio.run(cron.run_single_cycle(dry_run=True, portals=["naukri"]))
        self.assertEqual(res["status"], "skipped_overlap")
        cron._cycle_in_progress = False

        # Safe stop on CAPTCHA block
        f1 = "https://www.naukri.com/genai-jobs-in-pune"
        f1_q = apply_naukri_search_filters(f1, sort_by_date=True, job_age_days=30)
        p1 = NaukriJobScraper._build_paginated_url(f1_q, 1)
        page = _FakePage({}, blocked_urls={p1})
        scraper = NaukriJobScraper(headless=True)
        with (
            patch.object(scraper, "check_session_health", return_value={"healthy": True, "reason": "ok"}),
            patch("src.automation.naukri_scraper.BrowserFactory", return_value=_FakeFactory(page)),
            patch("src.automation.naukri_scraper.ProfileRepository.load", return_value={}),
            patch("src.automation.naukri_scraper.asyncio.sleep", return_value=None),
        ):
            jobs = asyncio.run(scraper.scrape_recent_jobs(search_urls=[f1], max_age_days=30))
        self.assertEqual(jobs, [])
        self.assertEqual(scraper.last_discovery_stats["blocked_reason"], "captcha_or_access_block")

    def test_06_high01_dry_run_live_mode_separation_and_explicit_promotion(self):
        # Dry-run enqueue cannot overwrite or consume a live queued job
        r_live = enqueue_job(self.uid, "live_1", priority=80, dry_run=False)
        self.assertTrue(r_live["enqueued"])
        r_dry_attempt = enqueue_job(self.uid, "live_1", priority=100, dry_run=True)
        self.assertEqual(r_dry_attempt["reason"], "live_queued_preserved")
        self.assertIsNone(claim_specific_job(self.uid, "live_1", "w_dry", dry_run=True))

        # Live enqueue without explicit allow_live_promotion=True does not silently promote dry-run queued work
        r_dry = enqueue_job(self.uid, "dry_1", priority=60, dry_run=True)
        self.assertTrue(r_dry["enqueued"])
        r_silent = enqueue_job(self.uid, "dry_1", priority=80, dry_run=False, allow_live_promotion=False)
        self.assertEqual(r_silent["reason"], "dry_run_queued_not_promoted")

        # Explicit authorized promotion works cleanly
        r_promo = enqueue_job(self.uid, "dry_1", priority=80, dry_run=False, allow_live_promotion=True)
        self.assertEqual(r_promo["reason"], "already_queued_or_leased")
        summary = get_queue_summary(self.uid)
        self.assertEqual(summary["queued_live"], 2)
        self.assertEqual(summary["queued_dry_run"], 0)

    def test_07_high02_full_preapply_revalidation_and_expired_listing(self):
        # Queue 3 jobs: 1 matching current prefs, 1 mismatched keyword/location, 1 already applied in ledger
        enqueue_job(
            self.uid,
            "ok_job",
            priority=80,
            dry_run=True,
            payload={
                "job_id": "ok_job",
                "title": "GenAI Engineer",
                "company": "Acme",
                "url": "https://www.naukri.com/job-listings-genai-ok_job",
                "location": "Pune",
                "experience": "3-6 Yrs",
                "age_days": 1,
                "date_unknown": False,
                "dry_run": True,
            },
        )
        enqueue_job(
            self.uid,
            "mismatch_job",
            priority=100,
            dry_run=True,
            payload={
                "job_id": "mismatch_job",
                "title": "PHP Developer",
                "company": "Beta",
                "url": "https://www.naukri.com/job-listings-php-mismatch_job",
                "location": "Chennai",
                "experience": "1-2 Yrs",
                "age_days": 0,
                "date_unknown": False,
                "dry_run": True,
            },
        )
        enqueue_job(
            self.uid,
            "live_only_job",
            priority=100,
            dry_run=False,
            payload={
                "job_id": "live_only_job",
                "title": "GenAI Architect",
                "company": "Gamma",
                "url": "https://www.naukri.com/job-listings-genai-live_only_job",
                "location": "Pune",
                "experience": "4-8 Yrs",
                "age_days": 0,
                "date_unknown": False,
                "dry_run": False,
            },
        )

        scraper = NaukriJobScraper(headless=True)
        targeted_ids = []

        async def _fake_exec(**kwargs):
            targeted_ids.extend([j["job_id"] for j in kwargs["apply_queue"]])
            return [], kwargs["ledger"]

        with (
            patch.object(scraper, "scrape_recent_jobs", return_value=[]),
            patch("src.automation.naukri_scraper.ProfileRepository.load", return_value={"experience": {"total_years": 5}, "preferences": {"target_locations": ["Pune"], "keywords": ["GenAI"]}}),
            patch("src.automation.naukri_scraper.ProfileRepository.get_excluded_companies", return_value=[]),
            patch("src.automation.naukri_scraper.user_keywords", return_value=["GenAI"]),
            patch("src.automation.apply_cycle_helper.execute_leased_apply_cycle", side_effect=_fake_exec),
        ):
            res = asyncio.run(scraper.run_autonomous_apply_cycle(max_jobs_to_apply=100, max_age_days=30, dry_run=True))

        # Only ok_job is targeted in dry_run=True; mismatch_job was skipped and live_only_job was preserved!
        self.assertEqual(targeted_ids, ["ok_job"])
        self.assertEqual(res["jobs_targeted"], 1)
        summary = get_queue_summary(self.uid)
        self.assertEqual(summary["queued_live"], 1)

    def test_08_medium01_discovery_state_preserved_across_cron_history(self):
        save_discovery_state(
            self.uid,
            {"discovered": 250, "eligible": 180, "feed_cursor": 2, "feed_pages": {"0": 4, "1": 3, "2": 2}},
        )
        # Simulating HourlyApplyCron._save_history() overwriting latest_summary
        save_cron_state(self.uid, {"is_running": True, "total_cycles": 3, "latest_summary": {"status": "ok", "jobs_targeted": 10}})
        disc = load_discovery_state(self.uid)
        self.assertEqual(disc["feed_cursor"], 2)
        self.assertEqual(disc["feed_pages"], {"0": 4, "1": 3, "2": 2})
        self.assertEqual(disc["discovered"], 250)
        cron_state = load_cron_state(self.uid)
        self.assertEqual(cron_state["latest_summary"]["jobs_targeted"], 10)

    def test_09_scheduler_overrun_and_bulk_enqueue(self):
        # Cycle takes 75 minutes on a 60-minute interval -> next run skips missed tick (120m from start)
        start = datetime(2026, 12, 7, 19, 0, 0)
        end = datetime(2026, 12, 7, 20, 15, 0)
        nxt = HourlyApplyCron._compute_next_run_after_cycle(start, end, 3600)
        self.assertEqual(nxt, datetime(2026, 12, 7, 21, 0, 0))

        # Bulk enqueue 120 jobs in one transaction
        jobs = [
            {"job_id": f"bulk_{i}", "title": "GenAI", "company": "Co", "url": f"https://www.naukri.com/{i}", "age_days": i % 15}
            for i in range(120)
        ]
        bulk = enqueue_jobs_bulk(self.uid, jobs, dry_run=True, max_queue_backlog=100)
        summary = get_queue_summary(self.uid)
        self.assertEqual(summary["queued"], 100)
        self.assertEqual(bulk["enqueued"], 100 + bulk["displaced"])
        self.assertTrue(bulk["backlog_saturated"])
        self.assertEqual(summary["deferred"], 20)

    def test_10_phase242_telemetry_counter_alignment_and_protection(self):
        # 1. Real confirmed live submission
        upsert_application(self.uid, "live_sub", {"job_id": "live_sub", "status": "applied", "dry_run": False, "path": "path_1_easy_apply"}, portal="naukri")
        # 2. Preexisting already_applied record (must NOT inflate confirmed_live, but MUST still block duplicate apply)
        upsert_application(self.uid, "pre_app", {"job_id": "pre_app", "status": "applied", "dry_run": False, "path": "already_applied"}, portal="naukri")
        # 3. Dry-run verified + dry-run failed
        upsert_application(self.uid, "dry_ok", {"job_id": "dry_ok", "status": "applied", "dry_run": True, "path": "path_1_easy_apply"}, portal="naukri")
        upsert_application(self.uid, "dry_fail", {"job_id": "dry_fail", "status": "failed", "dry_run": True, "path": "path_1_easy_apply"}, portal="naukri")
        # 4. Both uncertain forms (status='uncertain' AND status='failed' with uncertain=True)
        upsert_application(self.uid, "unc_1", {"job_id": "unc_1", "status": "uncertain", "uncertain": True, "dry_run": True}, portal="naukri")
        upsert_application(self.uid, "unc_2", {"job_id": "unc_2", "status": "failed", "uncertain": True, "dry_run": False}, portal="naukri")

        s = get_queue_summary(self.uid)
        self.assertEqual(s["confirmed_live"], 1)
        self.assertEqual(s["already_applied"], 1)
        self.assertEqual(s["dry_run_verified"], 1)
        self.assertEqual(s["dry_run"], 3)  # dry_ok + dry_fail + unc_1
        self.assertEqual(s["uncertain"], 2)
        self.assertEqual(s["failed"], 1)  # dry_fail only (unc_2 is counted in uncertain)

        # Deduplication protection for already_applied remains strictly enforced
        blocked = enqueue_job(self.uid, "pre_app", dry_run=False)
        self.assertFalse(blocked["enqueued"])
        self.assertEqual(blocked["reason"], "already_applied_or_uncertain")

    def test_11_phase242_ui_labels_action_center_and_discovery_cap(self):
        html = (ROOT / "src" / "api" / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn("syncScrapeTimeframeLabels", html)
        self.assertIn('value="30d"', html)
        self.assertIn("hero-stat-pending-sub", html)
        self.assertIn("Dry-Run Verified", html)
        self.assertIn("body: JSON.stringify({ dry_run: isDryRun })", html)

        # Discovery telemetry distinguishes qualified cap from raw cards inspected
        f1 = "https://www.naukri.com/genai-jobs-in-pune"
        f1_q = apply_naukri_search_filters(f1, sort_by_date=True, job_age_days=30)
        p1 = NaukriJobScraper._build_paginated_url(f1_q, 1)
        cards = [
            _FakeCard("Old Card", "A", "https://www.naukri.com/job-listings-100000000010", "45 Days Ago"),
            _FakeCard("Fresh Card", "B", "https://www.naukri.com/job-listings-100000000011", "Today"),
        ]
        page = _FakePage({p1: cards})
        scraper = NaukriJobScraper(headless=True)
        with (
            patch.object(scraper, "check_session_health", return_value={"healthy": True, "reason": "ok"}),
            patch("src.automation.naukri_scraper.BrowserFactory", return_value=_FakeFactory(page)),
            patch("src.automation.naukri_scraper.ProfileRepository.load", return_value={"experience": {"total_years": 5}, "preferences": {"target_locations": ["Pune"]}}),
            patch("src.automation.naukri_scraper.asyncio.sleep", return_value=None),
        ):
            jobs = asyncio.run(scraper.scrape_recent_jobs(search_urls=[f1], max_age_days=30, max_results=1))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(scraper.last_discovery_stats["discovered"], 1)
        self.assertEqual(scraper.last_discovery_stats["raw_cards_inspected"], 2)


if __name__ == "__main__":
    unittest.main()
