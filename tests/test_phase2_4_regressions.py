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


if __name__ == "__main__":
    unittest.main()
