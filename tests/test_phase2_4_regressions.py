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
from src.automation.apply_cycle_helper import execute_leased_apply_cycle
from src.automation.hourly_apply_cron import HourlyApplyCron
from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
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
    generate_historical_reconciliation_report,
    get_queue_summary,
    load_applications,
    load_cron_state,
    load_discovery_state,
    requeue_deferred_jobs,
    save_cron_state,
    save_discovery_state,
    upsert_application,
)
from src.core.locks import (
    is_shutting_down,
    mark_shutting_down,
    register_active_worker,
    reset_shutdown_flag,
    unregister_active_worker,
    wait_for_active_workers,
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

    def test_12_phase243_easy_apply_confirmation_variants(self):
        class _ClickBtn:
            def __init__(self, pg=None): self._pg = pg
            async def is_visible(self): return True
            async def scroll_into_view_if_needed(self): return None
            async def click(self, force=False):
                if self._pg is not None:
                    self._pg.clicked = True
                return None
            async def inner_text(self): return "Apply"

        class _TextEl:
            def __init__(self, text): self._t = text
            async def is_visible(self): return True
            async def inner_text(self): return self._t

        class _EnginePage:
            def __init__(self, steps_fn):
                self.url = "https://www.naukri.com/job-listings-genai-100000000123"
                self.polls = 0
                self.clicked = False
                self._fn = steps_fn
            async def goto(self, url=None, *a, **kw):
                if url:
                    self.url = url
                return None
            async def inner_text(self, sel): return "GenAI Engineer Job"
            async def screenshot(self, path=None):
                if path: Path(path).write_bytes(b"PNG")
            async def query_selector(self, sel):
                if "button:has-text('Apply')" in sel and "Applied" not in sel:
                    return _ClickBtn(self)
                if "h1" in sel or "jd-header-title" in sel:
                    return _TextEl("GenAI Engineer")
                if "comp-name" in sel or "company-name" in sel:
                    return _TextEl("Acme AI")
                return self._fn(self, sel)

        async def _no_popup(*a, **kw):
            await asyncio.sleep(0.05)
            return None

        # 1. Transient confirmation toast on poll #2 (scoped .apply-message) -> applied
        def _transient_toast(pg, sel):
            if sel == ".apply-message" and pg.polls >= 1:
                return _TextEl("Applied to GenAI Engineer")
            return None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        pg1 = _EnginePage(_transient_toast)
        orig_sleep = asyncio.sleep

        async def _fast_sleep(_):
            pg1.polls += 1
            await orig_sleep(0.01)

        with (
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_check_already_applied", return_value=False),
            patch.object(eng, "_wait_for_popup", side_effect=_no_popup),
            patch.object(eng, "_detect_in_app_questionnaire", return_value=False),
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FakeFactory(pg1)),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", side_effect=_fast_sleep),
        ):
            res1 = asyncio.run(eng.apply_to_job("https://www.naukri.com/job-listings-genai-100000000123", "Pune", dry_run=False))
        self.assertEqual(res1["status"], "applied")
        self.assertTrue(res1["clicked_apply"])

        # 2. Delayed button transition ("Apply" -> "Applied") when pre-click had no "Applied"
        def _delayed_btn(pg, sel):
            if sel == "button:has-text('Applied')" and pg.clicked and pg.polls >= 1:
                return _TextEl("Applied")
            return None

        pg_btn = _EnginePage(_delayed_btn)

        async def _fast_sleep_btn(_):
            if pg_btn.clicked:
                pg_btn.polls += 1
            await orig_sleep(0.01)

        with (
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_check_already_applied", return_value=False),
            patch.object(eng, "_wait_for_popup", side_effect=_no_popup),
            patch.object(eng, "_detect_in_app_questionnaire", return_value=False),
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FakeFactory(pg_btn)),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", side_effect=_fast_sleep_btn),
        ):
            res_btn = asyncio.run(eng.apply_to_job("https://www.naukri.com/job-listings-genai-100000000125", "Pune", dry_run=False))
        self.assertEqual(res_btn["status"], "applied")

        # 3. Pre-existing stale "Applied" button -> NOT accepted -> uncertain
        def _stale_btn(pg, sel):
            if sel == "button:has-text('Applied')":
                return _TextEl("Applied")
            return None

        pg_stale = _EnginePage(_stale_btn)
        with (
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_check_already_applied", return_value=False),
            patch.object(eng, "_wait_for_popup", side_effect=_no_popup),
            patch.object(eng, "_detect_in_app_questionnaire", return_value=False),
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FakeFactory(pg_stale)),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            res_stale = asyncio.run(eng.apply_to_job("https://www.naukri.com/job-listings-genai-100000000126", "Pune", dry_run=False))
        self.assertEqual(res_stale["status"], "uncertain")

        # 4. Generic false-success text & misleading JD paragraph -> MUST NOT accept -> uncertain + screenshot
        def _false_success(pg, sel):
            if sel == ".success-message":
                return _TextEl("Profile saved successfully")
            return None

        pg2 = _EnginePage(_false_success)
        with (
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_check_already_applied", return_value=False),
            patch.object(eng, "_wait_for_popup", side_effect=_no_popup),
            patch.object(eng, "_detect_in_app_questionnaire", return_value=False),
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FakeFactory(pg2)),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            res2 = asyncio.run(eng.apply_to_job("https://www.naukri.com/job-listings-genai-100000000124", "Pune", dry_run=False))
        self.assertEqual(res2["status"], "uncertain")
        self.assertTrue(res2["uncertain"])
        self.assertTrue(res2.get("proof_screenshot"))

        # 5. Questionnaire drawer & external popup detection concurrently
        pg_q = _EnginePage(lambda pg, sel: None)
        with (
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_check_already_applied", return_value=False),
            patch.object(eng, "_wait_for_popup", side_effect=_no_popup),
            patch.object(eng, "_detect_in_app_questionnaire", return_value=True),
            patch.object(eng, "_execute_path_2_questionnaire", return_value={"status": "applied", "path": "path_2_in_app_questionnaire"}),
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FakeFactory(pg_q)),
        ):
            res_q = asyncio.run(eng.apply_to_job("https://www.naukri.com/job-listings-genai-100000000127", "Pune", dry_run=False))
        self.assertEqual(res_q["path"], "path_2_in_app_questionnaire")

        async def _yes_popup(*a, **kw):
            return object()

        pg_ext = _EnginePage(lambda pg, sel: None)
        with (
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_check_already_applied", return_value=False),
            patch.object(eng, "_wait_for_popup", side_effect=_yes_popup),
            patch.object(eng, "_execute_path_3_external", return_value={"status": "applied", "path": "path_3_external_ats"}),
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FakeFactory(pg_ext)),
        ):
            res_ext = asyncio.run(eng.apply_to_job("https://www.naukri.com/job-listings-genai-100000000128", "Pune", dry_run=False))
        self.assertEqual(res_ext["path"], "path_3_external_ats")

    def test_13_phase243_uncertain_metadata_and_authorized_live_promotion(self):
        # Live queued job must NOT be consumed by Dry-Run cycle
        enqueue_job(
            self.uid,
            "live_keep",
            priority=100,
            dry_run=False,
            payload={"job_id": "live_keep", "title": "GenAI Lead", "company": "Beta", "url": "https://www.naukri.com/job-listings-genai-live_keep", "location": "Pune", "experience": "4-6 Yrs", "age_days": 0, "date_unknown": False, "dry_run": False},
        )

        scraper = NaukriJobScraper(headless=True)
        dry_targeted = []
        live_targeted = []

        async def _fake_apply_engine(self_eng, job_url, location="", dry_run=True, **kw):
            if dry_run:
                dry_targeted.append(job_url)
                return {"status": "applied", "path": "path_1_easy_apply", "clicked_apply": True}
            live_targeted.append(job_url)
            return {"status": "uncertain", "uncertain": True, "path": "path_1_easy_apply", "clicked_apply": True, "message": "Apply clicked, confirmation unverified."}

        with (
            patch.object(scraper, "scrape_recent_jobs", return_value=[]),
            patch("src.automation.naukri_scraper.ProfileRepository.load", return_value={"experience": {"total_years": 5}, "preferences": {"target_locations": ["Pune"], "keywords": ["GenAI"]}}),
            patch("src.automation.naukri_scraper.ProfileRepository.get_excluded_companies", return_value=[]),
            patch("src.automation.naukri_scraper.user_keywords", return_value=["GenAI"]),
            patch("src.automation.naukri_apply_engine.NaukriAutoApplyEngine.apply_to_job", new=_fake_apply_engine),
        ):
            # 1. Dry-Run cycle must skip live_keep
            asyncio.run(scraper.run_autonomous_apply_cycle(max_jobs_to_apply=5, max_age_days=30, dry_run=True))
            self.assertEqual(dry_targeted, [])

            # 2. End-to-end run_autonomous_apply_cycle(dry_run=False) with empty scrape promotes eligible Dry-Run backlog
            enqueue_job(
                self.uid,
                "promo_1",
                priority=90,
                dry_run=True,
                payload={"job_id": "promo_1", "title": "GenAI Engineer", "company": "Acme", "url": "https://www.naukri.com/job-listings-genai-promo_1", "location": "Pune", "experience": "4-6 Yrs", "age_days": 1, "date_unknown": False, "dry_run": True},
            )
            upsert_application(
                self.uid,
                "promo_1",
                {"job_id": "promo_1", "title": "GenAI", "company": "Acme", "url": "https://www.naukri.com/job-listings-genai-promo_1", "status": "applied", "dry_run": True, "path": "path_1_easy_apply", "applied_at": "2026-12-07T20:00:00"},
                portal="naukri",
            )
            asyncio.run(scraper.run_autonomous_apply_cycle(max_jobs_to_apply=5, max_age_days=30, dry_run=False))

        self.assertEqual(len(live_targeted), 2)
        app = load_applications(self.uid)["promo_1"]
        self.assertEqual(app["status"], "uncertain")
        self.assertFalse(app["dry_run"])
        self.assertIn("confirmation unverified", app["error_message"])
        self.assertTrue(app.get("previous_history"))

        rep = generate_historical_reconciliation_report(self.uid)
        self.assertEqual(rep["uncertain_live_queue_count"], 2)
        self.assertIn("recovery_limitations", rep)

    def test_14_phase243_graceful_shutdown_pre_vs_post_click_and_lifecycle(self):
        # Subcase A: Pre-click shutdown error preserves prior Dry-Run record and requeues without burning retries
        upsert_application(self.uid, "shut_1", {"job_id": "shut_1", "status": "applied", "dry_run": True, "path": "path_1_easy_apply"}, portal="naukri")
        enqueue_job(self.uid, "shut_1", dry_run=True, payload={"job_id": "shut_1", "title": "AI", "company": "Co", "url": "https://www.naukri.com/1"})
        enqueue_job(self.uid, "shut_2", dry_run=True, payload={"job_id": "shut_2", "title": "AI2", "company": "Co2", "url": "https://www.naukri.com/2"})

        async def _pre_click_shutdown(job):
            mark_shutting_down()
            return {"status": "error", "attempt_state": "pre_submission", "clicked_apply": False, "message": "cannot schedule new futures after shutdown"}

        try:
            ledger = load_applications(self.uid)
            results, _ = asyncio.run(
                execute_leased_apply_cycle(
                    apply_queue=[
                        {"job_id": "shut_1", "title": "AI", "company": "Co", "url": "https://www.naukri.com/1"},
                        {"job_id": "shut_2", "title": "AI2", "company": "Co2", "url": "https://www.naukri.com/2"},
                    ],
                    ledger=ledger,
                    portal="naukri",
                    source_workflow="autopilot",
                    dry_run=False,
                    excluded_companies=[],
                    apply_fn=_pre_click_shutdown,
                    record_fn=lambda jid, entry: ledger,
                    delay_seconds=0,
                )
            )
            self.assertEqual(results, [])
            self.assertEqual(load_applications(self.uid)["shut_1"]["status"], "applied")
            self.assertEqual(get_queue_summary(self.uid)["queued"], 2)
        finally:
            reset_shutdown_flag()

        # Subcase B: Post-click applied result during shutdown MUST be recorded 'applied', NEVER requeued!
        enqueue_job(self.uid, "shut_done", dry_run=False, payload={"job_id": "shut_done", "title": "AI3", "company": "Co3", "url": "https://www.naukri.com/3"})

        async def _post_click_applied_during_shutdown(job):
            mark_shutting_down()
            return {"status": "applied", "clicked_apply": True, "path": "path_1_easy_apply", "message": "Applied"}

        try:
            ledger = load_applications(self.uid)
            results2, _ = asyncio.run(
                execute_leased_apply_cycle(
                    apply_queue=[{"job_id": "shut_done", "title": "AI3", "company": "Co3", "url": "https://www.naukri.com/3"}],
                    ledger=ledger,
                    portal="naukri",
                    source_workflow="batch_apply",
                    dry_run=False,
                    excluded_companies=[],
                    apply_fn=_post_click_applied_during_shutdown,
                    record_fn=lambda jid, entry: {**ledger, jid: entry},
                    delay_seconds=0,
                )
            )
            self.assertEqual(len(results2), 1)
            self.assertEqual(results2[0]["result"]["status"], "applied")
        finally:
            reset_shutdown_flag()

        # Subcase C: Active worker registration blocks wait_for_active_workers until unregistered
        register_active_worker()
        self.assertFalse(wait_for_active_workers(timeout=0.05))
        unregister_active_worker()
        self.assertTrue(wait_for_active_workers(timeout=0.2))

    def test_15_phase243_1_shutdown_lock_timeout_and_worker_tracking(self):
        import threading
        import time as _time
        import src.core.locks as locks
        import src.api.main as main_mod
        from src.automation.browser_factory import safe_playwright_exec

        # 1. Timeout on wait_for_active_workers MUST NOT release process lock while worker is active;
        # deferred release unlocks only when the last active worker unregisters.
        import tempfile
        with tempfile.TemporaryDirectory() as lock_td:
            locks.acquire_process_lock(Path(lock_td))
            register_active_worker()
            try:
                with patch("src.api.main.wait_for_active_workers", return_value=False):
                    asyncio.run(main_mod._release_process_lock_on_shutdown())
                self.assertIsNotNone(locks._PROCESS_LOCK_HANDLE)
                unregister_active_worker()
                self.assertIsNone(locks._PROCESS_LOCK_HANDLE)
            finally:
                locks.release_process_lock()
                reset_shutdown_flag()

        # 2. Cancelling asyncio task around safe_playwright_exec must NOT unregister worker before thread finishes
        started = threading.Event()
        release_thread = threading.Event()

        async def _blocking_playwright():
            started.set()
            while not release_thread.is_set():
                _time.sleep(0.01)
            return "done"

        async def _run_cancel_check():
            t = asyncio.create_task(safe_playwright_exec(_blocking_playwright))
            while not started.is_set():
                await asyncio.sleep(0.01)
            self.assertGreaterEqual(locks.get_active_worker_count(), 1)
            t.cancel()
            await asyncio.sleep(0.05)
            self.assertGreaterEqual(locks.get_active_worker_count(), 1)
            release_thread.set()
            with self.assertRaises(asyncio.CancelledError):
                await t
            self.assertEqual(locks.get_active_worker_count(), 0)

        asyncio.run(_run_cancel_check())

        # 3. Discovery (run_autonomous_apply_cycle) registers active worker during scrape_recent_jobs
        scraper = NaukriJobScraper(headless=True)
        seen_counts = []

        async def _check_count(*a, **kw):
            seen_counts.append(locks.get_active_worker_count())
            return []

        with (
            patch.object(scraper, "scrape_recent_jobs", side_effect=_check_count),
            patch("src.automation.naukri_scraper.ProfileRepository.load", return_value={"experience": {"total_years": 5}, "preferences": {"target_locations": ["Pune"]}}),
            patch("src.automation.naukri_scraper.ProfileRepository.get_excluded_companies", return_value=[]),
        ):
            asyncio.run(scraper.run_autonomous_apply_cycle(max_jobs_to_apply=1, max_age_days=30, dry_run=True))
        self.assertGreaterEqual(seen_counts[0], 1)
        self.assertEqual(locks.get_active_worker_count(), 0)

    def test_16_phase243_1_confirmation_job_binding_and_negative_rejection(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine

        class _El:
            def __init__(self, t): self._t = t
            async def is_visible(self): return True
            async def inner_text(self): return self._t

        class _Pg:
            def __init__(self, url, sel, txt):
                self.url = url
                self._sel = sel
                self._txt = txt
            async def query_selector(self, sel):
                return _El(self._txt) if sel == self._sel else None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        job_info = {"job_id": "100000000123", "title": "GenAI Engineer", "company": "Acme AI"}
        target_url = "https://www.naukri.com/job-listings-genai-100000000123"

        self.assertFalse(asyncio.run(eng._check_easy_apply_success(_Pg(target_url, ".apply-message", "Unsuccessfully applied to GenAI Engineer"), job_info=job_info)))
        self.assertFalse(asyncio.run(eng._check_easy_apply_success(_Pg(target_url, ".apply-message", "You have not applied"), job_info=job_info)))
        self.assertFalse(asyncio.run(eng._check_easy_apply_success(_Pg(target_url, ".apply-message", "Applied to Java Developer"), job_info=job_info)))
        self.assertFalse(asyncio.run(eng._check_easy_apply_success(_Pg("https://www.naukri.com/job-listings-other-999999999999", ".apply-message", "Applied to GenAI Engineer"), job_info=job_info)))
        self.assertTrue(asyncio.run(eng._check_easy_apply_success(_Pg(target_url, ".apply-message", "Applied to GenAI Engineer"), job_info=job_info)))

    def test_17_phase243_1_unified_attempt_state_across_paths_and_ats(self):
        from src.automation.ats_engine import strict_post_submit_verify
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.submission_state import (
            ATTEMPT_PRE_SUBMISSION,
            ATTEMPT_SUBMITTED_UNCONFIRMED,
            ATTEMPT_UNKNOWN,
            classify_attempt_state,
            should_requeue_on_shutdown,
        )

        # 1. Missing attempt_state never defaults to pre_submission (cannot requeue on shutdown)
        missing_res = {"status": "failed", "message": "cannot schedule new futures after shutdown"}
        self.assertEqual(classify_attempt_state(missing_res), ATTEMPT_UNKNOWN)
        self.assertFalse(should_requeue_on_shutdown(missing_res, is_shutdown=True))

        # 2. Path 2 questionnaire: pre-submit non-answerable prompt vs post-submit unconfirmed
        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        class _QPage:
            url = "https://www.naukri.com/job-listings-genai-100000000123"
            async def query_selector(self, sel): return None
            async def query_selector_all(self, sel): return []
            class _KB:
                async def press(self, k): return None
            keyboard = _KB()

        with (
            patch.object(eng, "_check_easy_apply_success", return_value=False),
            patch.object(eng, "_get_current_question_text", return_value="Enter Captcha"),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            q_pre = asyncio.run(eng._execute_path_2_questionnaire(_QPage(), is_dubai=False, dry_run=False, timestamp="t1"))
        self.assertEqual(q_pre["attempt_state"], ATTEMPT_PRE_SUBMISSION)
        self.assertFalse(q_pre["clicked_apply"])

        # 3. ATS strict_post_submit_verify: post-click exception -> submission_attempted + uncertain (never requeued)
        class _FailBtn:
            async def is_visible(self): return True
            async def scroll_into_view_if_needed(self): return None
            async def click(self): raise RuntimeError("target closed")

        class _AtsPage:
            url = "https://jobs.lever.co/acme/123"
            async def query_selector(self, sel): return None
            async def inner_text(self, sel): return "Apply"

        ats_res = asyncio.run(strict_post_submit_verify(_AtsPage(), _FailBtn(), "lever", dry_run=False))
        self.assertEqual(ats_res["attempt_state"], ATTEMPT_SUBMITTED_UNCONFIRMED)
        self.assertTrue(ats_res["uncertain"])
        self.assertFalse(should_requeue_on_shutdown(ats_res, is_shutdown=True))

        # Shutdown cycle with post-click Path 3 result preserves uncertain in SQLite (no requeue)
        enqueue_job(self.uid, "ats_shut", dry_run=False, payload={"job_id": "ats_shut", "title": "AI", "company": "Co", "url": "https://www.naukri.com/4"})
        async def _ats_shutdown(job):
            mark_shutting_down()
            return ats_res

        try:
            ledger = load_applications(self.uid)
            asyncio.run(
                execute_leased_apply_cycle(
                    apply_queue=[{"job_id": "ats_shut", "title": "AI", "company": "Co", "url": "https://www.naukri.com/4"}],
                    ledger=ledger,
                    portal="naukri",
                    source_workflow="batch_apply",
                    dry_run=False,
                    excluded_companies=[],
                    apply_fn=_ats_shutdown,
                    record_fn=lambda jid, entry: {**ledger, jid: entry},
                    delay_seconds=0,
                )
            )
            self.assertEqual(get_queue_summary(self.uid)["uncertain"], 1)
            self.assertEqual(get_queue_summary(self.uid)["queued"], 0)
        finally:
            reset_shutdown_flag()

    def test_18_phase243_3_strict_job_identity_confirmation(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine

        class _El:
            def __init__(self, t): self._t = t
            async def is_visible(self): return True
            async def inner_text(self): return self._t

        class _Pg:
            def __init__(self, url, sel, txt):
                self.url = url
                self._sel = sel
                self._txt = txt
            async def query_selector(self, sel):
                return _El(self._txt) if sel == self._sel else None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        job_info = {"job_id": "100000000123", "title": "Senior GenAI Python Engineer", "company": "Acme AI"}
        url = "https://www.naukri.com/job-listings-senior-genai-python-engineer-100000000123"

        # Exact false-positive phrases from PHASE2_4_3_2_FINAL_REVIEW.md must be rejected
        self.assertFalse(asyncio.run(eng._check_easy_apply_success(_Pg(url, ".apply-message", "Applied to Senior Python Backend Role"), job_info=job_info)))
        self.assertFalse(asyncio.run(eng._check_easy_apply_success(_Pg(url, ".apply-message", "Applied to Java Architect at Acme AI"), job_info=job_info)))
        # Similar title or wrong company or missing target title must be rejected
        self.assertFalse(asyncio.run(eng._check_easy_apply_success(_Pg(url, ".apply-message", "Applied to GenAI Python Engineer"), job_info=job_info)))
        self.assertFalse(asyncio.run(eng._check_easy_apply_success(_Pg(url, ".apply-message", "Applied to Senior GenAI Python Engineer at Other Corp"), job_info=job_info)))
        self.assertFalse(asyncio.run(eng._check_easy_apply_success(_Pg(url, ".apply-message", "Applied to Senior GenAI Python Engineer"), job_info={"job_id": "100000000123"})))
        # Exact normalized target title (and company when named) confirms
        self.assertTrue(asyncio.run(eng._check_easy_apply_success(_Pg(url, ".apply-message", "Applied to Senior GenAI Python Engineer"), job_info=job_info)))
        self.assertTrue(asyncio.run(eng._check_easy_apply_success(_Pg(url, ".apply-message", "Applied to Senior GenAI Python Engineer at Acme AI"), job_info=job_info)))

    def test_19_phase243_3_monotonic_attempt_state_and_path2_3_exceptions(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.submission_state import (
            ATTEMPT_CONFIRMED,
            ATTEMPT_PRE_SUBMISSION,
            ATTEMPT_SUBMITTED_UNCONFIRMED,
            ATTEMPT_UNKNOWN,
            advance_attempt_state,
        )

        # 1. Monotonic state never silently downgrades attempted/confirmed/unknown to pre_submission
        self.assertEqual(advance_attempt_state(ATTEMPT_SUBMITTED_UNCONFIRMED, ATTEMPT_PRE_SUBMISSION), ATTEMPT_SUBMITTED_UNCONFIRMED)
        self.assertEqual(advance_attempt_state(ATTEMPT_CONFIRMED, ATTEMPT_PRE_SUBMISSION), ATTEMPT_CONFIRMED)
        self.assertEqual(advance_attempt_state(ATTEMPT_UNKNOWN, ATTEMPT_PRE_SUBMISSION), ATTEMPT_UNKNOWN)

        # 2. Missing attempt_state outside shutdown must NOT permit automatic retry (must become uncertain)
        enqueue_job(self.uid, "missing_live", dry_run=False, payload={"job_id": "missing_live", "title": "AI", "company": "Co", "url": "https://www.naukri.com/5"})
        async def _missing_state_fail(job):
            return {"status": "failed", "message": "network glitch without attempt_state"}

        ledger = load_applications(self.uid)
        results, _ = asyncio.run(
            execute_leased_apply_cycle(
                apply_queue=[{"job_id": "missing_live", "title": "AI", "company": "Co", "url": "https://www.naukri.com/5"}],
                ledger=ledger,
                portal="naukri",
                source_workflow="batch_apply",
                dry_run=False,
                excluded_companies=[],
                apply_fn=_missing_state_fail,
                record_fn=lambda jid, entry: {**ledger, jid: entry},
                delay_seconds=0,
            )
        )
        self.assertEqual(get_queue_summary(self.uid)["uncertain"], 1)
        self.assertEqual(get_queue_summary(self.uid)["failed"], 0)

        # 3. Actual apply_to_job Path 3 & Path 2 exceptions preserve unknown/submission_attempted as uncertain
        class _Btn:
            async def is_visible(self): return True
            async def scroll_into_view_if_needed(self): return None
            async def click(self, force=False): return None

        class _TextEl:
            def __init__(self, t): self._t = t
            async def is_visible(self): return True
            async def inner_text(self): return self._t

        class _Page:
            url = "https://www.naukri.com/job-listings-genai-100000000200"
            async def goto(self, url=None, *a, **kw):
                if url: self.url = url
            async def inner_text(self, sel): return "GenAI Job"
            async def screenshot(self, path=None):
                if path: Path(path).write_bytes(b"PNG")
            async def query_selector(self, sel):
                if "h1" in sel or "jd-header-title" in sel: return _TextEl("GenAI Engineer")
                if "comp-name" in sel or "company-name" in sel: return _TextEl("Acme AI")
                if "button" in sel: return _Btn()
                return None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        with (
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_check_already_applied", return_value=False),
            patch.object(eng, "_is_external_apply_button", return_value=True),
            patch.object(eng, "_wait_for_popup", return_value=None),
            patch.object(eng, "_execute_path_3_external", side_effect=RuntimeError("ATS crash")),
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FakeFactory(_Page())),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            res_p3 = asyncio.run(eng.apply_to_job("https://www.naukri.com/job-listings-genai-100000000200", "Pune", dry_run=False))
        self.assertEqual(res_p3["status"], "uncertain")
        self.assertTrue(res_p3["uncertain"])
        self.assertEqual(res_p3["attempt_state"], ATTEMPT_UNKNOWN)

        with (
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_check_already_applied", return_value=False),
            patch.object(eng, "_is_external_apply_button", return_value=False),
            patch.object(eng, "_check_easy_apply_success", return_value=False),
            patch.object(eng, "_wait_for_popup", return_value=None),
            patch.object(eng, "_detect_in_app_questionnaire", return_value=True),
            patch.object(eng, "_execute_path_2_questionnaire", side_effect=RuntimeError("Drawer crash")),
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FakeFactory(_Page())),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            res_p2 = asyncio.run(eng.apply_to_job("https://www.naukri.com/job-listings-genai-100000000201", "Pune", dry_run=False))
        self.assertEqual(res_p2["status"], "uncertain")
        self.assertTrue(res_p2["uncertain"])
        self.assertEqual(res_p2["attempt_state"], ATTEMPT_SUBMITTED_UNCONFIRMED)

        # Pre-click exception (no Apply button) stays error + pre_submission
        with (
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_check_already_applied", return_value=False),
            patch.object(eng, "_is_external_apply_button", return_value=False),
            patch.object(eng, "_locate_apply_button", return_value=None),
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FakeFactory(_Page())),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            res_pre = asyncio.run(eng.apply_to_job("https://www.naukri.com/job-listings-genai-100000000202", "Pune", dry_run=False))
        self.assertEqual(res_pre["status"], "error")
        self.assertEqual(res_pre["attempt_state"], ATTEMPT_PRE_SUBMISSION)

    def test_20_phase244_quota_detection_shared_stop_and_verify(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.core.db.store import (
            clear_portal_quota_blocked,
            load_portal_quota_state,
            set_portal_quota_blocked,
        )
        from src.automation.pending_questions_manager import PendingQuestionsManager
        from src.api.main import _execute_retry_failed_jobs

        class _TextEl:
            def __init__(self, t): self._t = t
            async def is_visible(self): return True
            async def inner_text(self): return self._t

        class _QuotaPage:
            url = "https://www.naukri.com/job-listings-genai-100000000301"
            async def goto(self, url=None, *a, **kw):
                if url: self.url = url
            async def inner_text(self, sel): return "Notice: Your daily quota has been expired."
            async def screenshot(self, path=None):
                if path: Path(path).write_bytes(b"PNG")
            async def query_selector(self, sel):
                if "h1" in sel or "jd-header-title" in sel: return _TextEl("GenAI Engineer")
                if "comp-name" in sel or "company-name" in sel: return _TextEl("Acme AI")
                return None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        with (
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_check_already_applied", return_value=False),
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FakeFactory(_QuotaPage())),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            q_res = asyncio.run(eng.apply_to_job("https://www.naukri.com/job-listings-genai-100000000301", "Pune", dry_run=False))
        self.assertEqual(q_res["status"], "quota_blocked")
        self.assertEqual(q_res["attempt_state"], "pre_submission")

        # Shared stop across execute_leased_apply_cycle, Autopilot, Retry Failed, and Save & Re-Apply
        upsert_application(self.uid, "q_dry", {"job_id": "q_dry", "status": "applied", "dry_run": True, "path": "path_1_easy_apply", "url": "https://www.naukri.com/q1"}, portal="naukri")
        enqueue_job(self.uid, "q_dry", dry_run=True, payload={"job_id": "q_dry", "title": "AI", "company": "Co", "url": "https://www.naukri.com/q1"})
        enqueue_job(self.uid, "q_next", dry_run=True, payload={"job_id": "q_next", "title": "AI2", "company": "Co2", "url": "https://www.naukri.com/q2"})
        calls = []

        async def _hit_quota(job):
            calls.append(job["job_id"])
            return q_res

        ledger = load_applications(self.uid)
        asyncio.run(
            execute_leased_apply_cycle(
                apply_queue=[
                    {"job_id": "q_dry", "title": "AI", "company": "Co", "url": "https://www.naukri.com/q1"},
                    {"job_id": "q_next", "title": "AI2", "company": "Co2", "url": "https://www.naukri.com/q2"},
                ],
                ledger=ledger,
                portal="naukri",
                source_workflow="batch_apply",
                dry_run=False,
                excluded_companies=[],
                apply_fn=_hit_quota,
                record_fn=lambda jid, entry: ledger,
                delay_seconds=0,
            )
        )
        self.assertEqual(calls, ["q_dry"])
        self.assertTrue(load_portal_quota_state(self.uid, "naukri")["blocked"])
        self.assertEqual(load_applications(self.uid)["q_dry"]["status"], "applied")
        self.assertEqual(get_queue_summary(self.uid)["queued"], 2)

        scraper = NaukriJobScraper(headless=True)
        auto_res = asyncio.run(scraper.run_autonomous_apply_cycle(max_jobs_to_apply=5, max_age_days=30, dry_run=False))
        self.assertEqual(auto_res["status"], "quota_blocked")
        self.assertTrue(load_portal_quota_state(self.uid, "naukri")["notified"])

        upsert_application(self.uid, "f_retry", {"job_id": "f_retry", "status": "failed", "dry_run": False, "url": "https://www.naukri.com/fr"}, portal="naukri")
        retry_res = asyncio.run(_execute_retry_failed_jobs(dry_run=False))
        self.assertEqual(retry_res["status"], "quota_blocked")

        pm = PendingQuestionsManager()
        pm.add_pending_question("pq_q", "AI", "Co", "https://www.naukri.com/pq", "Pune", "Notice Period?")
        reapply_res = asyncio.run(pm.resolve_and_reapply("pq_q", "Notice Period?", "30 days", dry_run=False))
        self.assertEqual(reapply_res["status"], "quota_blocked")

        # Only verified availability clears quota_blocked
        with (
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FakeFactory(_QuotaPage())),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            still_blocked = asyncio.run(eng.verify_quota_available())
        self.assertFalse(still_blocked["available"])
        clear_portal_quota_blocked(self.uid, "naukri", verified_by="test")
        self.assertFalse(load_portal_quota_state(self.uid, "naukri")["blocked"])

    def test_21_phase244_timeframe_isolation_and_preference_broadening(self):
        enqueue_job(self.uid, "age_3", dry_run=True, payload={"job_id": "age_3", "title": "GenAI Dev", "company": "Co", "url": "https://www.naukri.com/a3", "location": "Pune", "experience": "5 Yrs", "age_days": 3, "date_unknown": False, "dry_run": True})
        enqueue_job(self.uid, "age_21", dry_run=True, payload={"job_id": "age_21", "title": "GenAI Lead", "company": "Co2", "url": "https://www.naukri.com/a21", "location": "Pune", "experience": "5 Yrs", "age_days": 21, "date_unknown": False, "dry_run": True})
        enqueue_job(self.uid, "age_35", dry_run=True, payload={"job_id": "age_35", "title": "GenAI Old", "company": "Co3", "url": "https://www.naukri.com/a35", "location": "Pune", "experience": "5 Yrs", "age_days": 35, "date_unknown": False, "dry_run": True})
        enqueue_job(self.uid, "loc_mumbai", dry_run=True, payload={"job_id": "loc_mumbai", "title": "GenAI Architect", "company": "Co4", "url": "https://www.naukri.com/am", "location": "Mumbai", "experience": "5 Yrs", "age_days": 2, "date_unknown": False, "dry_run": True})

        scraper = NaukriJobScraper(headless=True)
        targeted = []

        async def _fake_apply(self_eng, job_url, location="", dry_run=True, **kw):
            targeted.append(job_url)
            return {"status": "applied", "path": "path_1_easy_apply", "clicked_apply": True}

        prof_pune = {"experience": {"total_years": 5}, "preferences": {"target_locations": ["Pune"], "keywords": ["GenAI"]}}
        prof_both = {"experience": {"total_years": 5}, "preferences": {"target_locations": ["Pune", "Mumbai"], "keywords": ["GenAI"]}}

        with (
            patch.object(scraper, "scrape_recent_jobs", return_value=[]),
            patch("src.automation.naukri_scraper.ProfileRepository.get_excluded_companies", return_value=[]),
            patch("src.automation.naukri_scraper.user_keywords", return_value=["GenAI"]),
            patch("src.automation.naukri_apply_engine.NaukriAutoApplyEngine.apply_to_job", new=_fake_apply),
        ):
            with patch("src.automation.naukri_scraper.ProfileRepository.load", return_value=prof_pune):
                asyncio.run(scraper.run_autonomous_apply_cycle(max_jobs_to_apply=10, max_age_days=7, dry_run=True))
                self.assertEqual(targeted, ["https://www.naukri.com/a3"])
                # age_21 remains queued (not expired!), age_35 expired, loc_mumbai deferred
                q_summary = get_queue_summary(self.uid)
                self.assertEqual(q_summary["expired"], 1)
                self.assertEqual(q_summary["queued"], 1)
                self.assertEqual(q_summary["deferred"], 1)

                # 30d cycle picks up age_21 without rediscovery
                asyncio.run(scraper.run_autonomous_apply_cycle(max_jobs_to_apply=10, max_age_days=30, dry_run=True))
                self.assertIn("https://www.naukri.com/a21", targeted)

            # Broadening preferences to include Mumbai re-promotes loc_mumbai automatically
            with patch("src.automation.naukri_scraper.ProfileRepository.load", return_value=prof_both):
                asyncio.run(scraper.run_autonomous_apply_cycle(max_jobs_to_apply=10, max_age_days=30, dry_run=True))
                self.assertIn("https://www.naukri.com/am", targeted)

    def test_22_phase244_recovery_report_and_protected_deletion(self):
        from src.core.db.store import delete_applications_guarded, mark_queue_items_status

        enqueue_job(self.uid, "exp_7d_bug", dry_run=False, payload={"job_id": "exp_7d_bug", "age_days": 21, "date_unknown": False, "dry_run": False})
        mark_queue_items_status(self.uid, {"exp_7d_bug": ("expired", "Listing expired in backlog (estimated age 21.1d > 7d limit).")})

        upsert_application(self.uid, "prot_live", {"job_id": "prot_live", "status": "applied", "dry_run": False, "path": "path_1_easy_apply"}, portal="naukri")
        upsert_application(self.uid, "prot_already", {"job_id": "prot_already", "status": "applied", "dry_run": False, "path": "already_applied"}, portal="naukri")
        upsert_application(self.uid, "prot_unc", {"job_id": "prot_unc", "status": "uncertain", "uncertain": True, "dry_run": False, "error_message": "Your daily quota has been expired."}, portal="naukri")
        upsert_application(self.uid, "del_dry", {"job_id": "del_dry", "status": "failed", "dry_run": True, "path": "error"}, portal="naukri")

        rep = generate_historical_reconciliation_report(self.uid)
        self.assertEqual(rep["incorrectly_expired_within_30d_count"], 1)
        self.assertEqual(rep["uncertain_quota_banner_count"], 1)

        del_res = delete_applications_guarded(self.uid, ["prot_live", "prot_already", "prot_unc", "del_dry"])
        self.assertEqual(del_res["deleted_ids"], ["del_dry"])
        self.assertEqual(set(del_res["protected"].keys()), {"prot_live", "prot_already", "prot_unc"})
        apps_after = load_applications(self.uid)
        self.assertIn("prot_live", apps_after)
        self.assertIn("prot_already", apps_after)
        self.assertIn("prot_unc", apps_after)
        self.assertNotIn("del_dry", apps_after)

    def test_23_phase244_overlap_email_suppression_and_dynamic_digest(self):
        from src.automation.hourly_apply_cron import HourlyApplyCron

        cron = HourlyApplyCron(recipient_email="user@example.com")
        sent_subjects = []

        class _FakeSMTP:
            def __init__(self, *a, **kw): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def login(self, *a): pass
            def sendmail(self, frm, to, msg_str):
                for line in msg_str.splitlines():
                    if line.startswith("Subject:"):
                        sent_subjects.append(line)

        import tempfile
        with tempfile.TemporaryDirectory() as rep_td, (
            patch(
                "src.automation.hourly_apply_cron.settings",
                GMAIL_USER_EMAIL="bot@example.com",
                GMAIL_APP_PASSWORD="mock_pw",
                FALLBACK_WEBHOOK_URL="",
                CRON_INTERVAL_SECONDS=3600,
                CRON_DRY_RUN=True,
                MAX_JOB_AGE_DAYS=30,
                REPORTS_DIR=Path(rep_td),
            )
        ), (
            patch("src.automation.hourly_apply_cron.smtplib.SMTP_SSL", side_effect=_FakeSMTP)
        ), (
            patch("src.automation.hourly_apply_cron.ProfileRepository.load", return_value={"personal": {"full_name": "Test"}, "preferences": {"target_locations": ["Bengaluru"], "keywords": ["MLOps"]}})
        ):
            suppressed = asyncio.run(cron._send_email_report({"status": "skipped_overlap", "jobs_scraped": 0, "jobs_targeted": 0}))
            self.assertFalse(suppressed)
            self.assertEqual(sent_subjects, [])

            sent_ok = asyncio.run(cron._send_email_report({
                "status": "quota_blocked",
                "quota_blocked": True,
                "dry_run": False,
                "max_age_days": 30,
                "target_location": "Bengaluru",
                "roles": ["MLOps"],
                "jobs_scraped": 100,
                "jobs_targeted": 0,
                "already_applied_skipped": 12,
                "applications_executed": [],
            }))
            self.assertTrue(sent_ok)
            self.assertEqual(len(sent_subjects), 1)
            self.assertIn("LIVE", sent_subjects[0])
            self.assertIn("Quota-Blocked", sent_subjects[0])
            self.assertIn("30d", sent_subjects[0])

        html_src = Path("src/api/templates/index.html").read_text(encoding="utf-8")
        self.assertNotIn("(&le; 20d)...</div>", html_src)

    def test_24_phase244_1_quota_persistence_across_scheduler_and_concurrency(self):
        import threading
        from src.core.db.store import (
            load_cron_state,
            load_discovery_state,
            load_portal_quota_state,
            save_cron_state,
            save_discovery_state,
            set_portal_quota_blocked,
        )

        set_portal_quota_blocked(self.uid, "naukri", reason="daily_quota_expired", workflow="batch_apply", message="Quota expired")
        save_discovery_state(self.uid, {"discovered": 120, "feed_cursor": 4})
        save_cron_state(self.uid, {"is_running": True, "total_cycles": 42, "latest_summary": {"status": "cycle_completed"}})

        self.assertTrue(load_portal_quota_state(self.uid, "naukri")["blocked"])
        self.assertEqual(load_discovery_state(self.uid)["discovered"], 120)
        self.assertEqual(load_cron_state(self.uid)["total_cycles"], 42)

        # Concurrent writes across threads preserve both quota_state and discovery_state
        def _w_cron():
            save_cron_state(self.uid, {"total_cycles": 43, "latest_summary": {"status": "cycle_completed"}})

        def _w_disc():
            save_discovery_state(self.uid, {"discovered": 125, "feed_cursor": 5})

        t1 = threading.Thread(target=_w_cron)
        t2 = threading.Thread(target=_w_disc)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertTrue(load_portal_quota_state(self.uid, "naukri")["blocked"])
        self.assertIn(load_discovery_state(self.uid)["discovered"], (120, 125))

    def test_25_phase244_1_quota_verify_requires_auth_and_positive_evidence(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine

        class _CleanPage:
            url = "https://www.naukri.com/mnjuser/profile"
            async def goto(self, url=None, *a, **kw):
                if url: self.url = url
            async def inner_text(self, sel): return "Profile Page"
            async def query_selector(self, sel): return None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        with (
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FakeFactory(_CleanPage())),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            # 1. Missing operator authorization -> blocked/unverified
            r1 = asyncio.run(eng.verify_quota_available())
            self.assertFalse(r1["available"])
            self.assertFalse(r1["verified"])

            # 2. Authorized read-only profile check with NO warning -> STILL does NOT clear or submit
            r2 = asyncio.run(eng.verify_quota_available(operator_authorized=True))
            self.assertFalse(r2["available"])
            self.assertFalse(r2["verified"])

    def test_26_phase244_1_recovery_age_recalculation_and_revalidation(self):
        from datetime import datetime, timedelta, timezone
        from src.core.db.engine import get_session
        from src.core.db.models import JobQueueItem
        from src.core.db.store import mark_queue_items_status

        enqueue_job(self.uid, "rec_valid", dry_run=False, payload={"job_id": "rec_valid", "title": "GenAI Engineer", "company": "Acme", "url": "https://www.naukri.com/rv", "location": "Pune", "age_days": 10, "date_unknown": False, "dry_run": False})
        enqueue_job(self.uid, "rec_aged_out", dry_run=False, payload={"job_id": "rec_aged_out", "title": "GenAI Engineer", "company": "Acme", "url": "https://www.naukri.com/rao", "location": "Pune", "age_days": 21, "date_unknown": False, "dry_run": False})
        enqueue_job(self.uid, "rec_unknown", dry_run=False, payload={"job_id": "rec_unknown", "title": "GenAI Engineer", "company": "Acme", "url": "https://www.naukri.com/ru", "location": "Pune", "date_unknown": True, "dry_run": False})
        mark_queue_items_status(self.uid, {
            "rec_valid": ("expired", "Listing expired in backlog (estimated age 10.1d > 7d limit)."),
            "rec_aged_out": ("expired", "Listing expired in backlog (estimated age 21.1d > 7d limit)."),
            "rec_unknown": ("expired", "Estimated age 8.0d exceeds 7d limit."),
        })
        now_utc = datetime.now(timezone.utc)
        with get_session(immediate=True) as s:
            for jid, days_ago in (("rec_valid", 5), ("rec_aged_out", 12), ("rec_unknown", 2)):
                row = s.query(JobQueueItem).filter(JobQueueItem.user_id == self.uid, JobQueueItem.job_id == jid).one()
                row.created_at = now_utc - timedelta(days=days_ago)

        with (
            patch("src.core.profile_repository.ProfileRepository.load", return_value={"preferences": {"target_locations": ["Pune"], "keywords": ["GenAI"]}}),
            patch("src.core.profile_repository.ProfileRepository.get_excluded_companies", return_value=[]),
            patch("src.core.search_preferences.keywords", return_value=["GenAI"]),
        ):
            rep = generate_historical_reconciliation_report(self.uid)
        self.assertEqual(rep["incorrectly_expired_within_30d_count"], 2)
        self.assertEqual(rep["currently_recoverable_within_30d_count"], 1)
        self.assertEqual(rep["aged_out_over_30d_count"], 1)
        self.assertEqual(rep["unknown_age_expired_count"], 1)
        self.assertEqual(rep["recovery_candidates"]["requeue_expired_within_30d"], 1)

    def test_27_phase244_2_quota_verify_url_auth_dedup_lease_and_shutdown(self):
        from src.api.main import QuotaVerifyRequest, verify_naukri_quota_api
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.core.db.store import claim_specific_job, load_portal_quota_state, set_portal_quota_blocked

        set_portal_quota_blocked(self.uid, "naukri", reason="daily_quota_expired", workflow="batch_apply", message="Blocked")

        # 1. Unauthorized -> 403
        r_unauth = asyncio.run(verify_naukri_quota_api(QuotaVerifyRequest(operator_authorized=False, probe_url="https://www.naukri.com/job-listings-genai-100000000401", allow_single_live_probe=True)))
        self.assertEqual(r_unauth.status_code, 403)
        self.assertTrue(load_portal_quota_state(self.uid, "naukri")["blocked"])

        # 2. Arbitrary / non-HTTPS / non-listing URLs -> 400
        for bad_url in (
            "",
            "http://www.naukri.com/job-listings-genai-100000000401",
            "https://evil.example.com/job-listings-genai-100000000401",
            "https://www.naukri.com/mnjuser/profile",
            "https://www.naukri.com/job-listings-no-id",
        ):
            r_bad = asyncio.run(verify_naukri_quota_api(QuotaVerifyRequest(operator_authorized=True, probe_url=bad_url, allow_single_live_probe=True)))
            self.assertEqual(r_bad.status_code, 400, f"Expected 400 for {bad_url}")

        # 3. Redirect off Naukri domain before Apply -> pre_submission failure
        class _RedirPage:
            url = "https://evil.example.com/phish"
            async def goto(self, *a, **kw): return None
            async def inner_text(self, sel): return "Login"
            async def screenshot(self, path=None): pass
            async def query_selector(self, sel): return None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        with (
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FakeFactory(_RedirPage())),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            r_redir = asyncio.run(eng.apply_to_job("https://www.naukri.com/job-listings-genai-100000000402", "Pune", dry_run=False))
        self.assertEqual(r_redir["error_type"], "redirect_mismatch")
        self.assertEqual(r_redir["attempt_state"], "pre_submission")

        # 4. Confirmed-live, uncertain, and actively leased target jobs -> 409
        upsert_application(self.uid, "100000000403", {"job_id": "100000000403", "status": "applied", "dry_run": False, "url": "https://www.naukri.com/job-listings-genai-100000000403"}, portal="naukri")
        upsert_application(self.uid, "100000000404", {"job_id": "100000000404", "status": "uncertain", "uncertain": True, "dry_run": False, "url": "https://www.naukri.com/job-listings-genai-100000000404"}, portal="naukri")
        enqueue_job(self.uid, "100000000405", dry_run=False, payload={"job_id": "100000000405", "url": "https://www.naukri.com/job-listings-genai-100000000405", "dry_run": False})
        claim_specific_job(self.uid, "100000000405", worker_id="other:1", lease_seconds=300, dry_run=False)
        for jid in ("100000000403", "100000000404", "100000000405"):
            r_dup = asyncio.run(verify_naukri_quota_api(QuotaVerifyRequest(operator_authorized=True, probe_url=f"https://www.naukri.com/job-listings-genai-{jid}", allow_single_live_probe=True)))
            self.assertEqual(r_dup.status_code, 409)

        # 5. Shutdown active -> 503
        mark_shutting_down()
        try:
            r_shut = asyncio.run(verify_naukri_quota_api(QuotaVerifyRequest(operator_authorized=True, probe_url="https://www.naukri.com/job-listings-genai-100000000406", allow_single_live_probe=True)))
            self.assertEqual(r_shut.status_code, 503)
        finally:
            reset_shutdown_flag()

    def test_28_phase244_2_quota_verify_concurrent_slot_and_ordinary_workflow_block(self):
        from src.api.main import QuotaVerifyRequest, _execute_retry_failed_jobs, verify_naukri_quota_api
        from src.automation.pending_questions_manager import PendingQuestionsManager
        from src.core.db.store import acquire_quota_verify_slot, release_quota_verify_slot, set_portal_quota_blocked

        set_portal_quota_blocked(self.uid, "naukri", reason="daily_quota_expired", workflow="batch_apply", message="Blocked")
        slot = acquire_quota_verify_slot(self.uid, "naukri")
        self.assertIsNotNone(slot)
        try:
            # Concurrent verification attempt -> 409 verify_in_progress
            r_conc = asyncio.run(verify_naukri_quota_api(QuotaVerifyRequest(operator_authorized=True, probe_url="https://www.naukri.com/job-listings-genai-100000000410", allow_single_live_probe=True)))
            self.assertEqual(r_conc.status_code, 409)

            # Ordinary workflows remain blocked while verification slot is active
            scraper = NaukriJobScraper(headless=True)
            self.assertEqual(asyncio.run(scraper.run_autonomous_apply_cycle(max_jobs_to_apply=5, max_age_days=30, dry_run=False))["status"], "quota_blocked")
            upsert_application(self.uid, "f_blk", {"job_id": "f_blk", "status": "failed", "dry_run": False, "url": "https://www.naukri.com/job-listings-genai-100000000411"}, portal="naukri")
            self.assertEqual(asyncio.run(_execute_retry_failed_jobs(dry_run=False))["status"], "quota_blocked")
            pm = PendingQuestionsManager()
            pm.add_pending_question("pq_blk", "AI", "Co", "https://www.naukri.com/job-listings-genai-100000000412", "Pune", "CTC?")
            self.assertEqual(asyncio.run(pm.resolve_and_reapply("pq_blk", "CTC?", "20", dry_run=False))["status"], "quota_blocked")
        finally:
            release_quota_verify_slot(self.uid, "naukri")

    def test_29_phase244_2_quota_verify_leased_persistence_and_stale_generation(self):
        from src.api.main import QuotaVerifyRequest, verify_naukri_quota_api
        from src.core.db.store import clear_portal_quota_blocked, load_portal_quota_state, set_portal_quota_blocked

        async def _passthrough_exec(coro_fn, *a, **kw):
            return await coro_fn(*a, **kw)

        # 1. Uncertain probe outcome persists 'uncertain' and retains quota_blocked=True
        set_portal_quota_blocked(self.uid, "naukri", reason="daily_quota_expired", workflow="batch_apply", message="Blocked")
        with (
            patch("src.api.main.safe_playwright_exec", side_effect=_passthrough_exec),
            patch("src.automation.naukri_apply_engine.NaukriAutoApplyEngine.apply_to_job", return_value={"status": "uncertain", "uncertain": True, "clicked_apply": True, "attempt_state": "submission_attempted", "path": "path_1_easy_apply", "message": "Unconfirmed"}),
        ):
            r_unc = asyncio.run(verify_naukri_quota_api(QuotaVerifyRequest(operator_authorized=True, probe_url="https://www.naukri.com/job-listings-genai-100000000420", allow_single_live_probe=True)))
        self.assertTrue(r_unc["quota_blocked"])
        self.assertEqual(load_applications(self.uid)["100000000420"]["status"], "uncertain")

        # 2. Stale probe (newer set_portal_quota_blocked bumped generation mid-flight) CANNOT clear quota
        q_before = set_portal_quota_blocked(self.uid, "naukri", reason="daily_quota_expired", workflow="batch_apply", message="Gen 1")
        q_newer = set_portal_quota_blocked(self.uid, "naukri", reason="daily_quota_expired", workflow="autopilot", message="Gen 2")
        self.assertFalse(clear_portal_quota_blocked(self.uid, "naukri", verified_by="stale", expected_generation=q_before["generation"], expected_blocked_at=q_before["blocked_at"]))
        self.assertTrue(load_portal_quota_state(self.uid, "naukri")["blocked"])

        # 3. Fresh confirmed applied outcome persists to ledger & clears matching generation
        with (
            patch("src.api.main.safe_playwright_exec", side_effect=_passthrough_exec),
            patch("src.automation.naukri_apply_engine.NaukriAutoApplyEngine.apply_to_job", return_value={"status": "applied", "clicked_apply": True, "attempt_state": "confirmed", "path": "path_1_easy_apply", "message": "Applied"}),
        ):
            r_ok = asyncio.run(verify_naukri_quota_api(QuotaVerifyRequest(operator_authorized=True, probe_url="https://www.naukri.com/job-listings-genai-100000000421", allow_single_live_probe=True)))
        self.assertEqual(r_ok["status"], "available")
        self.assertFalse(r_ok["quota_blocked"])
        self.assertFalse(load_portal_quota_state(self.uid, "naukri")["blocked"])
        self.assertEqual(load_applications(self.uid)["100000000421"]["status"], "applied")
        self.assertFalse(load_applications(self.uid)["100000000421"]["dry_run"])

    def test_30_phase244_3_quota_slot_restart_recovery_and_stale_owner(self):
        from src.api.main import QuotaVerifyRequest, _startup_phase2_recovery, verify_naukri_quota_api
        from src.core.db.store import (
            acquire_quota_verify_slot,
            load_portal_quota_state,
            mark_portal_quota_notified,
            recover_abandoned_quota_verify_slots,
            release_quota_verify_slot,
            set_portal_quota_blocked,
        )

        # 1. Active-worker protection: recover_abandoned_quota_verify_slots refuses to clear while worker runs
        q_init = set_portal_quota_blocked(self.uid, "naukri", reason="daily_quota_expired", workflow="batch_apply", message="Quota")
        mark_portal_quota_notified(self.uid, "naukri")
        slot1 = acquire_quota_verify_slot(self.uid, "naukri")
        self.assertIsNotNone(slot1)
        _, _, owner1 = slot1

        register_active_worker()
        try:
            self.assertEqual(recover_abandoned_quota_verify_slots(), 0)
            self.assertTrue(load_portal_quota_state(self.uid, "naukri")["verify_in_progress"])
        finally:
            unregister_active_worker()

        # 2. Startup recovery clears abandoned slot while preserving blocked/generation/blocked_at/notified
        with patch("src.core.db.store.list_active_cron_users", return_value=[]):
            asyncio.run(_startup_phase2_recovery())
        after = load_portal_quota_state(self.uid, "naukri")
        self.assertFalse(after["verify_in_progress"])
        self.assertTrue(after["blocked"])
        self.assertEqual(after["generation"], q_init["generation"])
        self.assertEqual(after["blocked_at"], q_init["blocked_at"])
        self.assertTrue(after["notified"])

        # 3. Slot reacquisition + stale-owner cleanup protection
        slot2 = acquire_quota_verify_slot(self.uid, "naukri")
        self.assertIsNotNone(slot2)
        _, _, owner2 = slot2
        self.assertNotEqual(owner1, owner2)
        self.assertFalse(release_quota_verify_slot(self.uid, "naukri", owner_id=owner1))
        self.assertTrue(load_portal_quota_state(self.uid, "naukri")["verify_in_progress"])
        self.assertTrue(release_quota_verify_slot(self.uid, "naukri", owner_id=owner2))
        self.assertFalse(load_portal_quota_state(self.uid, "naukri")["verify_in_progress"])

        # 4. Interrupted verification (CancelledError) keeps job uncertain, retains quota_blocked, releases slot
        async def _cancel_exec(coro_fn, *a, **kw):
            return await coro_fn(*a, **kw)

        with (
            patch("src.api.main.safe_playwright_exec", side_effect=_cancel_exec),
            patch("src.automation.naukri_apply_engine.NaukriAutoApplyEngine.apply_to_job", side_effect=asyncio.CancelledError()),
        ):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(verify_naukri_quota_api(QuotaVerifyRequest(operator_authorized=True, probe_url="https://www.naukri.com/job-listings-genai-100000000430", allow_single_live_probe=True)))
        self.assertTrue(load_portal_quota_state(self.uid, "naukri")["blocked"])
        self.assertFalse(load_portal_quota_state(self.uid, "naukri")["verify_in_progress"])
        self.assertEqual(load_applications(self.uid)["100000000430"]["status"], "uncertain")

    def test_31_phase244_4_retry_failed_status_mapping_and_job_info(self):
        from src.api.main import _execute_retry_failed_jobs
        from src.automation.submission_state import ATTEMPT_CONFIRMED, ATTEMPT_SUBMITTED_UNCONFIRMED, ATTEMPT_PRE_SUBMISSION, ATTEMPT_SUBMITTED_UNCONFIRMED

        # Seed prior failed/error records including 271126501129 (path_3_external_ats, retry_count=2)
        seeds = {
            "271126501129": {
                "job_id": "271126501129", "title": "Programmers", "company": "Solutions India Systems",
                "url": "https://www.naukri.com/job-listings-programmers-271126501129",
                "status": "failed", "path": "path_3_external_ats", "retry_count": 2, "dry_run": False,
            },
            "271126501130": {
                "job_id": "271126501130", "title": "DotNet Dev", "company": "Beta",
                "url": "https://www.naukri.com/job-listings-dotnet-271126501130",
                "status": "failed", "path": "unknown", "retry_count": 0, "dry_run": False,
            },
            "271126501131": {
                "job_id": "271126501131", "title": "C# Dev", "company": "Gamma",
                "url": "https://www.naukri.com/job-listings-csharp-271126501131",
                "status": "failed", "path": "unknown", "retry_count": 0, "dry_run": False,
            },
            "271126501132": {
                "job_id": "271126501132", "title": "API Dev", "company": "Delta",
                "url": "https://www.naukri.com/job-listings-api-271126501132",
                "status": "failed", "path": "unknown", "retry_count": 0, "dry_run": False,
            },
            "271126501133": {
                "job_id": "271126501133", "title": "Backend Dev", "company": "Epsilon",
                "url": "https://www.naukri.com/job-listings-backend-271126501133",
                "status": "failed", "path": "unknown", "retry_count": 0, "dry_run": False,
            },
            "271126501134": {
                "job_id": "271126501134", "title": "Unknown Unconf Dev", "company": "Zeta",
                "url": "https://www.naukri.com/job-listings-zeta-271126501134",
                "status": "failed", "path": "unknown", "retry_count": 0, "dry_run": False,
            },
        }
        for jid, entry in seeds.items():
            upsert_application(self.uid, jid, entry, portal="naukri")

        seen_job_infos = {}

        async def _mock_apply(job_url, location="", dry_run=False, job_info=None, **kw):
            jid = job_url.rsplit("-", 1)[-1]
            seen_job_infos[jid] = job_info
            if jid == "271126501129":
                return {"status": "expired", "path": "listing_expired", "attempt_state": ATTEMPT_PRE_SUBMISSION, "message": "Job listing is expired or closed on Naukri."}
            if jid == "271126501130":
                return {"status": "mystery_unhandled", "path": "unknown", "attempt_state": ATTEMPT_PRE_SUBMISSION, "message": "Unexpected state"}
            if jid == "271126501131":
                return {"status": "applied", "path": "path_1_easy_apply", "attempt_state": ATTEMPT_PRE_SUBMISSION, "message": "Missing confirmation"}
            if jid == "271126501132":
                return {"status": "applied", "path": "already_applied", "attempt_state": ATTEMPT_PRE_SUBMISSION, "message": "Already applied"}
            if jid == "271126501134":
                return {"status": "unrecognized_state", "path": "unknown", "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED, "message": "Ambiguous unknown"}
            return {"status": "applied", "path": "path_1_easy_apply", "attempt_state": ATTEMPT_CONFIRMED, "message": "Confirmed"}

        with (
            patch("src.automation.naukri_apply_engine.NaukriAutoApplyEngine.apply_to_job", side_effect=_mock_apply),
            patch("src.api.main.asyncio.sleep", return_value=None),
        ):
            asyncio.run(_execute_retry_failed_jobs(dry_run=False))

        apps = load_applications(self.uid)
        self.assertEqual(apps["271126501129"]["status"], "expired")
        self.assertEqual(apps["271126501129"]["path"], "listing_expired")
        self.assertEqual(apps["271126501130"]["status"], "failed")
        self.assertEqual(apps["271126501131"]["status"], "uncertain")
        self.assertEqual(apps["271126501132"]["status"], "applied")
        self.assertEqual(apps["271126501132"]["path"], "already_applied")
        self.assertEqual(apps["271126501133"]["status"], "applied")
        self.assertEqual(apps["271126501133"]["path"], "path_1_easy_apply")
        self.assertEqual(apps["271126501134"]["status"], "uncertain")
        self.assertTrue(apps["271126501134"]["uncertain"])
        for jid in seeds:
            self.assertIsNotNone(seen_job_infos.get(jid))
            self.assertEqual(seen_job_infos[jid]["job_id"], jid)

    def test_32_phase244_4_retry_failed_shutdown_guards_and_uncertain_safety(self):
        from src.api.main import _execute_retry_failed_jobs
        from src.automation.submission_state import ATTEMPT_SUBMITTED_UNCONFIRMED
        from src.core.locks import mark_shutting_down, reset_shutdown_flag

        upsert_application(self.uid, "100000000501", {
            "job_id": "100000000501", "title": "J1", "company": "C1",
            "url": "https://www.naukri.com/job-listings-j1-100000000501",
            "status": "failed", "path": "unknown", "retry_count": 0, "dry_run": False,
        }, portal="naukri")
        upsert_application(self.uid, "100000000502", {
            "job_id": "100000000502", "title": "J2", "company": "C2",
            "url": "https://www.naukri.com/job-listings-j2-100000000502",
            "status": "failed", "path": "unknown", "retry_count": 0, "dry_run": False,
        }, portal="naukri")

        called_urls = []

        async def _mock_apply(job_url, **kw):
            called_urls.append(job_url)
            mark_shutting_down()
            return {"status": "uncertain", "uncertain": True, "path": "error", "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED, "message": "Browser closed mid-click"}

        try:
            with patch("src.automation.naukri_apply_engine.NaukriAutoApplyEngine.apply_to_job", side_effect=_mock_apply):
                asyncio.run(_execute_retry_failed_jobs(dry_run=False))
        finally:
            reset_shutdown_flag()

        self.assertEqual(len(called_urls), 1)
        apps = load_applications(self.uid)
        self.assertEqual(apps["100000000501"]["status"], "uncertain")
        self.assertEqual(apps["100000000502"]["status"], "failed")

    def test_33_phase244_4_path2_text_input_drawer_detection_and_search_exclusion(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine

        class _El:
            def __init__(self, visible=True):
                self._v = visible
            async def is_visible(self): return self._v

        class _Drawer:
            def __init__(self, has_text_input=True):
                self._ti = has_text_input
            async def is_visible(self): return True
            async def query_selector(self, sel):
                if self._ti and sel in ("input[type='text']", ".botMsg", "div[class*='botMsg']"):
                    return _El(True)
                return None

        class _Page:
            def __init__(self, has_drawer):
                self._has_drawer = has_drawer
            async def query_selector(self, sel):
                if self._has_drawer and sel == ".chatbot_Drawer":
                    return _Drawer(True)
                return None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        self.assertTrue(asyncio.run(eng._detect_in_app_questionnaire(_Page(has_drawer=True))))
        # Search/login inputs outside an active drawer must never trigger Path 2
        self.assertFalse(asyncio.run(eng._detect_in_app_questionnaire(_Page(has_drawer=False))))

    def test_34_phase244_4_path2_save_control_and_step_advancement_stop(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.submission_state import ATTEMPT_PRE_SUBMISSION

        wrapper_clicks = []
        button_clicks = []

        class _Chip:
            def __init__(self, txt):
                self._t = txt
            async def is_visible(self): return True
            async def inner_text(self): return self._t
            async def click(self, force=False): return None

        class _Btn:
            def __init__(self, log_list, disabled=False):
                self._log = log_list
                self._disabled = disabled
            async def is_visible(self): return True
            async def is_disabled(self): return self._disabled
            async def click(self, force=False): self._log.append("clicked")

        class _StallScope:
            def __init__(self, btn_disabled=False):
                self._btn_disabled = btn_disabled
            async def is_visible(self): return True
            async def query_selector_all(self, sel):
                if "radio" in sel or "chips" in sel:
                    return [_Chip("Yes"), _Chip("No")]
                return []
            async def query_selector(self, sel):
                if sel == "div:has-text('Save')":
                    return _Btn(wrapper_clicks)
                if sel == "button:has-text('Save')":
                    return _Btn(button_clicks, disabled=self._btn_disabled)
                return None

        class _StallPage:
            url = "https://www.naukri.com/job-listings-test-100000000601"
            def __init__(self, btn_disabled=False):
                self._scope = _StallScope(btn_disabled=btn_disabled)
            async def query_selector(self, sel):
                if sel == ".chatbot_Drawer":
                    return self._scope
                return None
            async def query_selector_all(self, sel): return []
            async def screenshot(self, path=None): return None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        prompt = "Are you currently residing in Bengaluru or willing to relocate to Bengaluru?"
        with (
            patch.object(eng, "_check_easy_apply_success", return_value=False),
            patch.object(eng, "_get_current_question_text", return_value=prompt),
            patch.object(eng.profile_repo, "get_answer_details", return_value={"is_known": True, "answer": "Yes"}),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            res = asyncio.run(eng._execute_path_2_questionnaire(_StallPage(btn_disabled=False), is_dubai=False, dry_run=False, timestamp="t34"))
            res_dis = asyncio.run(eng._execute_path_2_questionnaire(_StallPage(btn_disabled=True), is_dubai=False, dry_run=False, timestamp="t34b"))

        self.assertEqual(wrapper_clicks, [])
        self.assertGreaterEqual(len(button_clicks), 1)
        self.assertLessEqual(len(button_clicks), 2)
        self.assertEqual(len(res["questions_answered"]), 1)
        self.assertEqual(res_dis["status"], "failed")
        self.assertEqual(res_dis["attempt_state"], ATTEMPT_PRE_SUBMISSION)

    def test_35_phase244_4_pro_upsell_confirmation_banner_and_guards(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine

        class _El:
            def __init__(self, txt): self._t = txt
            async def is_visible(self): return True
            async def inner_text(self): return self._t

        class _Pg:
            def __init__(self, url, txt):
                self.url = url
                self._txt = txt
            async def query_selector(self, sel):
                return _El(self._txt) if sel == ".apply-message" else None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        job_info = {"job_id": "081226036237", "title": "Dot Net Developer (Location: Mumbai)", "company": "Worldline"}
        url = "https://www.naukri.com/job-listings-dot-net-developer-location-mumbai-worldline-081226036237"
        pro_card_txt = (
            'Applied to "Dot Net Developer (Location: Mumbai)"\n'
            "Power up your applies with Pro | What you will get | Hidden job invitations | "
            "AI-enhanced profile, +6 more | Become a Pro 25% Off"
        )
        self.assertGreater(len(pro_card_txt), 160)
        self.assertTrue(asyncio.run(eng._check_easy_apply_success(_Pg(url, pro_card_txt), job_info=job_info)))
        self.assertFalse(asyncio.run(eng._check_easy_apply_success(_Pg(url, pro_card_txt.replace("Dot Net Developer (Location: Mumbai)", "Java Architect")), job_info=job_info)))
        self.assertFalse(asyncio.run(eng._check_easy_apply_success(_Pg(url, 'Not applied to "Dot Net Developer (Location: Mumbai)"\nPower up your applies with Pro'), job_info=job_info)))

    def test_36_phase244_4_experience_filter_years_of_experience_and_zero(self):
        from src.automation.naukri_scraper import NaukriJobScraper

        prof_2y = {"personal": {"years_of_experience": 2}, "experience": {}, "preferences": {"target_locations": ["Pune"]}}
        prof_0y = {"personal": {"years_of_experience": 0}, "experience": {}, "preferences": {"target_locations": ["Pune"]}}

        self.assertFalse(NaukriJobScraper._is_job_relevant("Pune", "5-10 Yrs", prof_2y)[0])
        self.assertFalse(NaukriJobScraper._is_job_relevant("Pune", "9-14 Yrs", prof_2y)[0])
        self.assertTrue(NaukriJobScraper._is_job_relevant("Pune", "1-3 Yrs", prof_2y)[0])
        self.assertFalse(NaukriJobScraper._is_job_relevant("Pune", "3-5 Yrs", prof_0y)[0])
        self.assertTrue(NaukriJobScraper._is_job_relevant("Pune", "0-2 Yrs", prof_0y)[0])

    def test_37_phase244_4_batch_apply_target_location_and_backlog_preservation(self):
        from src.automation.naukri_scraper import NaukriJobScraper

        # Queue a Mumbai job before running Batch Apply with target_location="Pune"
        enqueue_job(self.uid, "8888888881", dry_run=False, payload={
            "job_id": "8888888881", "title": ".NET Developer", "company": "MumbaiCorp",
            "url": "https://www.naukri.com/job-listings-net-mumbai-8888888881",
            "location": "Mumbai", "experience": "1-3 Yrs", "age_days": 0, "dry_run": False,
        })

        captured_loc = []

        async def _fake_scrape(self_s, **kw):
            captured_loc.append(kw.get("target_location"))
            return []

        scraper = NaukriJobScraper(headless=True)
        with (
            patch.object(NaukriJobScraper, "scrape_recent_jobs", autospec=True, side_effect=_fake_scrape),
            patch("src.automation.naukri_scraper.user_keywords", return_value=[".NET Developer"]),
            patch("src.core.profile_repository.ProfileRepository.load", return_value={
                "personal": {"years_of_experience": 2},
                "preferences": {"target_locations": ["Pune", "Mumbai", "Bangalore"], "keywords": [".NET Developer"]},
                "excluded_companies": [],
            }),
        ):
            asyncio.run(scraper.run_autonomous_apply_cycle(
                max_jobs_to_apply=5, max_age_days=30, dry_run=False, target_location="Pune", source_workflow="batch_apply"
            ))

        self.assertEqual(captured_loc, ["Pune"])
        # Mumbai job must remain queued for Autopilot, never expired or deferred by Pune Batch Apply
        self.assertEqual(get_queue_summary(self.uid)["queued"], 1)

    def test_38_phase244_4_reject_misrouted_external_urls(self):
        from src.api.main import _execute_retry_failed_jobs
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.submission_state import ATTEMPT_PRE_SUBMISSION

        ext_url = "https://jobs.blobstation.com/?current_job_designation=Software-Developer-(.NET-Core)"
        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        with patch("src.automation.naukri_apply_engine.BrowserFactory") as mock_bf:
            res = asyncio.run(eng.apply_to_job(ext_url, location="Pune", dry_run=False))
        mock_bf.assert_not_called()
        self.assertEqual(res["status"], "failed")
        self.assertEqual(res["path"], "external_unverified")
        self.assertEqual(res["attempt_state"], ATTEMPT_PRE_SUBMISSION)

        upsert_application(self.uid, "3200170576761904989", {
            "job_id": "3200170576761904989", "title": "GenAI Dev", "company": "Blob",
            "url": ext_url, "status": "failed", "path": "unknown", "retry_count": 0, "dry_run": False,
        }, portal="naukri")
        with patch("src.automation.naukri_apply_engine.BrowserFactory") as mock_bf2:
            retry_res = asyncio.run(_execute_retry_failed_jobs(dry_run=False))
        mock_bf2.assert_not_called()
        self.assertEqual(retry_res["jobs_retried"][0]["path"], "external_unverified")
        self.assertEqual(retry_res["jobs_retried"][0]["status"], "failed")

    def test_39_phase244_5_outcome_integrity_and_needs_user_answer_persistence(self):
        from src.automation.apply_cycle_helper import execute_leased_apply_cycle
        from src.automation.pending_questions_manager import PendingQuestionsManager
        from src.automation.submission_state import ATTEMPT_PRE_SUBMISSION, classify_outcome
        from src.core.db.store import load_pending_questions, requeue_deferred_jobs

        # 1. Unknown/unconfirmed Live outcomes never default to applied
        self.assertEqual(classify_outcome({"status": "mystery_x", "attempt_state": ATTEMPT_PRE_SUBMISSION}, dry_run=False)[0], "failed")
        self.assertEqual(classify_outcome({"status": "applied", "attempt_state": ATTEMPT_PRE_SUBMISSION}, dry_run=False)[0], "uncertain")
        self.assertEqual(classify_outcome({"status": "needs_user_answer", "attempt_state": ATTEMPT_PRE_SUBMISSION}, dry_run=False)[:2], ("needs_user_answer", "deferred"))

        # 2. Reproduce Dec 9 job 251126026846 (needs_user_answer) through execute_leased_apply_cycle
        jid = "251126026846"
        job_payload = {
            "job_id": jid, "title": ".NET Software Developer", "company": "Vy Systems",
            "url": f"https://www.naukri.com/job-listings-net-software-developer-vy-systems-pune-{jid}",
            "location": "Pune, Hyderabad, Bengaluru", "age_days": 7, "dry_run": False,
        }
        enqueue_job(self.uid, jid, dry_run=False, payload=job_payload)
        mgr = PendingQuestionsManager()

        async def _paused_apply(job):
            mgr.add_pending_question(
                job_id=jid, title=job["title"], company=job["company"], url=job["url"],
                location="Pune", question="Please select city", choices=["Hyderabad", "Bengaluru", "Pune"],
            )
            return {
                "path": "path_2_in_app_questionnaire",
                "status": "needs_user_answer",
                "attempt_state": ATTEMPT_PRE_SUBMISSION,
                "clicked_apply": False,
                "message": "Paused: Question 'Please select city' requires your answer. Prompted in Dashboard.",
            }

        ledger = load_applications(self.uid)
        _, updated = asyncio.run(
            execute_leased_apply_cycle(
                apply_queue=[job_payload],
                ledger=ledger,
                portal="naukri",
                source_workflow="batch_apply",
                dry_run=False,
                excluded_companies=[],
                apply_fn=_paused_apply,
                record_fn=lambda k, v: {**ledger, k: v},
                delay_seconds=0,
            )
        )
        self.assertEqual(updated[jid]["status"], "needs_user_answer")
        self.assertEqual(get_queue_summary(self.uid).get("deferred", 0), 1)
        self.assertEqual(get_queue_summary(self.uid).get("completed", 0), 0)
        self.assertIn(jid, load_pending_questions(self.uid))
        self.assertIn(jid, mgr.load_pending())
        # Pending-question deferred job must NOT be automatically reclaimed by requeue_deferred_jobs
        self.assertEqual(requeue_deferred_jobs(self.uid, dry_run=False), 0)
        self.assertEqual(get_queue_summary(self.uid).get("deferred", 0), 1)

    def test_40_phase244_5_vy_systems_company_identity_and_sanitized_diag(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.core.db.store import load_pending_questions

        class _CbEl:
            def __init__(self, lbl): self._lbl = lbl
            async def is_visible(self): return True
            async def is_checked(self): return False
            async def evaluate(self, js): return self._lbl

        class _DrawerScope:
            async def is_visible(self): return True
            async def query_selector_all(self, sel):
                if "checkbox" in sel:
                    return [_CbEl("Hyderabad"), _CbEl("Bengaluru"), _CbEl("Pune")]
                return []
            async def query_selector(self, sel): return None

        class _Btn:
            async def is_visible(self): return True
            async def scroll_into_view_if_needed(self): return None
            async def click(self, force=False): return None

        class _TextEl:
            def __init__(self, t): self._t = t
            async def is_visible(self): return True
            async def inner_text(self): return self._t

        class _FakeFactory:
            def __init__(self, *a, **kw): pass
            async def init_session(self):
                class _Pg:
                    url = "https://www.naukri.com/job-listings-net-software-developer-vy-systems-251126026846"
                    async def goto(self, *a, **k): return None
                    async def screenshot(self, path=None): return None
                    async def inner_text(self, sel): return "Applied to .NET Developer user@example.com"
                    async def query_selector_all(self, sel): return []
                    async def query_selector(self, sel):
                        if ".comp-info a" in sel: return _TextEl("LeadSquared")
                        if ".chatbot_Drawer" in sel: return _DrawerScope()
                        return None
                return object(), _Pg()
            async def close(self): return None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        with (
            patch("src.automation.naukri_apply_engine.BrowserFactory", _FakeFactory),
            patch("src.automation.naukri_scraper.NaukriJobScraper.check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_check_already_applied", return_value=False),
            patch.object(eng, "_is_external_apply_button", return_value=False),
            patch.object(eng, "_locate_apply_button", return_value=_Btn()),
            patch.object(eng, "_detect_daily_quota_limit", return_value=None),
            patch.object(eng, "_check_easy_apply_success", return_value=False),
            patch.object(eng, "_detect_in_app_questionnaire", side_effect=[True]),
            patch.object(eng, "_get_current_question_text", return_value="Select relocation city?"),
            patch.object(eng.profile_repo, "get_answer_details", return_value={"is_known": False, "answer": None}),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            res = asyncio.run(eng.apply_to_job(
                "https://www.naukri.com/job-listings-net-software-developer-vy-systems-251126026846",
                location="Pune",
                dry_run=False,
                job_info={"job_id": "251126026846", "title": ".NET Software Developer", "company": "Vy Systems"},
            ))
        self.assertEqual(res["status"], "needs_user_answer")
        self.assertEqual(res["choices"], ["Hyderabad", "Bengaluru", "Pune"])
        pq = load_pending_questions(self.uid)["251126026846"]
        self.assertEqual(pq["company"], "Vy Systems")
        self.assertEqual(pq["choices"], ["Hyderabad", "Bengaluru", "Pune"])

    def test_41_phase244_5_path2_contenteditable_and_checkbox_selection(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.submission_state import ATTEMPT_CONFIRMED, ATTEMPT_SUBMITTED_UNCONFIRMED

        checked = []

        class _Cb:
            def __init__(self, lbl):
                self._lbl = lbl
                self._c = False
            async def is_visible(self): return True
            async def is_checked(self): return self._c
            async def check(self):
                self._c = True
                checked.append(self._lbl)
            async def evaluate(self, js): return self._lbl

        class _CEInput:
            async def fill(self, v): raise RuntimeError("not an input")
            async def click(self, force=False): return None
            async def dispatch_event(self, ev): return None

        step_idx = {"n": 0}

        class _SaveBtn:
            async def is_visible(self): return True
            async def is_disabled(self): return False
            async def click(self, force=False):
                step_idx["n"] += 1

        class _Scope:
            async def is_visible(self): return True
            async def query_selector_all(self, sel):
                if "checkbox" in sel and step_idx["n"] == 1:
                    return [_Cb("Hyderabad"), _Cb("Pune")]
                return []
            async def query_selector(self, sel):
                if "contenteditable" in sel and step_idx["n"] == 0:
                    return _CEInput()
                if "button:has-text('Save')" in sel:
                    return _SaveBtn()
                return None

        class _KB:
            def __init__(self): self.typed = []
            async def type(self, txt): self.typed.append(txt)

        kb = _KB()

        class _Pg:
            url = "https://www.naukri.com/job-listings-test-100000000950"
            keyboard = kb
            async def query_selector(self, sel): return _Scope() if sel == ".chatbot_Drawer" else None
            async def query_selector_all(self, sel): return []

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        prompts = ["Years in .Net/.net core?", "Select city?"]
        answers = [{"is_known": True, "answer": "2"}, {"is_known": True, "answer": "Pune"}]

        def _next_prompt(*a, **k):
            return prompts[min(step_idx["n"], 1)]

        def _next_ans(*a, **k):
            return answers[min(step_idx["n"], 1)]

        succ = iter([False, False, True])
        with (
            patch.object(eng, "_check_easy_apply_success", side_effect=lambda *a, **k: next(succ, True)),
            patch.object(eng, "_get_current_question_text", side_effect=_next_prompt),
            patch.object(eng.profile_repo, "get_answer_details", side_effect=_next_ans),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            res = asyncio.run(eng._execute_path_2_questionnaire(_Pg(), is_dubai=False, dry_run=False, timestamp="t41"))

        self.assertEqual(res["status"], "applied")
        self.assertEqual(res["attempt_state"], ATTEMPT_CONFIRMED)
        self.assertEqual(kb.typed, ["2"])
        self.assertEqual(checked, ["Pune"])

    def test_42_phase244_5_hybrid_location_filter_and_remote_preferences(self):
        from src.automation.naukri_scraper import NaukriJobScraper

        prof_no_remote = {"personal": {"years_of_experience": 2}, "preferences": {"target_locations": ["Pune", "Mumbai"]}}
        prof_with_remote = {"personal": {"years_of_experience": 2}, "preferences": {"target_locations": ["Pune", "Remote"]}}

        # Explicit Pune must reject Hybrid - Bengaluru / Hyderabad unless Pune is listed
        self.assertFalse(NaukriJobScraper._is_job_relevant("Hybrid - Bengaluru", "2-5 Yrs", prof_no_remote, target_location="Pune")[0])
        self.assertFalse(NaukriJobScraper._is_job_relevant("Hybrid - Hyderabad, Bengaluru, Gurugram", "2-5 Yrs", prof_with_remote, target_location="Pune")[0])
        self.assertTrue(NaukriJobScraper._is_job_relevant("Hybrid - Pune, Bengaluru", "2-5 Yrs", prof_no_remote, target_location="Pune")[0])
        # Remote follows explicit preferences
        self.assertFalse(NaukriJobScraper._is_job_relevant("Remote", "2-5 Yrs", prof_no_remote, target_location="Pune")[0])
        self.assertTrue(NaukriJobScraper._is_job_relevant("Remote", "2-5 Yrs", prof_with_remote, target_location="Pune")[0])

        # Out-of-scope Hybrid - Bengaluru stays queued for Autopilot when Pune Batch Apply runs
        enqueue_job(self.uid, "9900000011", dry_run=False, payload={
            "job_id": "9900000011", "title": ".NET Developer", "company": "HybridBeng",
            "url": "https://www.naukri.com/job-listings-net-9900000011",
            "location": "Hybrid - Bengaluru", "experience": "2-5 Yrs", "age_days": 0, "dry_run": False,
        })
        scraper = NaukriJobScraper(headless=True)
        with (
            patch.object(NaukriJobScraper, "scrape_recent_jobs", autospec=True, return_value=[]),
            patch("src.core.profile_repository.ProfileRepository.load", return_value={
                "personal": {"years_of_experience": 2},
                "preferences": {"target_locations": ["Pune", "Bengaluru"], "keywords": [".NET Developer"]},
                "excluded_companies": [],
            }),
        ):
            asyncio.run(scraper.run_autonomous_apply_cycle(max_jobs_to_apply=5, dry_run=False, target_location="Pune", source_workflow="batch_apply"))
        self.assertEqual(get_queue_summary(self.uid)["queued"], 1)

    def test_43_phase244_5_batch_limit_one_api_enforcement(self):
        from fastapi.testclient import TestClient
        from src.api.main import app, _execute_scrape_and_apply
        from src.automation.naukri_scraper import NaukriJobScraper
        from config.settings import settings

        html_text = (Path(settings.BASE_DIR) / "src" / "api" / "templates" / "index.html").read_text(encoding="utf-8")
        self.assertIn('<option value="1">Apply to Top 1 Job</option>', html_text)

        seen_limits = []

        async def _fake_cycle(self_s, max_jobs_to_apply=100, **kw):
            seen_limits.append(max_jobs_to_apply)
            return {"jobs_scraped": 0, "already_applied_skipped": 0, "excluded_companies_skipped": 0, "jobs_targeted": max_jobs_to_apply, "applications_executed": []}

        with patch.object(NaukriJobScraper, "run_autonomous_apply_cycle", autospec=True, side_effect=_fake_cycle):
            res = asyncio.run(_execute_scrape_and_apply(limit=1, max_age=30, location="Pune", dry_run=True, portals=["naukri"]))
        self.assertEqual(seen_limits, [1])
        self.assertEqual(res["jobs_targeted"], 1)

    def _authed_client(self):
        import uuid as _uuid
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.core.accounts import COOKIE, identify

        client = TestClient(app)
        email = f"p2446-{_uuid.uuid4().hex[:8]}@example.test"
        resp = client.post("/api/auth/register", json={"name": "P2446 User", "email": email, "password": "Password123!"})
        self.assertEqual(resp.status_code, 200)
        uid = identify(client.cookies.get(COOKIE))["id"]
        return client, uid

    @staticmethod
    async def _fake_playwright_exec(fn, *a, **kw):
        return await fn(*a, **kw)

    def test_44_phase244_6_manual_apply_quota_preblock_and_postclick_quota_block(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.submission_state import ATTEMPT_SUBMITTED_UNCONFIRMED
        from src.core.db.store import (
            clear_portal_quota_blocked,
            get_queue_summary,
            load_applications,
            load_portal_quota_state,
            set_portal_quota_blocked,
        )

        client, uid = self._authed_client()
        url = "https://www.naukri.com/job-listings-genai-engineer-9900000044"

        set_portal_quota_blocked(uid, "naukri", reason="daily_quota_expired", message="Quota exhausted earlier")
        with patch.object(NaukriAutoApplyEngine, "apply_to_job") as m_apply:
            resp = client.post("/api/naukri/auto-apply", json={"job_url": url, "location": "Pune", "dry_run": False})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["status"], "quota_blocked")
        m_apply.assert_not_called()

        clear_portal_quota_blocked(uid, "naukri")

        async def _post_click_quota(*a, **k):
            return {
                "job_url": url,
                "status": "quota_blocked",
                "path": "quota_blocked",
                "quota_blocked": True,
                "error_type": "daily_quota_expired",
                "clicked_apply": True,
                "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED,
                "message": "Naukri daily application quota has expired after click.",
            }

        with (
            patch.object(NaukriAutoApplyEngine, "apply_to_job", side_effect=_post_click_quota),
            patch("src.api.main.safe_playwright_exec", side_effect=self._fake_playwright_exec),
        ):
            resp2 = client.post("/api/naukri/auto-apply", json={"job_url": url, "location": "Pune", "dry_run": False})
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.json()["status"], "quota_blocked")
        self.assertTrue(load_portal_quota_state(uid, "naukri")["blocked"])
        apps = load_applications(uid, portal="naukri")
        self.assertEqual(apps["9900000044"]["status"], "uncertain")
        self.assertEqual(get_queue_summary(uid)["uncertain"], 1)

        with patch.object(NaukriAutoApplyEngine, "apply_to_job") as m_apply_after:
            resp3 = client.post("/api/naukri/auto-apply", json={"job_url": url, "location": "Pune", "dry_run": False})
        self.assertEqual(resp3.status_code, 409)
        self.assertEqual(resp3.json()["status"], "quota_blocked")
        m_apply_after.assert_not_called()

    def test_45_phase244_6_manual_apply_durable_persistence_and_pending_questions(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.submission_state import ATTEMPT_CONFIRMED, ATTEMPT_SUBMITTED_UNCONFIRMED, ATTEMPT_PRE_SUBMISSION
        from src.core.db.store import list_queue_items, load_applications, load_pending_questions, upsert_pending_question

        client, uid = self._authed_client()
        url1 = "https://www.naukri.com/job-listings-ai-role-9900000045"
        from config.settings import settings

        async def _confirmed(*a, **k):
            proof_file = settings.SCREENSHOTS_DIR / "proof_45.png"
            proof_file.parent.mkdir(parents=True, exist_ok=True)
            proof_file.write_bytes(b"png")
            return {
                "job_url": url1,
                "status": "applied",
                "path": "path_1_easy_apply",
                "clicked_apply": True,
                "attempt_state": ATTEMPT_CONFIRMED,
                "proof_screenshot": str(proof_file),
                "message": "Confirmed live submission.",
            }

        with (
            patch.object(NaukriAutoApplyEngine, "apply_to_job", side_effect=_confirmed),
            patch("src.api.main.safe_playwright_exec", side_effect=self._fake_playwright_exec),
        ):
            r1 = client.post("/api/naukri/auto-apply", json={"job_url": url1, "location": "Pune", "dry_run": False})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json()["status"], "applied")
        self.assertEqual(r1.json()["proof_screenshot"], "/screenshots/proof_45.png")
        apps = load_applications(uid, portal="naukri")
        self.assertEqual(apps["9900000045"]["status"], "applied")
        self.assertEqual(apps["9900000045"]["attempt_state"], ATTEMPT_CONFIRMED)
        q_items = {q["job_id"]: q for q in list_queue_items(uid)}
        self.assertEqual(q_items["9900000045"]["status"], "completed")
        import os as _os
        ledger_files = [p for p in Path(_os.environ["JOB_HUNT_STORAGE_ROOT"]).rglob("applied_jobs.json") if uid in str(p)]
        self.assertTrue(ledger_files)
        ledger_json = json.loads(ledger_files[0].read_text(encoding="utf-8"))
        self.assertEqual(ledger_json["9900000045"]["status"], "applied")

        with patch.object(NaukriAutoApplyEngine, "apply_to_job") as m_dup:
            r_dup = client.post("/api/naukri/auto-apply", json={"job_url": url1, "location": "Pune", "dry_run": False})
        self.assertEqual(r_dup.status_code, 409)
        m_dup.assert_not_called()

        url2 = "https://www.naukri.com/job-listings-ai-role-9900000046"

        async def _needs_answer(*a, **k):
            upsert_pending_question(
                uid, "9900000046",
                {"portal": "naukri", "company": "AcmeAI", "title": "AI Dev", "job_url": url2, "question_text": "Notice period in days?", "field_type": "text"},
            )
            return {
                "job_url": url2,
                "status": "needs_user_answer",
                "path": "path_2_chatbot",
                "clicked_apply": True,
                "attempt_state": ATTEMPT_PRE_SUBMISSION,
                "pending_question": "Notice period in days?",
                "message": "Paused awaiting user answer.",
            }

        with (
            patch.object(NaukriAutoApplyEngine, "apply_to_job", side_effect=_needs_answer),
            patch("src.api.main.safe_playwright_exec", side_effect=self._fake_playwright_exec),
        ):
            r2 = client.post("/api/naukri/auto-apply", json={"job_url": url2, "location": "Pune", "dry_run": False})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["status"], "needs_user_answer")
        apps2 = load_applications(uid, portal="naukri")
        self.assertEqual(apps2["9900000046"]["status"], "needs_user_answer")
        self.assertIn("9900000046", load_pending_questions(uid))
        r2_dup = client.post("/api/naukri/auto-apply", json={"job_url": url2, "location": "Pune", "dry_run": False})
        self.assertEqual(r2_dup.status_code, 409)

    def test_46_phase244_6_manual_apply_uncertain_protection_and_shutdown(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.submission_state import ATTEMPT_SUBMITTED_UNCONFIRMED
        from src.core.db.store import load_applications

        client, uid = self._authed_client()
        url = "https://www.naukri.com/job-listings-ai-role-9900000047"

        with patch("src.core.locks.is_shutting_down", return_value=True):
            r_sd = client.post("/api/naukri/auto-apply", json={"job_url": url, "location": "Pune", "dry_run": False})
        self.assertEqual(r_sd.status_code, 503)
        self.assertEqual(r_sd.json()["status"], "shutdown")

        async def _uncertain(*a, **k):
            return {
                "job_url": url,
                "status": "uncertain",
                "uncertain": True,
                "path": "path_1_easy_apply_unconfirmed",
                "clicked_apply": True,
                "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED,
                "message": "Clicked Apply without confirmation.",
            }

        with (
            patch.object(NaukriAutoApplyEngine, "apply_to_job", side_effect=_uncertain),
            patch("src.api.main.safe_playwright_exec", side_effect=self._fake_playwright_exec),
        ):
            r1 = client.post("/api/naukri/auto-apply", json={"job_url": url, "location": "Pune", "dry_run": False})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(load_applications(uid, portal="naukri")["9900000047"]["status"], "uncertain")

        with patch.object(NaukriAutoApplyEngine, "apply_to_job") as m_unc:
            r2 = client.post("/api/naukri/auto-apply", json={"job_url": url, "location": "Pune", "dry_run": False})
        self.assertEqual(r2.status_code, 409)
        self.assertEqual(r2.json()["status"], "uncertain")
        m_unc.assert_not_called()

    def test_47_phase244_6_manual_apply_url_and_identity_validation(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.naukri_scraper import NaukriJobScraper

        client, _ = self._authed_client()
        for bad_url in (
            "https://evil.example.com/job-listings-role-123456",
            "https://www.naukri.com/mnjuser/profile",
        ):
            r = client.post("/api/naukri/auto-apply", json={"job_url": bad_url, "location": "Pune", "dry_run": True})
            self.assertEqual(r.status_code, 400)
            self.assertEqual(r.json()["error_type"], "invalid_naukri_url")

        class _El:
            def __init__(self, txt): self._txt = txt
            async def is_visible(self): return True
            async def inner_text(self): return self._txt

        class _Pg:
            url = "https://www.naukri.com/job-listings-java-dev-9900000048"
            async def goto(self, *a, **k): return None
            async def inner_text(self, sel): return "Java Developer Apply"
            async def query_selector(self, sel):
                if "comp-name" in sel: return _El("Acme Corp")
                if "jd-header-title" in sel: return _El("Java Developer")
                if "jhc__loc" in sel: return _El("Bengaluru")
                return None
            async def query_selector_all(self, sel): return []

        class _FakeFactory:
            def __init__(self, *a, **k): pass
            async def init_session(self): return None, _Pg()
            async def close(self): return None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=True)
        with (
            patch("src.automation.naukri_apply_engine.BrowserFactory", _FakeFactory),
            patch.object(NaukriJobScraper, "check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_detect_daily_quota_limit", return_value=None),
            patch("src.core.profile_repository.ProfileRepository.load", return_value={"personal": {"years_of_experience": 2}, "preferences": {"target_locations": ["Pune"]}}),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            res_id = asyncio.run(eng.apply_to_job(
                "https://www.naukri.com/job-listings-java-dev-9900000048",
                location="Pune",
                dry_run=True,
                job_info={"title": "GenAI Engineer", "company": "Acme Corp"},
            ))
            res_loc = asyncio.run(eng.apply_to_job(
                "https://www.naukri.com/job-listings-java-dev-9900000048",
                location="Pune",
                dry_run=True,
                job_info={"title": "Java Developer", "company": "Acme Corp"},
            ))
        self.assertEqual(res_id["error_type"], "identity_mismatch")
        self.assertFalse(res_id["clicked_apply"])
        self.assertEqual(res_loc["error_type"], "ineligible_jd")
        self.assertFalse(res_loc["clicked_apply"])

    def test_48_phase244_6_already_applied_scoped_vs_sidebar_and_ambiguous(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine

        class _Node:
            def __init__(self, txt, in_sidebar=False, visible=True):
                self._txt = txt
                self._in_sidebar = in_sidebar
                self._visible = visible
            async def is_visible(self): return self._visible
            async def inner_text(self): return self._txt
            async def evaluate(self, js): return self._in_sidebar

        class _Pg:
            def __init__(self, applied_nodes=None, apply_btn=None):
                self._applied_nodes = applied_nodes or {}
                self._apply_btn = apply_btn
            async def query_selector_all(self, sel):
                return list(self._applied_nodes.get(sel, []))
            async def query_selector(self, sel):
                if sel == "button#apply-button":
                    return self._apply_btn
                return None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)

        # 1. Sidebar already-applied card must NOT block main JD with active Apply button
        pg_sidebar = _Pg(
            applied_nodes={"span:has-text('Already Applied')": [_Node("Already Applied", in_sidebar=True)]},
            apply_btn=_Node("Apply"),
        )
        self.assertEqual(asyncio.run(eng._assess_already_applied(pg_sidebar)), "not_applied")

        # 2. Oversized page wrapper >80 chars must be ignored
        pg_large = _Pg(
            applied_nodes={"span:has-text('Already Applied')": [_Node("You have already applied " + ("x" * 90))]},
            apply_btn=_Node("Apply"),
        )
        self.assertEqual(asyncio.run(eng._assess_already_applied(pg_large)), "not_applied")

        # 3. Scoped JD header Already Applied with NO active Apply button -> confirmed already_applied
        pg_confirmed = _Pg(
            applied_nodes={"button:has-text('Already Applied')": [_Node("Already Applied", in_sidebar=False)]},
            apply_btn=None,
        )
        self.assertEqual(asyncio.run(eng._assess_already_applied(pg_confirmed)), "already_applied")

        # 4. Scoped JD header Already Applied WITH active Apply button -> ambiguous (no submit, no permanent exclusion)
        pg_ambig = _Pg(
            applied_nodes={"span:has-text('Already Applied')": [_Node("Already Applied", in_sidebar=False)]},
            apply_btn=_Node("Apply"),
        )
        self.assertEqual(asyncio.run(eng._assess_already_applied(pg_ambig)), "ambiguous")

    def test_49_phase244_7_scoped_company_extraction_live_dom_and_blacklist(self):
        from bs4 import BeautifulSoup
        from config.settings import settings
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.naukri_scraper import NaukriJobScraper

        fixture_path = Path(settings.BASE_DIR) / "tests" / "fixtures" / "naukri_jd_header_031225011725.html"
        self.assertTrue(fixture_path.exists())
        soup = BeautifulSoup(fixture_path.read_text(encoding="utf-8"), "html.parser")

        class _BSNode:
            def __init__(self, tag, visible=True):
                self._tag = tag
                self._visible = visible
            async def is_visible(self): return self._visible
            async def inner_text(self): return self._tag.get_text("\n", strip=True)
            async def get_attribute(self, name): return self._tag.get(name, "")
            async def evaluate(self, js):
                for cls_part in ("similar-jobs", "sim-jobs", "srp-jobtuple-wrapper", "rating-wrapper", "sidebar"):
                    if self._tag.find_parent(class_=lambda c: c and cls_part in " ".join(c if isinstance(c, list) else [c])):
                        return True
                return False

        class _BSPg:
            url = "https://www.naukri.com/job-listings-asp-net-angular-developer-senwell-solutions-pune-1-to-3-years-031225011725"
            async def goto(self, *a, **k): return None
            async def inner_text(self, sel): return "ASP.NET + Angular Developer"
            async def query_selector_all(self, sel):
                if "[class*='jd-header-comp-name'] > a" in sel:
                    out = []
                    for div in soup.select("[class*='jd-header-comp-name']"):
                        for child in div.find_all("a", recursive=False):
                            out.append(_BSNode(child))
                    return out
                if "jd-header-comp-name" in sel:
                    return [_BSNode(el) for el in soup.select("[class*='jd-header-comp-name']")]
                return []
            async def query_selector(self, sel):
                if "jd-header-title" in sel:
                    return _BSNode(soup.select_one("h1"))
                if "jhc__loc" in sel:
                    return None
                if "jhc__exp" in sel:
                    return None
                return None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=True)
        comp, state = asyncio.run(eng._extract_jd_company_name(_BSPg()))
        self.assertEqual(state, "ok")
        self.assertEqual(comp, "Senwell Solutions")

        class _FF:
            async def init_session(self): return None, _BSPg()
            async def close(self): return None

        with (
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FF()),
            patch.object(NaukriJobScraper, "check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_detect_daily_quota_limit", return_value=None),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            res_bl = asyncio.run(eng.apply_to_job(
                _BSPg.url, location="Pune", dry_run=False, excluded_companies=["Senwell Solutions"]
            ))
        self.assertEqual(res_bl["path"], "excluded_company")
        self.assertEqual(res_bl["status"], "skipped")
        self.assertFalse(res_bl["clicked_apply"])

    def test_50_phase244_7_missing_conflicting_and_wrong_identity_company_guards(self):
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.naukri_scraper import NaukriJobScraper

        class _Node:
            def __init__(self, txt, visible=True, in_sidebar=False, href=""):
                self._txt, self._vis, self._side, self._href = txt, visible, in_sidebar, href
            async def is_visible(self): return self._vis
            async def inner_text(self): return self._txt
            async def get_attribute(self, name): return self._href if name == "href" else ""
            async def evaluate(self, js): return self._side

        class _Pg:
            url = "https://www.naukri.com/job-listings-asp-net-developer-senwell-solutions-pune-1-to-3-years-031225011725"
            def __init__(self, comp_nodes, title="ASP.NET Developer"):
                self._comp_nodes = comp_nodes
                self._title = title
            async def goto(self, *a, **k): return None
            async def inner_text(self, sel): return self._title
            async def query_selector_all(self, sel):
                if "jd-header-comp-name" in sel:
                    return list(self._comp_nodes)
                return []
            async def query_selector(self, sel):
                if "jd-header-title" in sel:
                    return _Node(self._title)
                return None

        class _FF:
            def __init__(self, pg): self._pg = pg
            async def init_session(self): return None, self._pg
            async def close(self): return None

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)

        # 1. Hidden company node only + active blacklist -> missing_company_metadata (never trusts URL slug)
        pg_hidden = _Pg([_Node("Senwell Solutions", visible=False)])
        with (
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FF(pg_hidden)),
            patch.object(NaukriJobScraper, "check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_detect_daily_quota_limit", return_value=None),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            r_miss = asyncio.run(eng.apply_to_job(_Pg.url, "Pune", dry_run=False, excluded_companies=["Avasyn IT Solution"]))
        self.assertEqual(r_miss["error_type"], "missing_company_metadata")
        self.assertFalse(r_miss["clicked_apply"])

        # 2. Conflicting visible company names in JD header -> ambiguous_company_metadata
        pg_conf = _Pg([_Node("Senwell Solutions"), _Node("Other Corp")])
        with (
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FF(pg_conf)),
            patch.object(NaukriJobScraper, "check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_detect_daily_quota_limit", return_value=None),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            r_conf = asyncio.run(eng.apply_to_job(_Pg.url, "Pune", dry_run=False))
        self.assertEqual(r_conf["error_type"], "ambiguous_company_metadata")
        self.assertFalse(r_conf["clicked_apply"])

        # 3. Wrong job company identity -> identity_mismatch
        pg_wrong = _Pg([_Node("Wrong Corp")])
        with (
            patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_FF(pg_wrong)),
            patch.object(NaukriJobScraper, "check_session_health", return_value={"healthy": True}),
            patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
            patch.object(eng, "_detect_daily_quota_limit", return_value=None),
            patch("src.automation.naukri_apply_engine.asyncio.sleep", return_value=None),
        ):
            r_wrong = asyncio.run(eng.apply_to_job(
                _Pg.url, "Pune", dry_run=False, job_info={"title": "ASP.NET Developer", "company": "Senwell Solutions"}
            ))
        self.assertEqual(r_wrong["error_type"], "identity_mismatch")
        self.assertFalse(r_wrong["clicked_apply"])

    def test_51_phase244_8_real_browser_manual_apply_ui_rendering(self):
        from datetime import timezone
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from config.settings import settings

        html_src = (Path(settings.BASE_DIR) / "src" / "api" / "templates" / "index.html").read_text(encoding="utf-8")

        async def _run():
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                page = await browser.new_page()
                page_errors = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                alerts = []
                page.on("dialog", lambda d: (alerts.append(d.message), asyncio.create_task(d.dismiss())))

                calls = {"pending": 0, "history": 0, "workday": 0}
                mode_state = {"case": "applied"}

                async def _route(route):
                    req = route.request
                    u = req.url
                    if "tailwindcss" in u:
                        await route.fulfill(status=200, content_type="application/javascript", body="window.tailwind = { config: {} };")
                        return
                    if u == "http://127.0.0.1:9999/":
                        await route.fulfill(status=200, content_type="text/html", body=html_src)
                        return
                    if "/api/naukri/pending-questions" in u:
                        calls["pending"] += 1
                        await route.fulfill(status=200, content_type="application/json", body='{"pending": []}')
                        return
                    if "/api/naukri/applied-jobs" in u:
                        calls["history"] += 1
                        await route.fulfill(status=200, content_type="application/json", body='{"applied": {}}')
                        return
                    if "/api/naukri/auto-apply" in u:
                        c = mode_state["case"]
                        if c == "applied":
                            await route.fulfill(status=200, content_type="application/json", body='{"status":"applied","path":"path_1_easy_apply","message":"Applied OK","proof_screenshot":"/screenshots/proof_51.png"}')
                        elif c == "uncertain":
                            await route.fulfill(status=200, content_type="application/json", body='{"status":"uncertain","path":"path_2_in_app_questionnaire","message":"Stalled safely"}')
                        elif c == "busy_job":
                            await route.fulfill(status=409, content_type="application/json", body='{"status":"busy_job","message":"Active lease"}')
                        elif c == "needs_user_answer":
                            await route.fulfill(status=200, content_type="application/json", body='{"status":"needs_user_answer","path":"path_2_in_app_questionnaire","message":"Answer needed"}')
                        else:
                            await route.fulfill(status=500, content_type="application/json", body='{"status":"error","message":"Server error"}')
                        return
                    if "/api/auto-apply/run" in u:
                        calls["workday"] += 1
                        await route.fulfill(status=200, content_type="application/json", body='{"status":"applied","path":"path_3_external_ats","ats_type":"workday","message":"Workday OK"}')
                        return
                    await route.fulfill(status=200, content_type="application/json", body="{}")

                await page.add_init_script("window.tailwind = { config: {} };")
                await page.route("**/*", _route)
                await page.goto("http://127.0.0.1:9999/", wait_until="domcontentloaded")
                await page.wait_for_function("() => typeof runAutoApply === 'function'")
                await page.click("summary:has-text('Manual Single URL Tester')")

                for case_name, target_url in (
                    ("applied", "https://www.naukri.com/job-listings-net-1000000051"),
                    ("uncertain", "https://www.naukri.com/job-listings-net-1000000051"),
                    ("busy_job", "https://www.naukri.com/job-listings-net-1000000051"),
                    ("needs_user_answer", "https://www.naukri.com/job-listings-net-1000000051"),
                    ("error", "https://www.naukri.com/job-listings-net-1000000051"),
                    ("workday", "http://127.0.0.1:9999/demo/ats"),
                ):
                    mode_state["case"] = case_name
                    await page.fill("#apply-url", target_url)
                    await page.click("#btn-run-autoapply")
                    await page.wait_for_function("() => !document.getElementById('btn-run-autoapply').disabled")
                    st_txt = await page.inner_text("#apply-execution-status")
                    if case_name == "applied":
                        self.assertIn("applied:", st_txt)
                        img_src = await page.get_attribute("#autoapply-screenshot-container img", "src")
                        self.assertEqual(img_src, "/screenshots/proof_51.png")
                    elif case_name == "workday":
                        self.assertIn("applied:", st_txt)
                    else:
                        self.assertIn(f"{case_name}:", st_txt)

                await browser.close()
                self.assertEqual(page_errors, [])
                self.assertGreaterEqual(calls["pending"], 6)
                self.assertGreaterEqual(calls["history"], 6)
                self.assertEqual(calls["workday"], 1)
                self.assertGreaterEqual(len(alerts), 4)

        asyncio.run(_run())

    def test_52_phase244_8_real_browser_path2_radio_checkbox_and_disabled_save(self):
        from datetime import timezone
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.submission_state import ATTEMPT_CONFIRMED, ATTEMPT_SUBMITTED_UNCONFIRMED

        drawer_html = """<!doctype html><html><body>
        <h1 class="styles_jd-header-title__rZwM1">Dot Net Developer</h1>
        <div class="styles_jd-header-comp-name__MvqAI"><a href="https://www.naukri.com/acme">Acme Corp</a></div>
        <div class="chatbot_Drawer">
          <div class="botMsg"><span id="qprompt">Are you willing to relocate to Pune?</span></div>
          <div id="step1">
            <div class="ssrc__radio-btn-container">
              <input type="radio" id="opt_yes" name="reloc" value="Yes" onchange="enableSave()" />
              <label class="ssrc__label" for="opt_yes">Yes</label>
            </div>
            <div class="ssrc__radio-btn-container">
              <input type="radio" id="opt_no" name="reloc" value="No" onchange="enableSave()" />
              <label class="ssrc__label" for="opt_no">No</label>
            </div>
          </div>
          <div id="step2" style="display:none">
            <label><input type="checkbox" id="cb_pune" value="Pune" />Pune</label>
          </div>
          <div class="sendMsgbtn_container">
            <div id="saveDiv" class="sendMsg disabled" aria-disabled="true" onclick="advanceStep()">Save</div>
          </div>
          <div id="doneBanner" class="apply-message" style="display:none">Applied to Dot Net Developer at Acme Corp</div>
        </div>
        <script>
          let step = 1;
          function enableSave() {
            const btn = document.getElementById('saveDiv');
            btn.classList.remove('disabled');
            btn.setAttribute('aria-disabled', 'false');
          }
          function advanceStep() {
            const btn = document.getElementById('saveDiv');
            if (btn.classList.contains('disabled') || btn.getAttribute('aria-disabled') === 'true') return;
            if (step === 1 && document.getElementById('opt_yes').checked) {
              step = 2;
              document.getElementById('step1').style.display = 'none';
              setTimeout(() => {
                document.getElementById('qprompt').innerText = 'Select preferred city?';
                document.getElementById('step2').style.display = 'block';
              }, 200);
            } else if (step === 2 && document.getElementById('cb_pune').checked) {
              step = 3;
              document.getElementById('step2').style.display = 'none';
              document.getElementById('doneBanner').style.display = 'block';
            }
          }
        </script></body></html>"""

        disabled_html = """<!doctype html><html><body>
        <div class="chatbot_Drawer">
          <div class="botMsg"><span>Are you willing to relocate to Pune?</span></div>
          <div class="ssrc__radio-btn-container">
            <input type="radio" id="opt_yes" name="reloc" value="Yes" />
            <label class="ssrc__label" for="opt_yes">Yes</label>
          </div>
          <div class="sendMsgbtn_container">
            <div id="saveDiv" class="sendMsg disabled" aria-disabled="true" onclick="window.__clickedDisabled = true;">Save</div>
          </div>
        </div></body></html>"""

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
        job_info = {"job_id": "9900000052", "title": "Dot Net Developer", "company": "Acme Corp"}

        async def _run():
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True)
                page = await browser.new_page()
                await page.set_content(drawer_html)
                with patch.object(
                    eng.profile_repo,
                    "get_answer_details",
                    side_effect=[{"is_known": True, "answer": "Yes"}, {"is_known": True, "answer": "Pune"}],
                ):
                    res_ok = await eng._execute_path_2_questionnaire(
                        page, is_dubai=False, dry_run=False, timestamp="t52a", job_info=job_info
                    )
                self.assertEqual(res_ok["status"], "applied")
                self.assertEqual(res_ok["attempt_state"], ATTEMPT_CONFIRMED)
                self.assertEqual(len(res_ok["questions_answered"]), 2)

                page2 = await browser.new_page()
                await page2.set_content(disabled_html)
                with patch.object(eng.profile_repo, "get_answer_details", return_value={"is_known": True, "answer": "Yes"}):
                    res_dis = await eng._execute_path_2_questionnaire(
                        page2, is_dubai=False, dry_run=False, timestamp="t52b", job_info=job_info
                    )
                clicked_disabled = await page2.evaluate("() => !!window.__clickedDisabled")
                await browser.close()
                self.assertEqual(res_dis["status"], "failed")
                self.assertFalse(res_dis["clicked_apply"])
                self.assertFalse(clicked_disabled)
                self.assertTrue(res_dis.get("proof_screenshot"))
                self.assertTrue(Path(res_dis["proof_screenshot"]).exists())

        asyncio.run(_run())

    def test_53_phase244_8_sqlite_json_path_parity_for_uncertain(self):
        from src.automation.apply_cycle_helper import execute_leased_apply_cycle
        from src.automation.naukri_scraper import NaukriJobScraper
        from src.automation.submission_state import ATTEMPT_SUBMITTED_UNCONFIRMED

        scraper = NaukriJobScraper(headless=True)
        job = {"job_id": "9900000053", "title": "Dot Net Dev", "company": "Acme", "url": "https://www.naukri.com/job-listings-dot-net-9900000053", "portal": "naukri"}

        async def _stalled(_job):
            return {
                "path": "path_2_in_app_questionnaire",
                "status": "uncertain",
                "uncertain": True,
                "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED,
                "clicked_apply": True,
                "message": "Questionnaire stalled.",
            }

        asyncio.run(execute_leased_apply_cycle(
            apply_queue=[job],
            ledger={},
            portal="naukri",
            source_workflow="direct_apply",
            dry_run=False,
            excluded_companies=[],
            apply_fn=_stalled,
            record_fn=scraper._record_ledger_entry,
            delay_seconds=0.0,
        ))
        apps = load_applications(self.uid, portal="naukri")
        self.assertEqual(apps["9900000053"]["status"], "uncertain")
        self.assertEqual(apps["9900000053"]["path"], "path_2_in_app_questionnaire")
        self.assertEqual(apps["9900000053"]["attempt_state"], ATTEMPT_SUBMITTED_UNCONFIRMED)
        ledger = scraper.load_applied_ledger()
        self.assertEqual(ledger["9900000053"]["path"], "path_2_in_app_questionnaire")

    def test_54_phase244_8_adversarial_hidden_radio_fieldset_and_unmatched_option(self):
        from datetime import timezone
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine

        eng = NaukriAutoApplyEngine(headless=True, dry_run=False)

        async def _run():
            async with async_playwright() as p:
                b = await p.chromium.launch(headless=True)
                pg1 = await b.new_page()
                await pg1.set_content(
                    "<div class='chatbot_Drawer'><div class='botMsg'><span>Relocate?</span></div>"
                    "<div class='ssrc__radio-btn-container'><input type='radio' id='r1' style='display:none' />"
                    "<label class='ssrc__label' for='r1'>Yes</label></div>"
                    "<fieldset disabled><button>Save</button></fieldset></div>"
                )
                with patch.object(eng.profile_repo, "get_answer_details", return_value={"is_known": True, "answer": "Yes"}):
                    r1 = await eng._execute_path_2_questionnaire(pg1, is_dubai=False, dry_run=False, timestamp="t54a")
                self.assertEqual(r1["status"], "failed")
                self.assertFalse(r1["clicked_apply"])
                self.assertTrue(await pg1.is_checked("#r1"))

                pg2 = await b.new_page()
                await pg2.set_content(
                    "<div class='chatbot_Drawer'><div class='botMsg'><span>Relocate?</span></div>"
                    "<label class='ssrc__label'><input type='radio' />Yes</label><button>Save</button></div>"
                )
                with patch.object(eng.profile_repo, "get_answer_details", return_value={"is_known": True, "answer": "Maybe"}):
                    r2 = await eng._execute_path_2_questionnaire(pg2, is_dubai=False, dry_run=False, timestamp="t54b")
                self.assertEqual(r2["error_type"], "path2_selection_failed")
                self.assertFalse(r2["clicked_apply"])
                self.assertTrue(Path(r2["proof_screenshot"]).exists())
                await b.close()

        asyncio.run(_run())

    def test_55_phase244_9_real_browser_drawer_removal_navigation_and_green_confirmation(self):
        from datetime import timezone
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.submission_state import ATTEMPT_CONFIRMED, ATTEMPT_SUBMITTED_UNCONFIRMED, ATTEMPT_SUBMITTED_UNCONFIRMED

        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                proof_dir = Path(tmp) / "proofs"
                proof_dir.mkdir(parents=True, exist_ok=True)
                eng = NaukriAutoApplyEngine(headless=True)
                eng.proof_dir = proof_dir

                async with async_playwright() as p:
                    b = await p.chromium.launch(headless=True)
                    ctx = await b.new_context()

                    # (a) Drawer removal + green Pro-upsell confirmation "Applied to ..."
                    pg1 = await ctx.new_page()

                    async def _route1(route):
                        url = route.request.url
                        if "naukri.com/job-listings-bp-031226015081" in url:
                            html = """
                            <html><body>
                              <div id="jd-root"><h1>Software Engineer</h1></div>
                              <div class="chatbot_DrawerContentWrapper">
                                <div class="botMsg">Are you willing to relocate?</div>
                                <label><input type="radio" name="reloc" value="Yes" /> Yes</label>
                                <label><input type="radio" name="reloc" value="No" /> No</label>
                                <button id="save-btn" type="button" onclick="
                                  document.querySelector('.chatbot_DrawerContentWrapper').remove();
                                  const banner = document.createElement('div');
                                  banner.className = 'apply-confirm-green';
                                  banner.innerHTML = '<span>Applied to &quot;Software Engineer&quot;</span><div class=&quot;pro-upsell&quot;>Get Naukri Pro</div>';
                                  document.body.appendChild(banner);
                                ">Save</button>
                              </div>
                            </body></html>
                            """
                            await route.fulfill(status=200, content_type="text/html", body=html)
                        else:
                            await route.abort()

                    await pg1.route("**/*", _route1)
                    await pg1.goto("https://www.naukri.com/job-listings-bp-031226015081")
                    job_info = {"job_id": "031226015081", "title": "Software Engineer", "company": "BP", "url": "https://www.naukri.com/job-listings-bp-031226015081"}
                    with patch.object(eng.profile_repo, "get_answer_details", return_value={"is_known": True, "answer": "Yes"}):
                        r1 = await eng._execute_path_2_questionnaire(pg1, is_dubai=False, dry_run=False, timestamp="t55a", job_info=job_info)
                    self.assertEqual(r1["status"], "applied")
                    self.assertEqual(r1["attempt_state"], ATTEMPT_CONFIRMED)
                    self.assertTrue(r1["clicked_apply"])

                    # (b) Full navigation destroying execution context after Save -> JD/history fallback confirms
                    pg2 = await ctx.new_page()

                    async def _route2(route):
                        url = route.request.url
                        if "applyapi/v5/history" in url:
                            await route.fulfill(status=200, content_type="application/json", body=json.dumps({"applyDetails": [{"jobId": "031226015081", "jobTitle": "Software Engineer", "company": "BP"}]}))
                        elif "applyapi/v3/history-description" in url:
                            from datetime import datetime, timedelta, timezone
                            dt_s = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d %H:%M:%S")
                            await route.fulfill(status=200, content_type="application/json", body=json.dumps({"jobDetails": {"jobId": "031226015081"}, "status": [{"statusValue": "Application Sent", "dateTime": dt_s}]}))
                        elif "myapply/historypage" in url:
                            html = """
                            <html><body>
                              <script>
                                window.__INITIAL_STATE__ = { user: { profileId: "acct_bp_123" } };
                                fetch('/cloudgateway-apply/whtma-services/v0/applyapi/v5/history?pageSize=10');
                                fetch('/cloudgateway-apply/whtma-services/v0/applyapi/v3/history-description?jobId=031226015081');
                              </script>
                            </body></html>
                            """
                            await route.fulfill(status=200, content_type="text/html", body=html)
                        elif "naukri.com/job-listings-bp-031226015081" in url:
                            html = """
                            <html><body>
                              <script>window.__INITIAL_STATE__ = { user: { profileId: "acct_bp_123" } };</script>
                              <div class="chatbot_DrawerContentWrapper">
                                <div class="botMsg">Are you willing to relocate?</div>
                                <label><input type="radio" name="reloc" value="Yes" /> Yes</label>
                                <label><input type="radio" name="reloc" value="No" /> No</label>
                                <button id="save-btn" type="button" onclick="window.location.href='https://www.naukri.com/mnjuser/recommendedjobs';">Save</button>
                              </div>
                            </body></html>
                            """
                            await route.fulfill(status=200, content_type="text/html", body=html)
                        elif "recommendedjobs" in url:
                            await route.fulfill(status=200, content_type="text/html", body="<html><body><div>Recommended Jobs</div></body></html>")
                        else:
                            await route.abort()

                    await pg2.route("**/*", _route2)
                    await pg2.goto("https://www.naukri.com/job-listings-bp-031226015081")
                    job_info_b = dict(job_info)
                    with patch.object(eng.profile_repo, "get_answer_details", return_value={"is_known": True, "answer": "Yes"}):
                        r2 = await eng._execute_path_2_questionnaire(pg2, is_dubai=False, dry_run=False, timestamp="t55b", job_info=job_info_b)
                    self.assertEqual(r2["status"], "applied")
                    self.assertEqual(r2["attempt_state"], ATTEMPT_CONFIRMED)
                    self.assertTrue(r2["clicked_apply"])

                    # (c) Drawer removed with no confirmation anywhere -> uncertain, never Screening Question
                    pg3 = await ctx.new_page()

                    async def _route3(route):
                        url = route.request.url
                        if "naukri.com/job-listings-bp-031226015081" in url:
                            html = """
                            <html><body>
                              <div class="chatbot_DrawerContentWrapper">
                                <div class="botMsg">Are you willing to relocate?</div>
                                <label><input type="radio" name="reloc" value="Yes" /> Yes</label>
                                <label><input type="radio" name="reloc" value="No" /> No</label>
                                <button id="save-btn" type="button" onclick="document.querySelector('.chatbot_DrawerContentWrapper').remove();">Save</button>
                              </div>
                            </body></html>
                            """
                            await route.fulfill(status=200, content_type="text/html", body=html)
                        else:
                            await route.fulfill(status=200, content_type="text/html", body="<html><body><div>Empty</div></body></html>")

                    await pg3.route("**/*", _route3)
                    await pg3.goto("https://www.naukri.com/job-listings-bp-031226015081")
                    with patch.object(eng.profile_repo, "get_answer_details", return_value={"is_known": True, "answer": "Yes"}):
                        r3 = await eng._execute_path_2_questionnaire(pg3, is_dubai=False, dry_run=False, timestamp="t55c", job_info=job_info)
                    self.assertEqual(r3["status"], "uncertain")
                    self.assertEqual(r3["attempt_state"], ATTEMPT_SUBMITTED_UNCONFIRMED)
                    self.assertNotEqual(r3.get("missing_question"), "Screening Question")
                    self.assertTrue(Path(r3["proof_screenshot"]).exists())

                    await b.close()

        asyncio.run(_run())

    def test_56_phase244_9_fallback_rejects_wrong_id_same_title_stale_and_auth_loss(self):
        from datetime import timezone
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine

        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                proof_dir = Path(tmp) / "proofs"
                proof_dir.mkdir(parents=True, exist_ok=True)
                eng = NaukriAutoApplyEngine(headless=True)
                eng.proof_dir = proof_dir
                job_info = {
                    "job_id": "031226015081",
                    "title": "Software Engineer",
                    "company": "BP",
                    "account_digest": eng._hash_account_id("acct_bp_56"),
                    "submission_action_at": datetime.now(timezone.utc).isoformat(),
                    "url": "https://www.naukri.com/job-listings-software-engineer-bp-031226015081",
                }
                today_str = datetime.now().strftime("%d %b %Y")

                async with async_playwright() as p:
                    b = await p.chromium.launch(headless=True)
                    ctx = await b.new_context()
                    pg = await ctx.new_page()

                    scenario = {"mode": "wrong_id"}

                    async def _route(route):
                        url = route.request.url
                        if "naukri.com/job-listings-" in url:
                            await route.fulfill(status=200, content_type="text/html", body='<html><body><script>window.__INITIAL_STATE__={user:{profileId:"acct_bp_56"}};</script><button>Apply</button></body></html>')
                        elif "myapply/historypage" in url:
                            m = scenario["mode"]
                            if m == "wrong_id":
                                body = f"""<html><body><div class="card"><a href="https://www.naukri.com/job-listings-software-engineer-bp-999999999999">Software Engineer</a><span>BP</span><span>Application Sent</span><span>{today_str}</span></div></body></html>"""
                            elif m == "same_title_no_id":
                                body = f"""<html><body><script>var other='031226015081';</script><div class="card"><a href="https://www.naukri.com/job-listings-software-engineer-bp-888888888888">Software Engineer</a><span>BP</span><span>Application Sent</span><span>{today_str}</span></div></body></html>"""
                            elif m == "stale_date":
                                body = """<html><body><div class="card"><a href="https://www.naukri.com/job-listings-software-engineer-bp-031226015081">Software Engineer</a><span>BP</span><span>Application Sent</span><span>01 Jan 2024</span></div></body></html>"""
                            else:  # auth_lost
                                await route.fulfill(status=200, content_type="text/html", body="<html><body><form><input id='usernameField' type='text' /><input type='password' /><button>Login to Naukri</button></form></body></html>")
                                return
                            await route.fulfill(status=200, content_type="text/html", body=body)
                        else:
                            await route.abort()

                    await pg.route("**/*", _route)

                    for mode in ("wrong_id", "same_title_no_id", "stale_date", "auth_lost"):
                        scenario["mode"] = mode
                        ok, _proof, reason = await eng._verify_submission_fallback(
                            pg, job_info=job_info, timestamp=f"t56_{mode}", pre_apply_verified=True
                        )
                        self.assertFalse(ok, f"Fallback unexpectedly succeeded for {mode}")
                        if mode == "auth_lost":
                            self.assertEqual(reason, "auth_lost")

                    await b.close()

        asyncio.run(_run())

    def test_57_phase244_9_resolve_and_reapply_lifecycle_and_needs_review_ui(self):
        from unittest.mock import AsyncMock
        from datetime import timezone
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.automation.pending_questions_manager import PendingQuestionsManager
        from src.automation.submission_state import ATTEMPT_CONFIRMED, ATTEMPT_SUBMITTED_UNCONFIRMED, ATTEMPT_SUBMITTED_UNCONFIRMED

        enqueue_job(self.uid, "031226015081", dry_run=False, payload={
            "job_id": "031226015081",
            "title": "Software Engineer",
            "company": "BP",
            "url": "https://www.naukri.com/job-listings-bp-031226015081",
            "location": "Pune",
            "source_workflow": "manual",
        })
        mgr = PendingQuestionsManager()
        mgr.add_pending_question(
            job_id="031226015081",
            title="Software Engineer",
            company="BP",
            url="https://www.naukri.com/job-listings-bp-031226015081",
            location="Pune",
            question="Are you currently living in or ready to relocate to Pune?",
        )

        # (a) Uncertain outcome -> retains pending question as needs_review, updates DB/JSON/queue parity
        fake_uncertain = {
            "status": "uncertain",
            "error_type": "uncertain",
            "message": "Submission status unverified after Apply click.",
            "clicked_apply": True,
            "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED,
            "path": "path_2_questionnaire",
        }
        with patch("src.automation.naukri_apply_engine.NaukriAutoApplyEngine.apply_to_job", new=AsyncMock(return_value=fake_uncertain)):
            res1 = asyncio.run(mgr.resolve_and_reapply("031226015081", "Are you currently living in or ready to relocate to Pune?", "Yes"))
        self.assertEqual(res1["status"], "uncertain")
        pending = mgr.load_pending()
        self.assertIn("031226015081", pending)
        self.assertEqual(pending["031226015081"]["status"], "needs_review")
        apps_after = load_applications(self.uid)
        self.assertEqual(apps_after["031226015081"]["status"], "uncertain")
        self.assertEqual(apps_after["031226015081"]["attempt_state"], ATTEMPT_SUBMITTED_UNCONFIRMED)
        with db_engine.get_session() as s:
            q_row = s.query(JobQueueItem).filter_by(user_id=self.uid, job_id="031226015081").first()
            self.assertIsNotNone(q_row)
            self.assertEqual(q_row.status, "uncertain")

        # (b) Second resolve_and_reapply while needs_review must be blocked (non-retryable)
        with patch("src.automation.naukri_apply_engine.NaukriAutoApplyEngine.apply_to_job") as mock_apply:
            res2 = asyncio.run(mgr.resolve_and_reapply("031226015081", "Are you currently living in or ready to relocate to Pune?", "Yes"))
        mock_apply.assert_not_called()
        self.assertEqual(res2["status"], "uncertain")

        # (c) Separate job with verified applied -> removes pending question and logs confirmed application
        enqueue_job(self.uid, "991226015082", dry_run=False, payload={
            "job_id": "991226015082",
            "title": "Backend Engineer",
            "company": "Acme",
            "url": "https://www.naukri.com/job-listings-acme-991226015082",
            "location": "Pune",
            "source_workflow": "manual",
        })
        mgr.add_pending_question(
            job_id="991226015082",
            title="Backend Engineer",
            company="Acme",
            url="https://www.naukri.com/job-listings-acme-991226015082",
            location="Pune",
            question="Years of C# experience?",
        )
        fake_applied = {
            "success": True,
            "status": "applied",
            "message": "Successfully applied via Path 2",
            "clicked_apply": True,
            "attempt_state": ATTEMPT_CONFIRMED,
            "path": "path_2_questionnaire",
        }
        with patch("src.automation.naukri_apply_engine.NaukriAutoApplyEngine.apply_to_job", new=AsyncMock(return_value=fake_applied)):
            res3 = asyncio.run(mgr.resolve_and_reapply("991226015082", "Years of C# experience?", "2"))
        self.assertEqual(res3["status"], "resolved_and_applied")
        self.assertNotIn("991226015082", mgr.load_pending())

        # (d) Real-browser UI test for Action Center rendering of needs_review vs pending
        async def _ui():
            index_path = Path(r"D:\JobBlitz\src\api\templates\index.html")
            async with async_playwright() as p:
                b = await p.chromium.launch(headless=True)
                pg = await b.new_page()

                async def _route(route):
                    url = route.request.url
                    if url.endswith("/api/naukri/pending-questions"):
                        await route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"questions": list(mgr.load_pending().values())}),
                        )
                    elif url.startswith("http://127.0.0.1:8000/api/"):
                        await route.fulfill(status=200, content_type="application/json", body="{}")
                    elif url == "http://127.0.0.1:8000/":
                        await route.fulfill(status=200, content_type="text/html", body=index_path.read_text(encoding="utf-8"))
                    else:
                        await route.abort()

                await pg.route("**/*", _route)
                await pg.goto("http://127.0.0.1:8000/")
                await pg.evaluate("loadPendingQuestions()")
                await pg.wait_for_timeout(150)
                container_text = await pg.locator("#pending-questions-list").inner_text()
                self.assertIn("Needs Review (Non-Retryable)", container_text)
                self.assertNotIn("Save & Re-Apply Now", container_text)
                self.assertIn("Dismiss", container_text)
                await b.close()

        asyncio.run(_ui())

    def test_58_phase244_9_narrow_relocation_alias(self):
        import copy
        from src.core.profile_repository import ProfileRepository

        repo = ProfileRepository()
        profile_data = copy.deepcopy(ProfileRepository.DEFAULT_PROFILE)
        profile_data["personal"] = {"current_location": "Pune, India"}
        profile_data["preferences"] = {"target_locations": ["Pune", "Bengaluru"]}
        with patch.object(repo, "load", return_value=profile_data):
            pune_res = repo.get_answer_details(
                "Are you currently living in or ready to relocate to Pune ?",
                choices=["Yes", "No"],
            )
            self.assertTrue(pune_res["is_known"])
            self.assertEqual(pune_res["answer"], "Yes")

            chennai_res = repo.get_answer_details(
                "Are you currently living in or ready to relocate to Chennai ?",
                choices=["Yes", "No"],
            )
            self.assertFalse(chennai_res["is_known"])
            self.assertEqual(chennai_res["answer"], "")

    def test_59_phase244_9_adversarial_confirmation_sidebar_negative_and_wrong_job(self):
        from datetime import timezone
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine

        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                proof_dir = Path(tmp) / "proofs"
                proof_dir.mkdir(parents=True, exist_ok=True)
                eng = NaukriAutoApplyEngine(headless=True)
                eng.proof_dir = proof_dir
                job_info = {
                    "job_id": "031226015081",
                    "title": "Software Engineer",
                    "company": "BP",
                    "account_digest": eng._hash_account_id("acct_bp_56"),
                    "submission_action_at": datetime.now(timezone.utc).isoformat(),
                    "url": "https://www.naukri.com/job-listings-software-engineer-bp-031226015081",
                }
                today_str = datetime.now().strftime("%d %b %Y")

                async with async_playwright() as p:
                    b = await p.chromium.launch(headless=True)
                    ctx = await b.new_context()
                    pg = await ctx.new_page()

                    # 1. Sidebar noise + negative banner must NOT count as Applied
                    await pg.set_content("""
                        <html><body>
                          <div class="similar-jobs"><span>Applied to "Software Engineer"</span></div>
                          <div class="apply-status">Application unsuccessful. Please try again.</div>
                        </body></html>
                    """)
                    self.assertFalse(await eng._check_easy_apply_success(pg, job_info=job_info))

                    # 2. Pre-existing application (pre_apply_verified=False) must reject fallback
                    ok_pre, _, reason_pre = await eng._verify_submission_fallback(
                        pg, job_info=job_info, timestamp="t59_pre", pre_apply_verified=False
                    )
                    self.assertFalse(ok_pre)
                    self.assertEqual(reason_pre, "unverified_preconditions")

                    # 3. Quota error on JD, prefix-superset job ID, and non-applied status card must reject fallback
                    scenario = {"mode": "quota"}

                    async def _route(route):
                        url = route.request.url
                        m = scenario["mode"]
                        if "naukri.com/job-listings-" in url:
                            if m == "quota":
                                body = "<html><body><div>Daily application limit reached. Quota exceeded.</div></body></html>"
                            else:
                                body = "<html><body><button>Apply</button></body></html>"
                            await route.fulfill(status=200, content_type="text/html", body=body)
                        elif "myapply/historypage" in url:
                            if m == "prefix_id":
                                body = f"""<html><body><div class="card"><a href="https://www.naukri.com/job-listings-software-engineer-bp-03122601508199">Software Engineer</a><span>BP</span><span>Application Sent</span><span>{today_str}</span></div></body></html>"""
                            else:  # not_applied_status
                                body = f"""<html><body><div class="card" data-job-id="031226015081"><span>Software Engineer</span><span>BP</span><span>Viewed - Not Applied</span><span>{today_str}</span></div></body></html>"""
                            await route.fulfill(status=200, content_type="text/html", body=body)
                        else:
                            await route.abort()

                    await pg.route("**/*", _route)

                    ok_q, _, reason_q = await eng._verify_submission_fallback(
                        pg, job_info=job_info, timestamp="t59_q", pre_apply_verified=True
                    )
                    self.assertFalse(ok_q)
                    self.assertEqual(reason_q, "quota_blocked")

                    for mode in ("prefix_id", "not_applied_status"):
                        scenario["mode"] = mode
                        ok_m, _, _ = await eng._verify_submission_fallback(
                            pg, job_info=job_info, timestamp=f"t59_{mode}", pre_apply_verified=True
                        )
                        self.assertFalse(ok_m, f"Fallback unexpectedly accepted {mode}")

                    await b.close()

        asyncio.run(_run())

    def test_60_phase244_9_adversarial_dismiss_preserves_uncertain_history_and_blocks_reapply(self):
        from unittest.mock import AsyncMock
        from src.automation.pending_questions_manager import PendingQuestionsManager
        from src.automation.submission_state import ATTEMPT_SUBMITTED_UNCONFIRMED
        from src.core.db.store import classify_job_block_status

        jid = "031226015089"
        enqueue_job(self.uid, jid, dry_run=False, payload={
            "job_id": jid,
            "title": "Software Engineer",
            "company": "BP",
            "url": f"https://www.naukri.com/job-listings-bp-{jid}",
            "location": "Pune",
            "source_workflow": "manual",
        })
        mgr = PendingQuestionsManager()
        mgr.add_pending_question(
            job_id=jid,
            title="Software Engineer",
            company="BP",
            url=f"https://www.naukri.com/job-listings-bp-{jid}",
            location="Pune",
            question="Are you currently living in or ready to relocate to Pune?",
        )
        fake_uncertain = {
            "status": "uncertain",
            "error_type": "uncertain",
            "message": "Submission status unverified after Apply click.",
            "clicked_apply": True,
            "attempt_state": ATTEMPT_SUBMITTED_UNCONFIRMED,
            "path": "path_2_in_app_questionnaire",
        }
        with patch("src.automation.naukri_apply_engine.NaukriAutoApplyEngine.apply_to_job", new=AsyncMock(return_value=fake_uncertain)):
            asyncio.run(mgr.resolve_and_reapply(jid, "Are you currently living in or ready to relocate to Pune?", "Yes"))

        # Dismiss from pending_questions
        self.assertTrue(mgr.remove_pending(jid))
        self.assertNotIn(jid, mgr.load_pending())

        # Application history remains preserved as uncertain and blocks reapplication
        apps = load_applications(self.uid)
        self.assertIn(jid, apps)
        self.assertEqual(apps[jid]["status"], "uncertain")
        self.assertEqual(apps[jid]["attempt_state"], ATTEMPT_SUBMITTED_UNCONFIRMED)
        block_code, _ = classify_job_block_status(self.uid, jid)
        self.assertEqual(block_code, "uncertain")

        with patch("src.automation.naukri_apply_engine.NaukriAutoApplyEngine.apply_to_job") as mock_apply:
            res_after = asyncio.run(mgr.resolve_and_reapply(jid, "Are you currently living in or ready to relocate to Pune?", "Yes"))
        mock_apply.assert_not_called()
        self.assertIn(res_after.get("status"), ("uncertain", "error", "busy_or_applied"))

    def test_61_phase244_9_adversarial_relocation_rejects_substrings_and_unlisted_cities(self):
        import copy
        from src.core.profile_repository import ProfileRepository

        repo = ProfileRepository()
        profile_data = copy.deepcopy(ProfileRepository.DEFAULT_PROFILE)
        profile_data["personal"] = {"current_location": "Pune, India"}
        profile_data["preferences"] = {"target_locations": ["Pune", "Hyderabad"]}
        with patch.object(repo, "load", return_value=profile_data):
            for bad_city in ("India", "Pu", "bad", "Mumbai"):
                res = repo.get_answer_details(
                    f"Are you currently living in or ready to relocate to {bad_city} ?",
                    choices=["Yes", "No"],
                )
                self.assertFalse(res["is_known"], f"Substring/unlisted city '{bad_city}' unexpectedly matched")
                self.assertEqual(res["answer"], "")

    def test_62_phase244_10_real_browser_applyapi_v5_v3_and_recruiter_alias(self):
        from datetime import datetime, timedelta, timezone
        from datetime import timezone
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine

        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                proof_dir = Path(tmp) / "proofs"
                proof_dir.mkdir(parents=True, exist_ok=True)
                eng = NaukriAutoApplyEngine(headless=True)
                eng.proof_dir = proof_dir
                ist = timezone(timedelta(hours=5, minutes=30))
                now_ist = datetime.now(ist)
                dt_str = now_ist.strftime("%Y-%m-%d %H:%M:%S")
                jd_url = "https://www.naukri.com/job-listings-dot-net-developer-meera-hr-verticals-pune-2-to-4-years-251126034129"

                async with async_playwright() as p:
                    b = await p.chromium.launch(headless=True)
                    ctx = await b.new_context()
                    pg = await ctx.new_page()

                    async def _route(route):
                        url = route.request.url
                        if "job-listings-dot-net-developer-meera-hr-verticals" in url:
                            html = """
                            <html><body>
                              <div class="jd-header">
                                <h1 class="jd-header-title">Dot Net Developer</h1>
                                <div class="styles_jhc__comp__123">MNC Group</div>
                                <div>Posted by Meera Hr Verticals</div>
                              </div>
                              <script>window.__INITIAL_STATE__ = { user: { profileId: "acct_meera_123" } };</script>
                              <button>Apply</button>
                            </body></html>
                            """
                            await route.fulfill(status=200, content_type="text/html", body=html)
                        elif "applyapi/v5/history" in url:
                            payload = {
                                "pageSize": 10,
                                "pageNumber": 1,
                                "applyDetails": [
                                    {
                                        "jobId": "251126034129",
                                        "jobTitle": "Dot Net Developer",
                                        "company": "Meera Hr Verticals",
                                        "jobActivityDate": "2026/11/26",
                                    }
                                ],
                            }
                            await route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))
                        elif "applyapi/v3/history-description" in url:
                            payload = {
                                "jobDetails": {"jobId": "251126034129"},
                                "status": [
                                    {"statusId": 1, "statusValue": "Applied", "dateTime": dt_str},
                                    {"statusId": 2, "statusValue": "Application Sent", "dateTime": dt_str},
                                ],
                            }
                            await route.fulfill(status=200, content_type="application/json", body=json.dumps(payload))
                        elif "myapply/historypage" in url:
                            # ID-less DOM card (no data-job-id or href) triggers v5 + v3 XHR calls
                            html = """
                            <html><body>
                              <div class="history-card"><span>Dot Net Developer</span><span>Meera Hr Verticals</span><span>Application sent today</span></div>
                              <script>
                                window.__INITIAL_STATE__ = { user: { profileId: "acct_meera_123" } };
                                fetch('/cloudgateway-apply/whtma-services/v0/applyapi/v5/history?pageSize=10&days=90&filterInfo=2&pageNumber=1');
                                fetch('/cloudgateway-apply/whtma-services/v0/applyapi/v3/history-description?jobId=251126034129&applyType=normal');
                              </script>
                            </body></html>
                            """
                            await route.fulfill(status=200, content_type="text/html", body=html)
                        else:
                            await route.abort()

                    await pg.route("**/*", _route)
                    await pg.goto(jd_url)
                    posted_by = await eng._extract_jd_posted_by(pg)
                    self.assertEqual(posted_by, "Meera Hr Verticals")

                    job_info = {
                        "job_id": "251126034129",
                        "title": "Dot Net Developer",
                        "company": "MNC Group",
                        "posted_by": posted_by,
                        "account_digest": eng._hash_account_id("acct_meera_123"),
                        "url": jd_url,
                        "submission_action_at": (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat(),
                    }
                    ok, _shot, src = await eng._verify_submission_fallback(
                        pg, job_info=job_info, timestamp="t62", pre_apply_verified=True
                    )
                    self.assertTrue(ok)
                    self.assertEqual(src, "myapply_history_api")
                    await b.close()

        asyncio.run(_run())

    def test_63_phase244_10_fallback_rejects_stale_timestamp_wrong_id_and_malformed_schema(self):
        from datetime import datetime, timedelta, timezone
        from datetime import timezone
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine

        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                proof_dir = Path(tmp) / "proofs"
                proof_dir.mkdir(parents=True, exist_ok=True)
                eng = NaukriAutoApplyEngine(headless=True)
                eng.proof_dir = proof_dir
                ist = timezone(timedelta(hours=5, minutes=30))
                stale_dt = (datetime.now(ist) - timedelta(hours=4)).strftime("%Y-%m-%d %H:%M:%S")
                fresh_dt = datetime.now(ist).strftime("%Y-%m-%d %H:%M:%S")
                jd_url = "https://www.naukri.com/job-listings-dot-net-developer-meera-hr-verticals-pune-2-to-4-years-251126034129"
                job_info = {
                    "job_id": "251126034129",
                    "title": "Dot Net Developer",
                    "company": "MNC Group",
                    "posted_by": "Meera Hr Verticals",
                    "account_digest": eng._hash_account_id("acct_meera_123"),
                    "url": jd_url,
                    "submission_action_at": (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat(),
                }

                async with async_playwright() as p:
                    b = await p.chromium.launch(headless=True)
                    ctx = await b.new_context()
                    pg = await ctx.new_page()
                    scenario = {"mode": "stale_ts"}

                    async def _route(route):
                        url = route.request.url
                        m = scenario["mode"]
                        if "job-listings-" in url:
                            await route.fulfill(status=200, content_type="text/html", body='<html><body><script>window.__INITIAL_STATE__={user:{profileId:"acct_meera_123"}};</script><button>Apply</button></body></html>')
                        elif "applyapi/v5/history" in url:
                            if m == "malformed":
                                await route.fulfill(status=200, content_type="application/json", body=json.dumps({"applyDetails": "bad_schema"}))
                                return
                            comp = "Unrelated Staffing" if m == "bad_alias" else "Meera Hr Verticals"
                            jid = "999999999999" if m == "wrong_id" else "251126034129"
                            await route.fulfill(status=200, content_type="application/json", body=json.dumps({"applyDetails": [{"jobId": jid, "jobTitle": "Dot Net Developer", "company": comp}]}))
                        elif "applyapi/v3/history-description" in url:
                            dt_use = stale_dt if m == "stale_ts" else fresh_dt
                            jid = "999999999999" if m == "wrong_id" else "251126034129"
                            await route.fulfill(status=200, content_type="application/json", body=json.dumps({"jobDetails": {"jobId": jid}, "status": [{"statusValue": "Applied", "dateTime": dt_use}]}))
                        elif "myapply/historypage" in url:
                            html = """<html><body><script>
                                window.__INITIAL_STATE__ = { user: { profileId: "acct_meera_123" } };
                                fetch('/cloudgateway-apply/whtma-services/v0/applyapi/v5/history?pageSize=10');
                                fetch('/cloudgateway-apply/whtma-services/v0/applyapi/v3/history-description?jobId=251126034129');
                            </script></body></html>"""
                            await route.fulfill(status=200, content_type="text/html", body=html)
                        else:
                            await route.abort()

                    await pg.route("**/*", _route)
                    for mode in ("stale_ts", "wrong_id", "malformed", "bad_alias"):
                        scenario["mode"] = mode
                        ok, _shot, reason = await eng._verify_submission_fallback(
                            pg, job_info=job_info, timestamp=f"t63_{mode}", pre_apply_verified=True
                        )
                        self.assertFalse(ok, f"Fallback unexpectedly succeeded for {mode}")
                        if mode == "malformed":
                            self.assertEqual(reason, "malformed_history_schema")
                    await b.close()

        asyncio.run(_run())

    def test_64_phase244_10_ui_pending_to_http409_needs_review_and_polling_race(self):
        from datetime import timezone
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright

        async def _ui():
            index_path = Path(r"D:\JobBlitz\src\api\templates\index.html")
            state = {"status": "pending_candidate_answer"}
            q_base = {
                "job_id": "251126034129",
                "title": "Dot Net Developer",
                "company": "MNC Group",
                "question": "Any PF Deduction in your current organisation?",
                "choices": [],
                "proof_screenshot_url": "/logs/diag.png",
            }

            async with async_playwright() as p:
                b = await p.chromium.launch(headless=True)
                pg = await b.new_page()
                pg.on("dialog", lambda d: asyncio.create_task(d.accept()))

                async def _route(route):
                    url = route.request.url
                    if url.endswith("/api/naukri/pending-questions"):
                        item = {**q_base, "status": state["status"]}
                        await route.fulfill(status=200, content_type="application/json", body=json.dumps({"questions": [item]}))
                    elif url.endswith("/api/naukri/resolve-question"):
                        state["status"] = "needs_review"
                        await route.fulfill(
                            status=409,
                            content_type="application/json",
                            body=json.dumps({"status": "uncertain", "message": "Marked Needs Review."}),
                        )
                    elif url.startswith("http://127.0.0.1:8000/api/"):
                        await route.fulfill(status=200, content_type="application/json", body="{}")
                    elif url == "http://127.0.0.1:8000/":
                        await route.fulfill(status=200, content_type="text/html", body=index_path.read_text(encoding="utf-8"))
                    else:
                        await route.abort()

                await pg.route("**/*", _route)
                await pg.goto("http://127.0.0.1:8000/")
                await pg.evaluate("loadPendingQuestions()")
                await pg.wait_for_selector("#answer-input-251126034129")

                # Trigger Save & Re-Apply Now -> HTTP 409 -> immediate UI transition to Needs Review
                await pg.fill("#answer-input-251126034129", "No PF")
                await pg.click("button:has-text('Save & Re-Apply Now')")
                await pg.wait_for_timeout(250)

                txt = await pg.locator("#pending-questions-list").inner_text()
                self.assertIn("Needs Review (Non-Retryable)", txt)
                self.assertNotIn("Save & Re-Apply Now", txt)
                self.assertIn("Dismiss", txt)
                await b.close()

        asyncio.run(_ui())

    def test_65_phase244_10_adversarial_future_ts_polling_race_and_refresh_error(self):
        from datetime import datetime, timedelta, timezone
        from datetime import timezone
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.core.profile_repository import ProfileRepository

        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                proof_dir = Path(tmp) / "proofs"
                proof_dir.mkdir(parents=True, exist_ok=True)
                eng = NaukriAutoApplyEngine(headless=True)
                eng.proof_dir = proof_dir
                ist = timezone(timedelta(hours=5, minutes=30))
                future_dt = (datetime.now(ist) + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
                fresh_dt = datetime.now(ist).strftime("%Y-%m-%d %H:%M:%S")
                jd_url = "https://www.naukri.com/job-listings-dot-net-developer-meera-hr-verticals-pune-2-to-4-years-251126034129"
                job_info = {
                    "job_id": "251126034129",
                    "title": "Dot Net Developer",
                    "company": "MNC Group",
                    "posted_by": "Meera Hr Verticals",
                    "account_digest": eng._hash_account_id("acct_meera_123"),
                    "url": jd_url,
                    "submission_action_at": (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat(),
                }

                async with async_playwright() as p:
                    b = await p.chromium.launch(headless=True)
                    ctx = await b.new_context()
                    pg = await ctx.new_page()
                    scenario = {"mode": "future_ts"}

                    async def _route(route):
                        url = route.request.url
                        m = scenario["mode"]
                        if "job-listings-" in url:
                            html = """<html><body>
                                <script>window.__INITIAL_STATE__={user:{profileId:"acct_meera_123"}};</script>
                                <div class="jd-header"><div>Posted by Avasyn IT Solution</div></div>
                                <div class="sidebar"><div>Posted by Sidebar Corp</div></div>
                                <button>Apply</button>
                            </body></html>"""
                            await route.fulfill(status=200, content_type="text/html", body=html)
                        elif "applyapi/v5/history" in url:
                            await route.fulfill(status=200, content_type="application/json", body=json.dumps({"applyDetails": [{"jobId": "251126034129", "jobTitle": "Dot Net Developer", "company": "Meera Hr Verticals"}]}))
                        elif "applyapi/v3/history-description" in url:
                            if m == "future_ts":
                                body = {"jobDetails": {"jobId": "251126034129"}, "status": [{"statusValue": "Applied", "dateTime": future_dt}]}
                            elif m == "conflicting_status":
                                body = {"jobDetails": {"jobId": "251126034129"}, "status": [{"statusValue": "Applied", "dateTime": fresh_dt}, {"statusValue": "Rejected", "dateTime": fresh_dt}]}
                            else:  # mismatched_q_vs_det_id
                                body = {"jobDetails": {"jobId": "999999999999"}, "status": [{"statusValue": "Applied", "dateTime": fresh_dt}]}
                            await route.fulfill(status=200, content_type="application/json", body=json.dumps(body))
                        elif "myapply/historypage" in url:
                            html = """<html><body><script>
                                window.__INITIAL_STATE__ = { user: { profileId: "acct_meera_123" } };
                                fetch('/cloudgateway-apply/whtma-services/v0/applyapi/v5/history?pageSize=10');
                                fetch('/cloudgateway-apply/whtma-services/v0/applyapi/v3/history-description?jobId=251126034129');
                            </script></body></html>"""
                            await route.fulfill(status=200, content_type="text/html", body=html)
                        else:
                            await route.abort()

                    await pg.route("**/*", _route)

                    # 1. Verify posted_by extraction & blacklist protection (not sidebar)
                    await pg.goto(jd_url)
                    pb = await eng._extract_jd_posted_by(pg)
                    self.assertEqual(pb, "Avasyn IT Solution")
                    self.assertTrue(ProfileRepository.is_company_excluded(pb, ["Avasyn IT Solution"]))

                    # 2. Reject future timestamp, conflicting statuses, and query/body jobId mismatch
                    for mode in ("future_ts", "conflicting_status", "mismatched_q_vs_det_id"):
                        scenario["mode"] = mode
                        ok, _shot, _reason = await eng._verify_submission_fallback(
                            pg, job_info=job_info, timestamp=f"t65_{mode}", pre_apply_verified=True
                        )
                        self.assertFalse(ok, f"Fallback unexpectedly succeeded for {mode}")

                    # 3. UI out-of-order polling race + HTTP 500 refresh error must preserve Needs Review
                    pg2 = await ctx.new_page()
                    index_path = Path(r"D:\JobBlitz\src\api\templates\index.html")
                    ui_mode = {"mode": "init", "race_seq": 0}
                    q_base = {
                        "job_id": "251126034129",
                        "title": "Dot Net Developer",
                        "company": "MNC Group",
                        "question": "Any PF Deduction in your current organisation?",
                        "choices": [],
                        "proof_screenshot_url": "/logs/diag.png",
                    }

                    async def _ui_route(route):
                        url = route.request.url
                        if url.endswith("/api/naukri/pending-questions"):
                            if ui_mode["mode"] == "init":
                                await route.fulfill(status=200, content_type="application/json", body=json.dumps({"questions": [{**q_base, "status": "pending_candidate_answer"}]}))
                            elif ui_mode["mode"] == "race":
                                ui_mode["race_seq"] += 1
                                if ui_mode["race_seq"] == 1:
                                    # Stale slow response arriving AFTER call 2
                                    await asyncio.sleep(0.35)
                                    await route.fulfill(status=200, content_type="application/json", body=json.dumps({"questions": [{**q_base, "status": "pending_candidate_answer"}]}))
                                else:
                                    await route.fulfill(status=200, content_type="application/json", body=json.dumps({"questions": [{**q_base, "status": "needs_review"}]}))
                            else:
                                await route.fulfill(status=500, content_type="application/json", body=json.dumps({"detail": "Transient DB error"}))
                        elif url.startswith("http://127.0.0.1:8000/api/"):
                            await route.fulfill(status=200, content_type="application/json", body="{}")
                        elif url == "http://127.0.0.1:8000/":
                            await route.fulfill(status=200, content_type="text/html", body=index_path.read_text(encoding="utf-8"))
                        else:
                            await route.abort()

                    await pg2.route("**/*", _ui_route)
                    await pg2.goto("http://127.0.0.1:8000/")
                    await pg2.wait_for_selector("#answer-input-251126034129")

                    ui_mode["mode"] = "race"
                    await pg2.evaluate("loadPendingQuestions(); setTimeout(() => loadPendingQuestions(), 30);")
                    await pg2.wait_for_timeout(550)
                    txt_race = await pg2.locator("#pending-questions-list").inner_text()
                    self.assertIn("Needs Review (Non-Retryable)", txt_race)
                    self.assertNotIn("Save & Re-Apply Now", txt_race)

                    # HTTP 500 refresh failure must NOT wipe existing Needs Review card
                    ui_mode["mode"] = "error500"
                    await pg2.evaluate("loadPendingQuestions()")
                    await pg2.wait_for_timeout(150)
                    txt_err = await pg2.locator("#pending-questions-list").inner_text()
                    self.assertIn("Needs Review (Non-Retryable)", txt_err)
                    await b.close()

        asyncio.run(_run())

    def test_66_phase244_10_1_gate2_blockers_and_ist_rollover(self):
        from datetime import datetime, timedelta, timezone
        from datetime import timezone
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine

        async def _run():
            with tempfile.TemporaryDirectory() as tmp:
                proof_dir = Path(tmp) / "proofs"
                proof_dir.mkdir(parents=True, exist_ok=True)
                eng = NaukriAutoApplyEngine(headless=True)
                eng.proof_dir = proof_dir
                ist = timezone(timedelta(hours=5, minutes=30))
                now_utc = datetime.now(timezone.utc)
                action_utc = now_utc - timedelta(seconds=10)
                jd_url = "https://www.naukri.com/job-listings-dot-net-developer-meera-hr-verticals-pune-2-to-4-years-251126034129"
                base_info = {
                    "job_id": "251126034129",
                    "title": "Dot Net Developer",
                    "company": "MNC Group",
                    "posted_by": "Meera Hr Verticals",
                    "account_digest": eng._hash_account_id("acct_owner_1"),
                    "url": jd_url,
                    "attempt_started_at": (action_utc - timedelta(minutes=2)).isoformat(),
                    "submission_action_at": action_utc.isoformat(),
                }

                async with async_playwright() as p:
                    b = await p.chromium.launch(headless=True)
                    ctx = await b.new_context()
                    pg = await ctx.new_page()
                    state = {"case": "pre_click_60s"}

                    async def _route(route):
                        url = route.request.url
                        c = state["case"]
                        if "job-listings-" in url:
                            await route.fulfill(status=200, content_type="text/html", body='<html><body><script>window.__INITIAL_STATE__={user:{profileId:"acct_owner_1"}};</script><button>Apply</button></body></html>')
                        elif "applyapi/v5/history" in url:
                            await route.fulfill(status=200, content_type="application/json", body=json.dumps({"applyDetails": [{"jobId": "251126034129", "jobTitle": "Dot Net Developer", "company": "Meera Hr Verticals"}]}))
                        elif "applyapi/v3/history-description" in url:
                            if c == "pre_click_60s":
                                dt = (action_utc - timedelta(seconds=60)).astimezone(ist).strftime("%Y-%m-%d %H:%M:%S")
                            elif c == "pre_action_1s":
                                dt = (action_utc - timedelta(seconds=1)).astimezone(ist).strftime("%Y-%m-%d %H:%M:%S")
                            elif c == "near_future_2m":
                                dt = (now_utc + timedelta(minutes=2)).astimezone(ist).strftime("%Y-%m-%d %H:%M:%S")
                            elif c == "date_only":
                                dt = "09 Dec '26"
                            elif c == "ist_rollover":
                                dt = "2026-12-10 00:00:02"
                            else:
                                dt = now_utc.astimezone(ist).strftime("%Y-%m-%d %H:%M:%S")
                            await route.fulfill(status=200, content_type="application/json", body=json.dumps({"jobDetails": {"jobId": "251126034129"}, "status": [{"statusValue": "Applied", "dateTime": dt}]}))
                        elif "myapply/historypage" in url:
                            if c == "account_changed":
                                acct_js = 'window.__INITIAL_STATE__ = { user: { profileId: "acct_other_2" } };'
                            elif c == "missing_acct":
                                acct_js = ""
                            else:
                                acct_js = 'window.__INITIAL_STATE__ = { user: { profileId: "acct_owner_1" } };'
                            html = f"""<html><body><div class="nI-gNb-drawer">User</div><script>
                                {acct_js}
                                fetch('/cloudgateway-apply/whtma-services/v0/applyapi/v5/history?pageSize=10');
                                fetch('/cloudgateway-apply/whtma-services/v0/applyapi/v3/history-description?jobId=251126034129');
                            </script></body></html>"""
                            await route.fulfill(status=200, content_type="text/html", body=html)
                        else:
                            await route.abort()

                    await pg.route("**/*", _route)

                    # 1. All unsafe cases must be rejected
                    for case in ("pre_click_60s", "pre_action_1s", "near_future_2m", "date_only", "account_changed", "missing_acct"):
                        state["case"] = case
                        ok, _shot, reason = await eng._verify_submission_fallback(
                            pg, job_info=base_info, timestamp=f"t66_{case}", pre_apply_verified=True
                        )
                        self.assertFalse(ok, f"Expected rejection for {case}, got ok=True ({reason})")

                    # Missing expected account_digest in job_info must also reject
                    no_acct_info = {**base_info, "account_digest": ""}
                    state["case"] = "valid"
                    ok_no, _shot, reason_no = await eng._verify_submission_fallback(
                        pg, job_info=no_acct_info, timestamp="t66_no_acct", pre_apply_verified=True
                    )
                    self.assertFalse(ok_no)
                    self.assertEqual(reason_no, "missing_account_identity")

                    # 2. IST midnight rollover (23:59:58 IST action -> 00:00:02 IST next day confirmation) must pass
                    state["case"] = "ist_rollover"
                    roll_action_utc = datetime(2026, 12, 9, 23, 59, 58, tzinfo=ist).astimezone(timezone.utc)
                    roll_now_utc = datetime(2026, 12, 10, 0, 0, 5, tzinfo=ist).astimezone(timezone.utc)
                    roll_info = {**base_info, "submission_action_at": roll_action_utc.isoformat()}
                    real_dt = datetime
                    with patch("src.automation.naukri_apply_engine.datetime") as mock_dt:
                        mock_dt.now.return_value = roll_now_utc
                        mock_dt.strptime.side_effect = real_dt.strptime
                        mock_dt.fromisoformat.side_effect = real_dt.fromisoformat
                        ok_roll, _shot, src_roll = await eng._verify_submission_fallback(
                            pg, job_info=roll_info, timestamp="t66_roll", pre_apply_verified=True
                        )
                    self.assertTrue(ok_roll)
                    self.assertEqual(src_roll, "myapply_history_api")

                    # 3. Real dashboard API fetch path (no __INITIAL_STATE__, requires appid=107/systemid=Naukri headers) + >5s future rejection
                    pg_api = await ctx.new_page()
                    api_case = {"future_6s": False}

                    async def _route_api(route):
                        url = route.request.url
                        if "users/self/dashboard" in url:
                            hdrs = route.request.headers
                            if hdrs.get("appid") == "107" and hdrs.get("systemid") == "Naukri":
                                await route.fulfill(status=200, content_type="application/json", body=json.dumps({"dashBoard": {"profileId": "acct_api_real_789"}}))
                            else:
                                await route.fulfill(status=400, content_type="application/json", body="{}")
                        elif "job-listings-" in url:
                            await route.fulfill(status=200, content_type="text/html", body="<html><body><button>Apply</button></body></html>")
                        elif "applyapi/v5/history" in url:
                            await route.fulfill(status=200, content_type="application/json", body=json.dumps({"applyDetails": [{"jobId": "251126034129", "jobTitle": "Dot Net Developer", "company": "Meera Hr Verticals"}]}))
                        elif "applyapi/v3/history-description" in url:
                            offset = timedelta(seconds=10) if api_case["future_6s"] else timedelta(seconds=0)
                            dt = (datetime.now(ist) + offset).strftime("%Y-%m-%d %H:%M:%S")
                            await route.fulfill(status=200, content_type="application/json", body=json.dumps({"jobDetails": {"jobId": "251126034129"}, "status": [{"statusValue": "Applied", "dateTime": dt}]}))
                        elif "myapply/historypage" in url:
                            html = """<html><body><script>
                                fetch('/cloudgateway-apply/whtma-services/v0/applyapi/v5/history?pageSize=10');
                                fetch('/cloudgateway-apply/whtma-services/v0/applyapi/v3/history-description?jobId=251126034129');
                            </script></body></html>"""
                            await route.fulfill(status=200, content_type="text/html", body=html)
                        else:
                            await route.abort()

                    await pg_api.route("**/*", _route_api)
                    await pg_api.goto(jd_url)
                    acct_dig = await eng._capture_authenticated_account_digest(pg_api)
                    self.assertEqual(acct_dig, eng._hash_account_id("acct_api_real_789"))
                    api_info = {**base_info, "account_digest": acct_dig, "submission_action_at": (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()}
                    api_case["future_6s"] = True
                    ok_f10, _shot, _r = await eng._verify_submission_fallback(pg_api, job_info=api_info, timestamp="t66_f10", pre_apply_verified=True)
                    self.assertFalse(ok_f10)
                    api_case["future_6s"] = False
                    ok_ok, _shot, src_ok = await eng._verify_submission_fallback(pg_api, job_info=api_info, timestamp="t66_ok", pre_apply_verified=True)
                    self.assertTrue(ok_ok)
                    self.assertEqual(src_ok, "myapply_history_api")
                    await b.close()

        asyncio.run(_run())

    def test_67_phase244_11_requeue_production_shape_and_concurrency(self):
        """Reproduce 380 queued + 233 deferred + Meera duplicate/uncertain conflict and verify concurrent safety."""
        from concurrent.futures import ThreadPoolExecutor
        from src.core.db.engine import get_session
        from src.core.db.models import ApplicationRecord, JobQueueItem

        other_uid = "other_user_isolation_67"
        with get_session(immediate=True) as s:
            for i in range(380):
                s.add(JobQueueItem(
                    user_id=self.uid, job_id=f"q_{i}", portal="naukri", source_workflow="batch_apply",
                    title=f"Q {i}", company="Co", url=f"https://www.naukri.com/job-listings-q-{i}",
                    location="Pune", payload_json={"job_id": f"q_{i}", "dry_run": False},
                    status="queued", priority=100,
                ))
            for i in range(231):
                s.add(JobQueueItem(
                    user_id=self.uid, job_id=f"d_{i}", portal="naukri", source_workflow="batch_apply",
                    title=f"D {i}", company="Co", url=f"https://www.naukri.com/job-listings-d-{i}",
                    location="Pune", payload_json={"job_id": f"d_{i}", "dry_run": False},
                    status="deferred", priority=50, last_error="Temporarily deferred",
                ))
            # Active leased conflict for d_0
            s.add(JobQueueItem(
                user_id=self.uid, job_id="d_0", portal="naukri", source_workflow="batch_apply",
                title="D 0 leased", company="Co", url="https://www.naukri.com/job-listings-d-0",
                location="Pune", payload_json={"job_id": "d_0", "dry_run": False},
                status="leased", priority=90, lease_owner="worker-1",
            ))
            # Duplicate deferred row for d_1
            s.add(JobQueueItem(
                user_id=self.uid, job_id="d_1", portal="naukri", source_workflow="resolve_question",
                title="D 1 dup", company="Co", url="https://www.naukri.com/job-listings-d-1",
                location="Pune", payload_json={"job_id": "d_1", "dry_run": False},
                status="deferred", priority=40,
            ))
            # Meera 251126034129 shape: two deferred rows + one uncertain queue + uncertain application (pending dismissed)
            s.add(JobQueueItem(
                user_id=self.uid, job_id="251126034129", portal="naukri", source_workflow="direct_apply",
                title="", company="", url="https://www.naukri.com/job-listings-dot-net-251126034129",
                location="Pune", payload_json={"job_id": "251126034129", "dry_run": False},
                status="deferred", priority=80, last_error="Paused: Question 1",
            ))
            s.add(JobQueueItem(
                user_id=self.uid, job_id="251126034129", portal="naukri", source_workflow="resolve_question",
                title="Dot Net Developer", company="MNC Group", url="https://www.naukri.com/job-listings-dot-net-251126034129",
                location="Pune", payload_json={"job_id": "251126034129", "dry_run": False},
                status="deferred", priority=80, last_error="Paused: Question 2",
            ))
            s.add(JobQueueItem(
                user_id=self.uid, job_id="251126034129", portal="naukri", source_workflow="resolve_question",
                title="Dot Net Developer", company="MNC Group", url="https://www.naukri.com/job-listings-dot-net-251126034129",
                location="Pune", payload_json={"job_id": "251126034129", "dry_run": False},
                status="uncertain", priority=80, last_error="Drawer disappeared",
            ))
            s.add(ApplicationRecord(
                user_id=self.uid, job_id="251126034129", portal="naukri",
                title="Dot Net Developer", company="MNC Group", url="https://www.naukri.com/job-listings-dot-net-251126034129",
                location="Pune", status="uncertain", uncertain=True, dry_run=False,
                extra_json={"attempt_state": "submission_attempted"},
            ))
            # User isolation fixture
            s.add(JobQueueItem(
                user_id=other_uid, job_id="d_2", portal="naukri", source_workflow="batch_apply",
                title="Other User", company="Co", url="https://www.naukri.com/job-listings-other",
                location="Pune", payload_json={"job_id": "d_2", "dry_run": False},
                status="deferred", priority=50,
            ))

        def _worker(_idx):
            return requeue_deferred_jobs(self.uid, max_queue_backlog=1000, dry_run=None, portal="naukri")

        with ThreadPoolExecutor(max_workers=4) as ex:
            counts = list(ex.map(_worker, range(4)))
        self.assertEqual(sum(counts), 230)  # d_1..d_230 promoted once; d_0 leased & Meera blocked
        self.assertEqual(requeue_deferred_jobs(self.uid, max_queue_backlog=1000, dry_run=None, portal="naukri"), 0)

        with get_session() as s:
            meera_q = s.query(JobQueueItem).filter_by(user_id=self.uid, job_id="251126034129").order_by(JobQueueItem.id.asc()).all()
            self.assertEqual([r.status for r in meera_q], ["skipped", "skipped", "uncertain"])
            self.assertEqual([r.source_workflow for r in meera_q], ["direct_apply", "resolve_question", "resolve_question"])
            meera_app = s.query(ApplicationRecord).filter_by(user_id=self.uid, job_id="251126034129").one()
            self.assertEqual(meera_app.status, "uncertain")
            self.assertTrue(meera_app.uncertain)
            d0_rows = s.query(JobQueueItem).filter_by(user_id=self.uid, job_id="d_0").all()
            self.assertEqual(sorted(r.status for r in d0_rows), ["leased", "skipped"])
            other_row = s.query(JobQueueItem).filter_by(user_id=other_uid, job_id="d_2").one()
            self.assertEqual(other_row.status, "deferred")

    def test_68_phase244_11_eligibility_modes_and_scheduler_pause(self):
        """Verify dry-run->live, temporary skips, retry policy, ON HOLD portals, and scheduler pause on integrity error."""
        from src.core.db.engine import get_session
        from src.core.db.models import ApplicationRecord, JobQueueItem
        from src.core.db.store import save_cron_state
        from src.automation.hourly_apply_cron import HourlyApplyCron
        from src.api.main import _execute_scrape_and_apply

        with get_session(immediate=True) as s:
            # 1. Dry-run completed should NOT block live deferred, DOES block dry-run deferred
            s.add(ApplicationRecord(user_id=self.uid, job_id="dry_to_live", portal="naukri", title="T", company="C", url="u", location="Pune", status="applied", dry_run=True))
            s.add(JobQueueItem(user_id=self.uid, job_id="dry_to_live", portal="naukri", source_workflow="batch_apply", title="T", company="C", url="u", location="Pune", payload_json={"dry_run": False}, status="deferred", priority=50))
            # 2. Confirmed live blocks
            s.add(ApplicationRecord(user_id=self.uid, job_id="live_done", portal="naukri", title="T", company="C", url="u", location="Pune", status="applied", dry_run=False))
            s.add(JobQueueItem(user_id=self.uid, job_id="live_done", portal="naukri", source_workflow="batch_apply", title="T", company="C", url="u", location="Pune", payload_json={"dry_run": False}, status="deferred", priority=50))
            # 3. Historical skipped does NOT blanket-block
            s.add(ApplicationRecord(user_id=self.uid, job_id="hist_skip", portal="naukri", title="T", company="C", url="u", location="Pune", status="skipped", dry_run=False))
            s.add(JobQueueItem(user_id=self.uid, job_id="hist_skip", portal="naukri", source_workflow="batch_apply", title="T", company="C", url="u", location="Pune", payload_json={"dry_run": False}, status="deferred", priority=50))
            # 4. Retryable failed (retry_count=1 < 3) allowed; exhausted (retry_count=3) blocked
            s.add(ApplicationRecord(user_id=self.uid, job_id="retry_ok", portal="naukri", title="T", company="C", url="u", location="Pune", status="failed", retry_count=1, dry_run=False))
            s.add(JobQueueItem(user_id=self.uid, job_id="retry_ok", portal="naukri", source_workflow="batch_apply", title="T", company="C", url="u", location="Pune", payload_json={"dry_run": False}, status="deferred", priority=50))
            s.add(ApplicationRecord(user_id=self.uid, job_id="retry_max", portal="naukri", title="T", company="C", url="u", location="Pune", status="failed", retry_count=3, dry_run=False))
            s.add(JobQueueItem(user_id=self.uid, job_id="retry_max", portal="naukri", source_workflow="batch_apply", title="T", company="C", url="u", location="Pune", payload_json={"dry_run": False}, status="deferred", priority=50, max_attempts=3))

        promoted = requeue_deferred_jobs(self.uid, max_queue_backlog=100, dry_run=False, portal="naukri")
        self.assertEqual(promoted, 3)  # dry_to_live, hist_skip, retry_ok
        with get_session() as s:
            statuses = {r.job_id: r.status for r in s.query(JobQueueItem).filter_by(user_id=self.uid).all()}
            self.assertEqual(statuses["dry_to_live"], "queued")
            self.assertEqual(statuses["hist_skip"], "queued")
            self.assertEqual(statuses["retry_ok"], "queued")
            self.assertEqual(statuses["live_done"], "skipped")
            self.assertEqual(statuses["retry_max"], "skipped")

        # Persisted 5-portal cron_state is sanitized to Naukri-only in Live mode
        save_cron_state(self.uid, {
            "is_running": False, "dry_run": False,
            "active_portals": ["naukri", "cutshort", "indeed", "wellfound", "hirist"],
            "total_cycles": 43,
        })
        cron = HourlyApplyCron()
        self.assertEqual(cron.active_portals, ["naukri"])

        # Queue integrity error pauses Autopilot without incrementing total_cycles or sending email
        from unittest.mock import AsyncMock
        from sqlalchemy.exc import IntegrityError
        async def _run_cron_pause():
            cron.is_running = True
            cron.next_run = None
            with patch.object(cron, "run_single_cycle", side_effect=IntegrityError("stmt", {}, Exception("UNIQUE constraint failed: job_queue.user_id, job_queue.job_id"))), \
                 patch.object(cron, "_send_email_report", new=AsyncMock()) as m_mail:
                await cron._cron_loop()
            self.assertFalse(cron.is_running)
            self.assertEqual(cron.total_cycles, 43)
            self.assertEqual(cron.last_cycle_status, "paused_error")
            self.assertIn("Queue integrity error", cron.last_cycle_error or "")
            self.assertNotIn("UNIQUE constraint", cron.last_cycle_error or "")
            m_mail.assert_not_awaited()
            cron_reloaded = HourlyApplyCron()
            self.assertEqual(cron_reloaded.last_cycle_status, "paused_error")
            self.assertEqual(cron_reloaded.total_cycles, 43)

        asyncio.run(_run_cron_pause())

        # Autopilot live mode enforces ON HOLD on secondary portals
        async def _run_autopilot_hold():
            from src.automation.hourly_apply_cron import _execute_scraper_cycle
            res = await _execute_scraper_cycle(dry_run=False, portals=["cutshort"])
            self.assertEqual(res["portal_results"]["cutshort"]["status"], "disabled_on_hold")
        asyncio.run(_run_autopilot_hold())

    def test_69_phase244_11_browser_batch_500_scheduler_and_portals(self):
        """Real-browser test for Naukri-only default portal, HTTP 500 sanitized reset, and paused_error cron UI."""
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        html_path = Path(__file__).resolve().parent.parent / "src" / "api" / "templates" / "index.html"
        html_body = html_path.read_text(encoding="utf-8")

        async def _run():
            async with async_playwright() as p:
                b = await p.chromium.launch(headless=True)
                pg = await b.new_page()
                async def _route(route):
                    url = route.request.url
                    if url == "https://jobblitz.local/":
                        await route.fulfill(status=200, content_type="text/html", body=html_body)
                    elif "/api/cron/status" in url:
                        await route.fulfill(status=200, content_type="application/json", body=json.dumps({
                            "scheduler_enabled": False, "is_running": False, "total_cycles": 43,
                            "dry_run": False, "apply_limit": 25,
                            "last_cycle_status": "paused_error",
                            "last_cycle_error": "Queue integrity error (ref: abcd123456). Autopilot paused.",
                        }))
                    elif "/api/multi-portal/scrape-and-apply" in url:
                        await route.fulfill(status=500, content_type="application/json", body=json.dumps({
                            "status": "error", "error_code": "queue_integrity_error",
                            "correlation_id": "abcd123456",
                            "message": "Operation failed safely (queue_integrity_error, ref: abcd123456). Please review server logs or try again later.",
                        }))
                    elif url.startswith("https://jobblitz.local/api/"):
                        await route.fulfill(status=200, content_type="application/json", body="{}")
                    else:
                        await route.abort()

                await pg.route("**/*", _route)
                alerts = []
                pg.on("dialog", lambda d: (alerts.append(d.message), asyncio.create_task(d.accept())))
                await pg.goto("https://jobblitz.local/")
                await pg.wait_for_selector("#portal-naukri")

                # Default portal selection: Naukri only
                self.assertTrue(await pg.is_checked("#portal-naukri"))
                for sec in ("cutshort", "indeed", "wellfound", "hirist"):
                    self.assertFalse(await pg.is_checked(f"#portal-{sec}"))

                # Paused scheduler status badge
                await pg.evaluate("fetchCronStatus()")
                self.assertEqual((await pg.locator("#cron-status-badge").inner_text()).strip(), "Paused (Cycle Error)")
                self.assertEqual((await pg.locator("#hero-stat-autopilot").inner_text()).strip(), "Paused (Cycle Error)")

                # Batch HTTP 500 resets badge, spinner, and button and hides raw SQL
                await pg.evaluate("runAutonomousScrapeAndApply()")
                await asyncio.sleep(0.3)
                self.assertEqual((await pg.locator("#scrape-cycle-badge").inner_text()).strip(), "Cycle Failed")
                self.assertFalse(await pg.locator("#btn-run-scrape-apply").is_disabled())
                prog_txt = await pg.locator("#scrape-progress-items").inner_text()
                self.assertIn("queue_integrity_error", prog_txt)
                self.assertNotIn("UNIQUE constraint", prog_txt)
                self.assertNotIn("fa-spin", await pg.locator("#scrape-progress-items").inner_html())

                # Live mode toggle unchecks and disables ON HOLD secondary portals
                await pg.evaluate("toggleLiveMode()")
                for sec in ("cutshort", "indeed", "wellfound", "hirist"):
                    self.assertFalse(await pg.is_checked(f"#portal-{sec}"))
                    self.assertTrue(await pg.is_disabled(f"#portal-{sec}"))
                await b.close()

        asyncio.run(_run())

    def test_70_phase244_11_concurrent_batch_autopilot_and_onhold_enforcement(self):
        """Adversarial test: concurrent Batch+Autopilot lease ownership, mixed queue ops, and Run Now/Batch ON HOLD."""
        from concurrent.futures import ThreadPoolExecutor
        from fastapi.testclient import TestClient
        from src.api.main import app
        from src.automation.apply_cycle_helper import execute_leased_apply_cycle
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.core.db.engine import get_session
        from src.core.db.models import ApplicationRecord, JobQueueItem
        from src.core.db.store import claim_next_job, complete_job_lease, enqueue_jobs_bulk

        # 1. Mixed concurrent requeue + enqueue + claim + complete across threads
        with get_session(immediate=True) as s:
            for i in range(6):
                s.add(JobQueueItem(
                    user_id=self.uid, job_id=f"mix_{i}", portal="naukri", source_workflow="batch_apply",
                    title=f"Mix {i}", company="Co", url=f"https://www.naukri.com/job-listings-mix-{i}",
                    location="Pune", payload_json={"job_id": f"mix_{i}", "dry_run": False},
                    status="deferred", priority=50 + i,
                ))

        def _op_requeue():
            return requeue_deferred_jobs(self.uid, max_queue_backlog=100, dry_run=False, portal="naukri")

        def _op_enqueue():
            return enqueue_jobs_bulk(
                self.uid,
                [{"job_id": f"new_{i}", "title": f"New {i}", "company": "Co", "url": f"https://www.naukri.com/job-listings-new-{i}", "location": "Pune"} for i in range(4)],
                portal="naukri", source_workflow="autopilot", dry_run=False, max_queue_backlog=100,
            )

        def _op_claim_complete(worker_name):
            claimed = claim_next_job(self.uid, worker_id=worker_name, portal="naukri", dry_run=False)
            if claimed:
                complete_job_lease(self.uid, claimed["queue_id"], worker_name, final_status="completed", dry_run=False)
                return claimed["job_id"]
            return None

        with ThreadPoolExecutor(max_workers=4) as ex:
            f1 = ex.submit(_op_requeue)
            f2 = ex.submit(_op_enqueue)
            f3 = ex.submit(_op_claim_complete, "w_a")
            f4 = ex.submit(_op_claim_complete, "w_b")
            f1.result(); f2.result(); c1 = f3.result(); c2 = f4.result()
        if c1 and c2:
            self.assertNotEqual(c1, c2)

        # 2. Full Batch + Autopilot concurrent execution with distinct job ownership & no duplicate submissions
        submitted_jids = []
        shared_ledger = {}
        jobs_pool = [
            {"job_id": f"conc_{i}", "title": f"Role {i}", "company": f"Co {i}", "url": f"https://www.naukri.com/job-listings-conc-{i}", "location": "Pune"}
            for i in range(4)
        ]

        async def _run_batch_autopilot():
            async def _fake_apply(job):
                await asyncio.sleep(0.05)
                submitted_jids.append(job["job_id"])
                return {"status": "applied", "path": "path_1_easy_apply", "dry_run": False, "uncertain": False}

            def _fake_record(jid, entry):
                shared_ledger[jid] = entry
                return shared_ledger

            async def _fake_exec(workflow_name, pool):
                return await execute_leased_apply_cycle(
                    apply_queue=list(pool),
                    ledger=shared_ledger,
                    portal="naukri",
                    source_workflow=workflow_name,
                    dry_run=False,
                    excluded_companies=[],
                    apply_fn=_fake_apply,
                    record_fn=_fake_record,
                    delay_seconds=0.0,
                    bypass_quota_guard=True,
                )
            (res_batch, _), (res_auto, _) = await asyncio.gather(
                _fake_exec("batch_apply", jobs_pool),
                _fake_exec("autopilot", jobs_pool),
            )
            self.assertEqual(len(res_batch) + len(res_auto), 4)
            self.assertEqual(len(submitted_jids), 4)
            self.assertEqual(len(set(submitted_jids)), 4)

        asyncio.run(_run_batch_autopilot())

        # 3. Verify Run Now + Batch Live ON HOLD enforcement via FastAPI routes
        import uuid as _uuid
        client = TestClient(app)
        reg = client.post("/api/auth/register", json={"email": f"rev70_{_uuid.uuid4().hex[:6]}@example.com", "password": "Password123!@#", "name": "Rev User"})
        self.assertEqual(reg.status_code, 200, reg.text)
        r_now = client.post("/api/cron/run-now?dry_run=false&portals=cutshort")
        self.assertEqual(r_now.status_code, 200)
        self.assertEqual(r_now.json()["summary"]["portal_results"]["cutshort"]["status"], "disabled_on_hold")
        r_batch = client.post("/api/multi-portal/scrape-and-apply", json={"portals": ["cutshort"], "limit": 1, "max_age_days": 30, "location": "Pune", "dry_run": False})
        self.assertEqual(r_batch.status_code, 200)
        self.assertEqual(r_batch.json()["portal_results"]["cutshort"]["status"], "disabled_on_hold")
        self.assertEqual(r_batch.json()["jobs_targeted"], 0)

    def test_71_phase244_12_chatbot_readiness_intro_and_typing(self):
        """Real-browser test: wait for typing indicator to clear, skip intro bubbles, and answer genuine profile question."""
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.core.profile_repository import ProfileRepository
        ProfileRepository().add_qa_answer("How many years of experience do you have in C#?", "2 years")
        eng = NaukriAutoApplyEngine(headless=True)
        self.assertTrue(eng._is_non_question_intro_text("Hi Candidate! we request you to take a couple of minutes to update your profile."))
        self.assertTrue(eng._is_non_question_intro_text("This helps us to recommend better jobs for you and an updated profile receives higher recruiter actions."))
        self.assertFalse(eng._is_non_question_intro_text("Update your current notice period"))
        self.assertFalse(eng._is_non_question_intro_text("How many years of experience do you have in C#?"))

        html_doc = """<!doctype html><html><body>
        <div class="chatbot_Drawer">
          <div class="botMsg msg"><span>Hi Candidate! we request you to take a couple of minutes to update your profile.</span></div>
          <div class="botMsg msg"><span>This helps us to recommend better jobs for you and an updated profile receives higher recruiter actions.</span></div>
          <div class="botMsg msg botTyping" id="dots"><span>••••</span></div>
          <input id="ans" type="text" placeholder="e.g: 1 year" />
          <button id="saveBtn" disabled>Save</button>
        </div>
        <script>
          const ans = document.getElementById('ans');
          const saveBtn = document.getElementById('saveBtn');
          ans.addEventListener('input', () => { saveBtn.disabled = !ans.value.trim(); });
          saveBtn.addEventListener('click', () => {
            document.querySelector('.chatbot_Drawer').remove();
            const ok = document.createElement('div');
            ok.className = 'apply-message';
            ok.innerText = 'Applied successfully';
            document.body.appendChild(ok);
          });
          setTimeout(() => {
            const dots = document.getElementById('dots');
            if (dots) dots.remove();
            const q = document.createElement('div');
            q.className = 'botMsg msg';
            q.innerHTML = '<span>How many years of experience do you have in C#?</span>';
            document.querySelector('.chatbot_Drawer').insertBefore(q, ans);
          }, 900);
        </script>
        </body></html>"""

        async def _run():
            async with async_playwright() as p:
                b = await p.chromium.launch(headless=True)
                pg = await b.new_page()
                await pg.route("https://www.naukri.com/**", lambda r: r.fulfill(status=200, content_type="text/html", body=html_doc))
                await pg.goto("https://www.naukri.com/job-listings-software-developer-141226016227")
                res = await eng._execute_path_2_questionnaire(
                    pg, dry_run=False, is_dubai=False, timestamp="t71",
                    job_info={"job_id": "141226016227", "title": "Software developer", "company": "Persistent", "url": "https://www.naukri.com/job-listings-software-developer-141226016227"},
                )
                self.assertEqual(res["status"], "applied", res)
                self.assertEqual(res["questions_answered"][0]["question"], "How many years of experience do you have in C#?")
                await b.close()

        asyncio.run(_run())

    def test_72_phase244_12_readiness_timeout_and_drawer_replacement(self):
        """Real-browser test: bounded timeout on intro-only/typing-stuck drawer and safe re-resolution on drawer replacement."""
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.core.profile_repository import ProfileRepository
        ProfileRepository().add_qa_answer("Are you currently residing in Pune?", "Yes")
        eng = NaukriAutoApplyEngine(headless=True)

        intro_only_html = """<!doctype html><html><body>
        <div class="chatbot_Drawer">
          <div class="botMsg msg"><span>Hi Candidate! we request you to take a couple of minutes to update your profile.</span></div>
          <div class="botMsg msg"><span>This helps us to recommend better jobs for you and an updated profile receives higher recruiter actions.</span></div>
          <div class="botMsg msg botTyping"><span>••••</span></div>
          <input type="text" placeholder="e.g: 1 year" />
          <button disabled>Save</button>
        </div></body></html>"""

        replace_html = """<!doctype html><html><body>
        <div class="chatbot_Drawer" id="d1">
          <div class="botMsg msg"><span>Hi Candidate! we request you to take a couple of minutes to update your profile.</span></div>
          <div class="botMsg msg botTyping"><span>••••</span></div>
          <input type="text" />
        </div>
        <script>
          setTimeout(() => {
            const d1 = document.getElementById('d1');
            if (d1) d1.remove();
            const d2 = document.createElement('div');
            d2.className = 'chatbot_Drawer';
            d2.innerHTML = `
              <div class="botMsg msg"><span>Are you currently residing in Pune?</span></div>
              <label class="ssrc__label"><input type="radio" name="pune" value="Yes" />Yes</label>
              <label class="ssrc__label"><input type="radio" name="pune" value="No" />No</label>
              <button id="save2">Save</button>`;
            document.body.appendChild(d2);
            document.getElementById('save2').addEventListener('click', () => {
              d2.remove();
              const ok = document.createElement('div');
              ok.className = 'apply-message';
              ok.innerText = 'Applied successfully';
              document.body.appendChild(ok);
            });
          }, 700);
        </script></body></html>"""

        async def _run():
            async with async_playwright() as p:
                b = await p.chromium.launch(headless=True)
                pg = await b.new_page()
                await pg.route("https://www.naukri.com/intro-stuck", lambda r: r.fulfill(status=200, content_type="text/html", body=intro_only_html))
                await pg.route("https://www.naukri.com/replace-drawer", lambda r: r.fulfill(status=200, content_type="text/html", body=replace_html))

                # 1. Timeout on typing/intro-only never guesses or submits
                await pg.goto("https://www.naukri.com/intro-stuck")
                orig_wait = eng._wait_for_questionnaire_step_ready
                async def _fast_timeout(page_arg, **kwargs):
                    kwargs["timeout_s"] = 0.6
                    return await orig_wait(page_arg, **kwargs)
                with patch.object(eng, "_wait_for_questionnaire_step_ready", side_effect=_fast_timeout):
                    res_to = await eng._execute_path_2_questionnaire(pg, dry_run=False, is_dubai=False, timestamp="t72_to", job_info={"job_id": "141226016227"})
                self.assertEqual(res_to["status"], "failed")
                self.assertFalse(res_to["clicked_apply"])
                self.assertIn("timeout_typing", res_to["message"])
                self.assertTrue(res_to.get("proof_screenshot"))

                # 2. Drawer replacement re-resolves new drawer and completes
                await pg.goto("https://www.naukri.com/replace-drawer")
                res_rep = await eng._execute_path_2_questionnaire(
                    pg, dry_run=False, is_dubai=False, timestamp="t72_rep",
                    job_info={"job_id": "141226016227", "title": "Software developer", "company": "Persistent", "url": "https://www.naukri.com/replace-drawer"},
                )
                self.assertEqual(res_rep["status"], "applied", res_rep)
                self.assertEqual(res_rep["questions_answered"][0]["question"], "Are you currently residing in Pune?")
                await b.close()

        asyncio.run(_run())

    def test_73_phase244_12_adversarial_stale_prompt_and_typing_selector(self):
        """Adversarial real-browser test: multi-step delayed transition, typing-box wrapper non-interference, and imperative cues."""
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.core.profile_repository import ProfileRepository
        ProfileRepository().add_qa_answer("Are you currently residing in Pune?", "Yes")
        ProfileRepository().add_qa_answer("Update your total experience", "2 years")
        eng = NaukriAutoApplyEngine(headless=True)
        self.assertFalse(eng._is_non_question_intro_text("Update your total experience"))

        multi_step_html = """<!doctype html><html><body>
        <div class="chatbot_Drawer">
          <div class="botMsg msg"><span>Hi Candidate! we request you to take a couple of minutes to update your profile.</span></div>
          <div class="botMsg msg" id="q1"><span>Are you currently residing in Pune?</span></div>
          <div id="controls1">
            <label class="ssrc__label"><input type="radio" name="pune" value="Yes" />Yes</label>
            <label class="ssrc__label"><input type="radio" name="pune" value="No" />No</label>
          </div>
          <div class="typing-box" style="display:block"><input id="txt2" type="text" style="display:none" /></div>
          <button id="saveBtn">Save</button>
        </div>
        <script>
          let step = 1;
          document.getElementById('saveBtn').addEventListener('click', () => {
            if (step === 1) {
              step = 2;
              document.getElementById('controls1').style.display = 'none';
              const ind = document.createElement('div');
              ind.className = 'typing-indicator';
              ind.innerText = '....';
              document.querySelector('.chatbot_Drawer').appendChild(ind);
              setTimeout(() => {
                ind.remove();
                const q2 = document.createElement('div');
                q2.className = 'botMsg msg';
                q2.innerHTML = '<span>Update your total experience</span>';
                document.querySelector('.chatbot_Drawer').appendChild(q2);
                document.getElementById('txt2').style.display = 'inline-block';
              }, 600);
            } else {
              document.querySelector('.chatbot_Drawer').remove();
              const ok = document.createElement('div');
              ok.className = 'apply-message';
              ok.innerText = 'Applied successfully';
              document.body.appendChild(ok);
            }
          });
        </script></body></html>"""

        async def _run():
            async with async_playwright() as p:
                b = await p.chromium.launch(headless=True)
                pg = await b.new_page()
                await pg.route("https://www.naukri.com/**", lambda r: r.fulfill(status=200, content_type="text/html", body=multi_step_html))
                await pg.goto("https://www.naukri.com/job-listings-multi-141226016227")
                res = await eng._execute_path_2_questionnaire(
                    pg, dry_run=False, is_dubai=False, timestamp="t73",
                    job_info={"job_id": "141226016227", "title": "Software developer", "company": "Persistent", "url": "https://www.naukri.com/job-listings-multi-141226016227"},
                )
                self.assertEqual(res["status"], "applied", res)
                self.assertEqual([q["question"] for q in res["questions_answered"]], [
                    "Are you currently residing in Pune?",
                    "Update your total experience",
                ])
                await b.close()

        asyncio.run(_run())

    def test_74_phase244_13_profile_update_chatbot_vs_pre_submission_questionnaire(self):
        import asyncio
        import functools
        import http.server
        import socketserver
        import threading
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.submission_state import ATTEMPT_CONFIRMED, ATTEMPT_SUBMITTED_UNCONFIRMED

        html_a1 = """<!doctype html><html><body>
        <h1 class="jd-header-title">Software developer</h1>
        <div class="jd-header-comp-name"><a title="Persistent">Persistent</a></div>
        <button id="apply-button" onclick="
          this.style.display='none';
          document.getElementById('already-applied').style.display='inline-block';
          document.getElementById('drawer').style.display='block';
        ">Apply</button>
        <span id="already-applied" class="already-applied" style="display:none;">Applied</span>
        <div id="drawer" class="chatbot_Drawer" style="display:none;">
          <div class="botMsg"><span>Hi Aditya! we request you to spend 1-2 minutes to update your profile.</span></div>
          <div class="botMsg"><span>This helps us to recommend better jobs for you and an updated profile receives higher recruiter actions.</span></div>
          <div class="textAreaWrapper"><input type="text" placeholder="e.g. 1 year" /></div>
          <div class="sendMsg">Save</div>
        </div>
        </body></html>"""

        html_a2 = """<!doctype html><html><body>
        <h1 class="jd-header-title">Software developer</h1>
        <div class="jd-header-comp-name"><a title="Persistent">Persistent</a></div>
        <div id="drawer" class="chatbot_Drawer">
          <div class="botMsg"><span>Hi Aditya! we request you to spend 1-2 minutes to update your profile.</span></div>
          <div class="botMsg"><span>This helps us to recommend better jobs for you and an updated profile receives higher recruiter actions.</span></div>
          <div class="textAreaWrapper"><input type="text" placeholder="e.g. 1 year" /></div>
          <div class="sendMsg">Save</div>
        </div>
        </body></html>"""

        html_c = """<!doctype html><html><body>
        <h1 class="jd-header-title">Software developer</h1>
        <div class="jd-header-comp-name"><a title="Persistent">Persistent</a></div>
        <button id="apply-button" onclick="document.getElementById('drawer').style.display='block';">Apply</button>
        <div id="drawer" class="chatbot_Drawer" style="display:none;">
          <div class="botMsg"><span>Are you currently residing in Pune?</span></div>
          <label><input type="radio" name="q1" value="Yes" /> Yes</label>
          <label><input type="radio" name="q1" value="No" /> No</label>
          <button type="button" class="sendMsg" onclick="
            document.getElementById('drawer').style.display='none';
            document.getElementById('done-banner').style.display='block';
          ">Save</button>
        </div>
        <div id="done-banner" style="display:none;">Your application has been submitted successfully</div>
        </body></html>"""

        async def _run():
            from src.automation.naukri_scraper import NaukriJobScraper

            class _LiveBF:
                def __init__(self, pg):
                    self._pg = pg
                    self.context = pg.context
                async def init_session(self):
                    return self._pg.context, self._pg
                async def human_delay(self, *a, **k):
                    return None
                async def start(self):
                    return None
                async def create_page(self):
                    return self._pg
                async def close(self):
                    return None

            pages = {
                "141226016227": html_a1,
                "141226016228": html_a2,
                "141226016229": html_c,
            }

            async with async_playwright() as p:
                b = await p.chromium.launch(headless=True)
                ctx = await b.new_context()

                async def _handle_route(route):
                    req_url = route.request.url
                    for jid, html in pages.items():
                        if jid in req_url:
                            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
                            return
                    await route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body></body></html>")

                await ctx.route("https://www.naukri.com/**", _handle_route)
                page = await ctx.new_page()

                # A1: Easy Apply succeeds (#already-applied) + profile-update chatbot opens -> applied
                engine = NaukriAutoApplyEngine(headless=True, dry_run=False)
                url_a1 = "https://www.naukri.com/job-listings-software-developer-persistent-141226016227"
                with (
                    patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_LiveBF(page)),
                    patch.object(NaukriJobScraper, "check_session_health", return_value={"healthy": True}),
                    patch.object(engine, "check_page_authenticated", return_value={"healthy": True, "account_id": "acct_1"}),
                ):
                    res_a1 = await engine.apply_to_job(
                        url_a1, location="Pune", dry_run=False,
                        excluded_companies=[], job_info={"job_id": "141226016227", "title": "Software developer", "company": "Persistent"},
                    )
                self.assertEqual(res_a1["status"], "applied", res_a1)
                self.assertEqual(res_a1.get("attempt_state"), ATTEMPT_CONFIRMED, res_a1)

                # A2: Profile-update banner without #already-applied, WITH trusted fallback confirmation -> applied
                url_a2 = "https://www.naukri.com/job-listings-software-developer-persistent-141226016228"
                await page.goto(url_a2)
                with patch.object(
                    engine,
                    "_verify_submission_fallback",
                    new=AsyncMock(return_value=(True, None, "naukri_history_description")),
                ):
                    res_a2 = await engine._execute_path_2_questionnaire(
                        page, False, False, "20261219_220625",
                        job_info={
                            "job_id": "141226016228",
                            "job_url": url_a2,
                            "title": "Software developer",
                            "company": "Persistent",
                            "pre_apply_verified": True,
                            "submission_action_at": "2026-12-19T22:06:25+05:30",
                        },
                    )
                self.assertEqual(res_a2["status"], "applied", res_a2)
                self.assertEqual(res_a2.get("attempt_state"), ATTEMPT_CONFIRMED, res_a2)

                # B: Generic profile-update intro AFTER Apply click WITHOUT trusted confirmation -> NEVER infers applied, remains uncertain
                await page.goto(url_a2)
                with patch.object(
                    engine,
                    "_verify_submission_fallback",
                    new=AsyncMock(return_value=(False, None, "no_confirmed_match")),
                ):
                    res_b = await engine._execute_path_2_questionnaire(
                        page, False, False, "20261219_220625",
                        job_info={
                            "job_id": "141226016228",
                            "job_url": url_a2,
                            "title": "Software developer",
                            "company": "Persistent",
                            "pre_apply_verified": True,
                            "submission_action_at": "2026-12-19T22:06:25+05:30",
                        },
                    )
                self.assertNotEqual(res_b["status"], "applied", res_b)
                self.assertEqual(res_b["status"], "uncertain", res_b)
                self.assertTrue(res_b.get("uncertain"), res_b)
                self.assertEqual(res_b.get("attempt_state"), ATTEMPT_SUBMITTED_UNCONFIRMED, res_b)

                # C: Genuine pre-submission questionnaire still enters Path 2 and answers
                url_c = "https://www.naukri.com/job-listings-software-developer-persistent-141226016229"
                with (
                    patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_LiveBF(page)),
                    patch.object(NaukriJobScraper, "check_session_health", return_value={"healthy": True}),
                    patch.object(engine, "check_page_authenticated", return_value={"healthy": True, "account_id": "acct_1"}),
                ):
                    res_c = await engine.apply_to_job(
                        url_c, location="Pune", dry_run=False,
                        excluded_companies=[], job_info={"job_id": "141226016229", "title": "Software developer", "company": "Persistent"},
                    )
                self.assertEqual(res_c["status"], "needs_user_answer", res_c)
                self.assertEqual(res_c.get("missing_question"), "Are you currently residing in Pune?", res_c)

                await b.close()
        asyncio.run(_run())

    def test_75_phase244_13_block_classification_and_manual_dismissed_retry(self):
        import src.core.locks
        from unittest.mock import AsyncMock
        from src.automation.apply_cycle_helper import filter_unapplied_jobs
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.core.db.models import JobQueueItem
        from src.core.db.engine import get_session
        from src.core.db.store import (
            classify_job_block_status,
            delete_pending_question,
            load_applications,
            upsert_application,
            upsert_pending_question,
        )

        client, uid = self._authed_client()

        # 1. Truthful classify_job_block_status() across all states
        with patch("src.core.locks.is_shutting_down", return_value=True):
            st, _ = classify_job_block_status(uid, "9900000751", dry_run=False)
            self.assertEqual(st, "shutdown")

        with get_session() as session:
            session.add(JobQueueItem(
                user_id=uid,
                job_id="9900000752",
                portal="naukri",
                url="https://www.naukri.com/job-listings-9900000752",
                title="Leased Job",
                company="Acme",
                status="leased",
                lease_owner="worker-test",
            ))
            session.commit()
        st, _ = classify_job_block_status(uid, "9900000752", dry_run=False)
        self.assertEqual(st, "busy_job")

        upsert_application(uid, "9900000753", {
            "job_id": "9900000753",
            "title": "Uncertain Job",
            "company": "Acme",
            "url": "https://www.naukri.com/job-listings-9900000753",
            "status": "uncertain",
            "uncertain": True,
            "dry_run": False,
        })
        st, _ = classify_job_block_status(uid, "9900000753", dry_run=False)
        self.assertEqual(st, "uncertain")

        upsert_application(uid, "9900000754", {
            "job_id": "9900000754",
            "title": "Applied Job",
            "company": "Acme",
            "url": "https://www.naukri.com/job-listings-9900000754",
            "status": "applied",
            "dry_run": False,
        })
        st, _ = classify_job_block_status(uid, "9900000754", dry_run=False)
        self.assertEqual(st, "already_applied")

        upsert_application(uid, "9900000755", {
            "job_id": "9900000755",
            "title": "Pending Job",
            "company": "Acme",
            "url": "https://www.naukri.com/job-listings-9900000755",
            "status": "needs_user_answer",
            "attempt_state": "pre_submission",
            "dry_run": False,
        })
        upsert_pending_question(uid, "9900000755", {
            "job_id": "9900000755",
            "title": "Pending Job",
            "company": "Acme",
            "url": "https://www.naukri.com/job-listings-9900000755",
            "question": "Notice period?",
        })
        st, msg = classify_job_block_status(uid, "9900000755", dry_run=False)
        self.assertEqual(st, "needs_user_answer")
        self.assertIn("Action Center", msg)

        delete_pending_question(uid, "9900000755")
        st, msg = classify_job_block_status(uid, "9900000755", dry_run=False)
        self.assertEqual(st, "needs_user_answer")
        self.assertIn("dismissed", msg.lower())

        upsert_application(uid, "9900000756", {
            "job_id": "9900000756",
            "title": "Max Retries Job",
            "company": "Acme",
            "url": "https://www.naukri.com/job-listings-9900000756",
            "status": "failed",
            "retry_count": 3,
            "dry_run": False,
        })
        st, _ = classify_job_block_status(uid, "9900000756", dry_run=False)
        self.assertEqual(st, "retry_limit_reached")

        upsert_application(uid, "9900000757", {
            "job_id": "9900000757",
            "title": "Skipped Job",
            "company": "Acme",
            "url": "https://www.naukri.com/job-listings-9900000757",
            "status": "skipped",
            "dry_run": False,
        })
        st, _ = classify_job_block_status(uid, "9900000757", dry_run=False)
        self.assertEqual(st, "skipped")

        upsert_application(uid, "9900000758", {
            "job_id": "9900000758",
            "title": "Generic Blocked Job",
            "company": "Acme",
            "url": "https://www.naukri.com/job-listings-9900000758",
            "status": "failed",
            "retry_count": 1,
            "dry_run": False,
        })
        st, _ = classify_job_block_status(uid, "9900000758", dry_run=False)
        self.assertEqual(st, "blocked")

        # 2. Manual Single URL retry flow for dismissed pre-submission needs_user_answer
        retry_url = "https://www.naukri.com/job-listings-software-developer-9900000759"
        upsert_application(uid, "9900000759", {
            "job_id": "9900000759",
            "title": "Software Developer",
            "company": "Persistent",
            "url": retry_url,
            "status": "needs_user_answer",
            "attempt_state": "pre_submission",
            "uncertain": False,
            "retry_count": 0,
            "dry_run": False,
        })
        upsert_pending_question(uid, "9900000759", {
            "job_id": "9900000759",
            "title": "Software Developer",
            "company": "Persistent",
            "url": retry_url,
            "question": "Notice period?",
        })

        # While pending question is active, Manual Single URL returns 409 needs_user_answer
        with patch.object(NaukriAutoApplyEngine, "apply_to_job") as m_apply:
            r_pending = client.post("/api/naukri/auto-apply", json={"job_url": retry_url, "location": "Pune", "dry_run": False})
        self.assertEqual(r_pending.status_code, 409, r_pending.text)
        self.assertEqual(r_pending.json()["status"], "needs_user_answer")
        m_apply.assert_not_called()

        # Dismiss pending question: Batch/Autopilot filter_unapplied_jobs STILL blocks it
        delete_pending_question(uid, "9900000759")
        batch_eligible, _, _ = filter_unapplied_jobs(
            [{"job_id": "9900000759", "url": retry_url, "title": "Software Developer", "company": "Persistent"}],
            load_applications(uid),
            dry_run=False,
            excluded_companies=None,
        )
        self.assertEqual(batch_eligible, [])

        # Explicit Manual Single URL retry IS permitted and live Naukri #already-applied prevents duplicate submission
        with patch.object(
                 NaukriAutoApplyEngine,
                 "apply_to_job",
                 new=AsyncMock(return_value={
                     "job_url": retry_url,
                     "job_id": "9900000759",
                     "title": "Software Developer",
                     "company": "Persistent",
                     "status": "already_applied",
                     "path": "already_applied",
                     "attempt_state": "confirmed",
                     "dry_run": False,
                 }),
             ) as m_retry_apply:
            r_retry = client.post("/api/naukri/auto-apply", json={"job_url": retry_url, "location": "Pune", "dry_run": False})
        self.assertEqual(r_retry.status_code, 200, r_retry.text)
        self.assertEqual(r_retry.json()["status"], "already_applied")
        m_retry_apply.assert_awaited_once()

        # Uncertain record cannot be retried via Manual Single URL even if pending question is dismissed
        uncertain_url = "https://www.naukri.com/job-listings-uncertain-9900000760"
        upsert_application(uid, "9900000760", {
            "job_id": "9900000760",
            "title": "Uncertain Job",
            "company": "Acme",
            "url": uncertain_url,
            "status": "needs_user_answer",
            "attempt_state": "submitted_unconfirmed",
            "uncertain": True,
            "retry_count": 0,
            "dry_run": False,
        })
        with patch.object(NaukriAutoApplyEngine, "apply_to_job") as m_uncertain_apply:
            r_unc = client.post("/api/naukri/auto-apply", json={"job_url": uncertain_url, "location": "Pune", "dry_run": False})
        self.assertEqual(r_unc.status_code, 409, r_unc.text)
        self.assertEqual(r_unc.json()["status"], "uncertain")
        m_uncertain_apply.assert_not_called()

    def test_76_phase244_14_applied_hydration_preclick_dup_and_adversarial(self):
        import asyncio
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.naukri_scraper import NaukriJobScraper

        # 1. Delayed #already-applied ("Applied") hydration after fallback reload
        html_delayed = """<!doctype html><html><body>
        <h1 class="jd-header-title">Software Engineer</h1>
        <div class="jd-header-comp-name"><a title="Bajaj Finance">Bajaj Finance</a></div>
        <div id="mount"></div>
        <script>
          setTimeout(() => {
            document.getElementById('mount').innerHTML = '<span id="already-applied" class="already-applied">Applied</span>';
          }, 1200);
        </script>
        </body></html>"""

        # 2. Pre-click existing #already-applied ("Applied") -> duplicate protection
        html_pre_applied = """<!doctype html><html><body>
        <h1 class="jd-header-title">Software Engineer</h1>
        <div class="jd-header-comp-name"><a title="Bajaj Finance">Bajaj Finance</a></div>
        <span id="already-applied" class="already-applied">Applied</span>
        </body></html>"""

        # 3. Misleading sidebar #already-applied + generic non-already-applied button
        html_sidebar_and_generic = """<!doctype html><html><body>
        <h1 class="jd-header-title">Software Engineer</h1>
        <div class="jd-header-comp-name"><a title="Bajaj Finance">Bajaj Finance</a></div>
        <button type="button">Applied</button>
        <div class="similar-jobs"><span id="already-applied" class="already-applied">Applied</span></div>
        </body></html>"""

        # 4. Ambiguous: both #already-applied AND #apply-button visible
        html_ambiguous = """<!doctype html><html><body>
        <h1 class="jd-header-title">Software Engineer</h1>
        <div class="jd-header-comp-name"><a title="Bajaj Finance">Bajaj Finance</a></div>
        <button id="apply-button">Apply</button>
        <span id="already-applied" class="already-applied">Applied</span>
        </body></html>"""

        pages = {
            "111226927351": html_delayed,
            "111226927352": html_pre_applied,
            "111226927353": html_sidebar_and_generic,
            "111226927354": html_ambiguous,
            "999999999999": html_pre_applied,  # wrong job ID
        }

        async def _run():
            class _LiveBF:
                def __init__(self, pg):
                    self._pg = pg
                    self.context = pg.context
                async def init_session(self):
                    return self._pg.context, self._pg
                async def human_delay(self, *a, **k):
                    return None
                async def close(self):
                    return None

            async with async_playwright() as p:
                b = await p.chromium.launch(headless=True)
                ctx = await b.new_context()

                async def _handle_route(route):
                    req_url = route.request.url
                    for jid, html in pages.items():
                        if jid in req_url:
                            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
                            return
                    await route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body></body></html>")

                await ctx.route("https://www.naukri.com/**", _handle_route)
                page = await ctx.new_page()

                eng = NaukriAutoApplyEngine(headless=True, dry_run=False)
                base_info = {
                    "job_id": "111226927351",
                    "url": "https://www.naukri.com/job-listings-software-engineer-bajaj-finance-111226927351",
                    "title": "Software Engineer",
                    "company": "Bajaj Finance",
                    "account_digest": "acct_digest_ok",
                    "submission_action_at": "2026-12-20T00:35:54+00:00",
                }

                # A. Delayed Applied hydration -> confirmed via jd_already_applied
                with (
                    patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
                    patch.object(eng, "_detect_daily_quota_limit", return_value=None),
                    patch.object(eng, "_capture_authenticated_account_digest", new=AsyncMock(return_value="acct_digest_ok")),
                ):
                    ok, _, src = await eng._verify_submission_fallback(
                        page, job_info=base_info, timestamp="20261220_004800", pre_apply_verified=True
                    )
                self.assertTrue(ok)
                self.assertEqual(src, "jd_already_applied")

                # B. pre_apply_verified=False -> never confirms via jd_already_applied
                with (
                    patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
                    patch.object(eng, "_detect_daily_quota_limit", return_value=None),
                    patch.object(eng, "_capture_authenticated_account_digest", new=AsyncMock(return_value="acct_digest_ok")),
                ):
                    ok_no_pre, _, _ = await eng._verify_submission_fallback(
                        page, job_info=base_info, timestamp="20261220_004801", pre_apply_verified=False
                    )
                self.assertFalse(ok_no_pre)

                # C. Wrong account digest -> rejected
                with (
                    patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
                    patch.object(eng, "_detect_daily_quota_limit", return_value=None),
                    patch.object(eng, "_capture_authenticated_account_digest", new=AsyncMock(return_value="other_acct_digest")),
                ):
                    ok_acct, _, src_acct = await eng._verify_submission_fallback(
                        page, job_info=base_info, timestamp="20261220_004802", pre_apply_verified=True
                    )
                self.assertFalse(ok_acct)
                self.assertEqual(src_acct, "account_identity_mismatch")

                # D. Wrong job ID in URL -> rejected
                wrong_jid_info = dict(base_info, url="https://www.naukri.com/job-listings-other-999999999999")
                with (
                    patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
                    patch.object(eng, "_detect_daily_quota_limit", return_value=None),
                    patch.object(eng, "_capture_authenticated_account_digest", new=AsyncMock(return_value="acct_digest_ok")),
                ):
                    ok_jid, _, src_jid = await eng._verify_submission_fallback(
                        page, job_info=wrong_jid_info, timestamp="20261220_004803", pre_apply_verified=True
                    )
                self.assertFalse(ok_jid)
                self.assertEqual(src_jid, "redirect_mismatch")

                # E. Misleading sidebar #already-applied + generic "Applied" button -> rejected
                await page.goto("https://www.naukri.com/job-listings-software-engineer-111226927353")
                self.assertEqual(await eng._assess_already_applied(page), "not_applied")

                # F. Ambiguous (#apply-button + #already-applied) -> "ambiguous"
                await page.goto("https://www.naukri.com/job-listings-software-engineer-111226927354")
                self.assertEqual(await eng._assess_already_applied(page), "ambiguous")

                # G. Pre-click existing #already-applied ("Applied") -> already_applied, never clicks Apply
                url_pre = "https://www.naukri.com/job-listings-software-engineer-bajaj-finance-111226927352"
                with (
                    patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_LiveBF(page)),
                    patch.object(NaukriJobScraper, "check_session_health", return_value={"healthy": True}),
                    patch.object(eng, "check_page_authenticated", return_value={"healthy": True}),
                    patch.object(eng, "_detect_daily_quota_limit", return_value=None),
                ):
                    res_pre = await eng.apply_to_job(
                        url_pre, location="Pune", dry_run=False,
                        excluded_companies=[], job_info={"job_id": "111226927352", "title": "Software Engineer", "company": "Bajaj Finance"},
                    )
                self.assertEqual(res_pre["path"], "already_applied", res_pre)
                self.assertEqual(res_pre["status"], "skipped", res_pre)
                self.assertFalse(res_pre.get("clicked_apply"), res_pre)

                await b.close()

        asyncio.run(_run())

    def test_77_phase244_15_direct_only_guard_and_strict_eligibility(self):
        import asyncio
        from unittest.mock import AsyncMock
        from playwright.async_api import async_playwright
        from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
        from src.automation.naukri_scraper import NaukriJobScraper
        from src.automation.submission_state import ATTEMPT_PRE_SUBMISSION

        # 1. Strict experience & location eligibility
        prof_2y = {"experience": {"total_years": 2}, "personal": {"current_location": "Pune"}}
        ok_3y, msg_3y = NaukriJobScraper._is_job_relevant("Pune", "3-8 Yrs", prof_2y, target_location="Pune")
        self.assertFalse(ok_3y)
        self.assertIn("3+ yrs", msg_3y)
        self.assertTrue(NaukriJobScraper._is_job_relevant("Pune", "2-5 Yrs", prof_2y, target_location="Pune")[0])
        self.assertTrue(NaukriJobScraper._is_job_relevant("Pune", "1-3 Yrs", prof_2y, target_location="Pune")[0])
        self.assertFalse(NaukriJobScraper._is_job_relevant("Hybrid - Bengaluru", "2-5 Yrs", prof_2y, target_location="Pune")[0])

        html_ext = """<!doctype html><html><body>
        <h1 class="jd-header-title">Software Engineer</h1>
        <div class="jd-header-comp-name"><a title="External Corp">External Corp</a></div>
        <button id="company-site-button" onclick="window.__ext_clicked=true;">Apply on company site</button>
        </body></html>"""

        html_redirect = """<!doctype html><html><body>
        <h1 class="jd-header-title">Software Engineer</h1>
        <div class="jd-header-comp-name"><a title="External Corp">External Corp</a></div>
        <button id="apply-button" onclick="window.open('https://ats.example.test/apply', '_blank');">Apply</button>
        </body></html>"""

        async def _run():
            class _LiveBF:
                def __init__(self, pg):
                    self._pg = pg
                    self.context = pg.context
                async def init_session(self):
                    return self._pg.context, self._pg
                async def human_delay(self, *a, **k):
                    return None
                async def close(self):
                    return None

            async with async_playwright() as p:
                b = await p.chromium.launch(headless=True)
                ctx = await b.new_context()

                async def _handle_route(route):
                    u = route.request.url
                    if "111226990001" in u:
                        await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html_ext)
                    elif "111226990002" in u:
                        await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html_redirect)
                    else:
                        await route.fulfill(status=200, content_type="text/html; charset=utf-8", body="<html><body>external</body></html>")

                await ctx.route("**/*", _handle_route)
                page = await ctx.new_page()

                # A. Direct-only engine skips #company-site-button before click/redirect/Path 3
                eng_direct = NaukriAutoApplyEngine(headless=True, dry_run=False, allow_external_ats=False)
                url_ext = "https://www.naukri.com/job-listings-software-engineer-external-corp-111226990001"
                with (
                    patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_LiveBF(page)),
                    patch.object(NaukriJobScraper, "check_session_health", return_value={"healthy": True}),
                    patch.object(eng_direct, "check_page_authenticated", return_value={"healthy": True}),
                    patch.object(eng_direct, "_detect_daily_quota_limit", return_value=None),
                    patch.object(eng_direct, "_execute_path_3_external", new=AsyncMock()) as m_p3,
                ):
                    res_ext = await eng_direct.apply_to_job(
                        url_ext, location="Pune", dry_run=False,
                        excluded_companies=[], job_info={"job_id": "111226990001", "title": "Software Engineer", "company": "External Corp"},
                    )
                self.assertEqual(res_ext["status"], "skipped", res_ext)
                self.assertEqual(res_ext.get("error_type"), "external_ats_restricted", res_ext)
                self.assertFalse(res_ext["apply_click_started"])
                self.assertEqual(res_ext.get("attempt_state"), ATTEMPT_PRE_SUBMISSION, res_ext)
                self.assertFalse(res_ext.get("clicked_apply"), res_ext)
                self.assertFalse(bool(await page.evaluate("() => window.__ext_clicked === true")))
                m_p3.assert_not_awaited()

                # B. Direct-only engine blocks unexpected external popup before Path 3
                url_red = "https://www.naukri.com/job-listings-software-engineer-external-corp-111226990002"
                with (
                    patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_LiveBF(page)),
                    patch.object(NaukriJobScraper, "check_session_health", return_value={"healthy": True}),
                    patch.object(eng_direct, "check_page_authenticated", return_value={"healthy": True}),
                    patch.object(eng_direct, "_detect_daily_quota_limit", return_value=None),
                    patch.object(eng_direct, "_execute_path_3_external", new=AsyncMock()) as m_p3_pop,
                ):
                    res_red = await eng_direct.apply_to_job(
                        url_red, location="Pune", dry_run=False,
                        excluded_companies=[], job_info={"job_id": "111226990002", "title": "Software Engineer", "company": "External Corp"},
                    )
                self.assertTrue(res_red["apply_click_started"])
                self.assertEqual(res_red["status"], "skipped", res_red)
                self.assertEqual(res_red.get("error_type"), "external_ats_restricted", res_red)
                self.assertEqual(res_red.get("attempt_state"), ATTEMPT_PRE_SUBMISSION, res_red)
                m_p3_pop.assert_not_awaited()

                # C. Manual Apply compatibility preserved (default allow_external_ats=True)
                eng_manual = NaukriAutoApplyEngine(headless=True, dry_run=False)
                with (
                    patch("src.automation.naukri_apply_engine.BrowserFactory", return_value=_LiveBF(page)),
                    patch.object(NaukriJobScraper, "check_session_health", return_value={"healthy": True}),
                    patch.object(eng_manual, "check_page_authenticated", return_value={"healthy": True}),
                    patch.object(eng_manual, "_detect_daily_quota_limit", return_value=None),
                    patch.object(eng_manual, "_execute_path_3_external", new=AsyncMock(return_value={"status": "failed", "path": "path_3_external_ats", "attempt_state": ATTEMPT_PRE_SUBMISSION})) as m_p3_man,
                ):
                    res_man = await eng_manual.apply_to_job(
                        url_ext, location="Pune", dry_run=False,
                        excluded_companies=[], job_info={"job_id": "111226990001", "title": "Software Engineer", "company": "External Corp"},
                    )
                self.assertEqual(res_man["path"], "path_3_external_ats")
                m_p3_man.assert_awaited_once()

                await b.close()

        asyncio.run(_run())


    def _limit_cycle(self, outcomes, limit, workflow="batch_apply"):
        from src.automation import apply_cycle_helper as helper
        scraper = NaukriJobScraper(headless=True)
        jobs = [{"job_id": f"limit_{i}", "priority": 100 - i, "title": "Engineer",
                 "company": "Fixture", "url": f"https://fixture.invalid/{i}",
                 "age_days": 1, "location": "Pune", "experience": "1-2 Yrs"}
                for i in range(len(outcomes))]
        seen = []

        async def fake_apply(engine, **kw):
            self.assertFalse(engine.allow_external_ats)
            jid = kw["job_info"]["job_id"]
            seen.append(jid)
            outcome = outcomes[int(jid.split("_")[-1])]
            if isinstance(outcome, Exception):
                raise outcome
            return dict(outcome)

        original = helper.execute_leased_apply_cycle

        async def fast(**kw):
            return await original(**{**kw, "delay_seconds": 0})

        with (
            patch.object(scraper, "scrape_recent_jobs", return_value=jobs),
            patch("src.automation.naukri_scraper.user_keywords", return_value=[]),
            patch.object(helper, "execute_leased_apply_cycle", new=fast),
            patch.object(NaukriAutoApplyEngine, "apply_to_job", new=fake_apply),
        ):
            result = asyncio.run(scraper.run_autonomous_apply_cycle(
                max_jobs_to_apply=limit, dry_run=False, source_workflow=workflow,
                target_location="Pune", excluded_companies=[]))
        self.assertEqual(result["jobs_targeted"], result["attempt_summary"]["attempted"])
        self.assertLessEqual(result["jobs_targeted"], limit)
        self.assertEqual(seen, [f"limit_{i}" for i in range(len(seen))])
        self.assertEqual(len(seen), result["attempt_summary"]["inspected"])
        db = load_applications(self.uid)
        mirror = json.loads(scraper.APPLIED_LEDGER_PATH.read_text(encoding="utf8"))
        for jid in seen:
            for key in ("status", "path", "dry_run", "applied_at"):
                self.assertEqual(db[jid][key], mirror[jid][key], (jid, key))
        with db_engine.get_engine().connect() as conn:
            self.assertEqual(conn.exec_driver_sql("PRAGMA integrity_check").scalar(), "ok")
            self.assertEqual(conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(conn.exec_driver_sql(
                "SELECT count(*) FROM job_queue WHERE user_id=? AND status='leased'", (self.uid,)).scalar(), 0)
        return result["attempt_summary"]

    def test_78_live_skips_then_strict_attempt_limit(self):
        pre = dict(status="skipped", attempt_state="pre_submission", clicked_apply=False)
        success = dict(status="applied", attempt_state="confirmed", clicked_apply=True, path="path_1_easy_apply")
        reasons = ["external_ats_restricted", "already_applied", "ineligible_jd", "duplicate"]
        stats = self._limit_cycle([dict(pre, path=p) for p in reasons] + [success] * 3, 2)
        self.assertEqual(stats["skipped_by_reason"], dict.fromkeys(reasons, 1))
        self.assertEqual((stats["inspected"], stats["attempted"], stats["applied"]), (6, 2, 2))
        self.assertEqual(stats["stop_reason"], "attempt_limit")

    def test_79_cron_all_external_is_bounded(self):
        external = dict(status="skipped", path="external_ats_restricted",
                        clicked_apply=False, attempt_state="pre_submission")
        stats = self._limit_cycle([external] * 15, 2, "hourly_cron")
        self.assertEqual((stats["inspected"], stats["attempted"]), (10, 0))
        self.assertEqual(stats["stop_reason"], "inspection_limit")
        self.assertEqual(get_queue_summary(self.uid)["queued_live"], 5)

    def test_80_mixed_post_click_attempts(self):
        stats = self._limit_cycle([
            dict(status="failed", path="identity_mismatch", clicked_apply=False, attempt_state="pre_submission"),
            dict(status="skipped", path="external_ats_restricted", clicked_apply=False,
                 apply_click_started=True, attempt_state="pre_submission"),
            dict(status="needs_user_answer", path="questionnaire", clicked_apply=False, attempt_state="pre_submission"),
            dict(status="uncertain", uncertain=True, path="unknown", clicked_apply=True),
            dict(status="applied", path="unverified", attempt_state="unknown"),
            dict(status="applied", path="must_not_run", attempt_state="confirmed"),
        ], 4, "hourly_cron")
        self.assertEqual((stats["inspected"], stats["attempted"], stats["pending"]), (5, 4, 1))
        self.assertEqual((stats["applied"], stats["uncertain"], stats["failed"]), (0, 2, 1))
        self.assertEqual(get_queue_summary(self.uid)["queued_live"], 1)

    def test_81_unhandled_interruption_preserves_uncertain(self):
        stats = self._limit_cycle([RuntimeError("fixture interrupted"), {}], 2)
        self.assertEqual((stats["attempted"], stats["uncertain"], stats["stop_reason"]), (1, 1, "interrupted"))
        self.assertTrue(load_applications(self.uid)["limit_0"]["uncertain"])

    def test_82_concurrent_and_stale_workflows(self):
        from src.automation.apply_cycle_helper import LiveAttemptBudget
        jobs = [{"job_id": f"shared_{i}", "title": "Fixture", "url": f"https://fixture.invalid/{i}"}
                for i in range(3)]
        enqueue_jobs_bulk(self.uid, jobs, portal="naukri", source_workflow="batch_apply", dry_run=False)
        scraper = NaukriJobScraper(headless=True)
        calls = []

        async def run():
            started, release = asyncio.Event(), asyncio.Event()

            async def apply(job):
                calls.append(job["job_id"])
                if job == jobs[0]:
                    started.set()
                    await release.wait()
                    return dict(status="needs_user_answer", path="drawer", attempt_state="pre_submission")
                return dict(status="applied", attempt_state="confirmed", path="path_1_easy_apply")

            async def cycle(workflow):
                budget = LiveAttemptBudget(1)
                await execute_leased_apply_cycle(
                    apply_queue=jobs, ledger={}, portal="naukri", source_workflow=workflow, dry_run=False,
                    excluded_companies=[], apply_fn=apply, record_fn=scraper._mirror_recorded_entry,
                    delay_seconds=0, budget=budget)
                self.assertEqual(budget.attempted, 1)

            first = asyncio.create_task(cycle("batch_apply"))
            await asyncio.wait_for(started.wait(), timeout=5)
            await cycle("hourly_cron")
            release.set()
            await first
            await cycle("batch_apply")  # stale snapshot after lease release
        asyncio.run(run())
        self.assertEqual(calls, ["shared_0", "shared_1", "shared_2"])
        self.assertEqual(load_applications(self.uid)["shared_0"]["status"], "needs_user_answer")
        self.assertEqual(enqueue_jobs_bulk(self.uid, jobs, dry_run=False)["enqueued"], 0)

    def test_83_missing_evidence_and_exhaustion(self):
        stats = self._limit_cycle([dict(status="skipped", path="external_ats_restricted")], 2)
        self.assertEqual((stats["attempted"], stats["stop_reason"]), (1, "exhausted"))

    def test_84_time_and_zero_attempt_limits(self):
        from src.automation.apply_cycle_helper import LiveAttemptBudget
        self.assertTrue(LiveAttemptBudget(0).stopped())
        budget = LiveAttemptBudget(5)
        budget.deadline = 0
        self.assertTrue(budget.stopped())
        self.assertEqual(budget.report()["stop_reason"], "time_limit")


from tests.test_naukri_safety_guards import NaukriSafetyGuardsTests  # noqa: E402,F401

if __name__ == "__main__":
    unittest.main()
