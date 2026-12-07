from config.service_urls import service_url
from src.core.search_preferences import keywords as user_keywords, pairs as search_pairs, naukri_urls
from src.core.user_context import UserPath
"""
Wellfound (AngelList) Job Scraper & Auto-Apply Engine
Scrapes wellfound.com for GenAI/LLM startup roles and applies via
the Adaptive External ATS engine (Path 3).
"""
import os
import asyncio
import hashlib
import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from loguru import logger

from config.settings import settings
from src.automation.browser_factory import safe_playwright_exec
from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
from src.core.json_store import update_json_atomic, write_json_atomic
from src.core.profile_repository import ProfileRepository

WELLFOUND_BASE = service_url('https_wellfound_com')
WELLFOUND_JOBS_URL = service_url('https_wellfound_com_jobs')
WELLFOUND_QUERIES = []
BLACKLISTED_COMPANIES = []




def _make_job_id(title: str, company: str, url: str) -> str:
    raw = f"{title}_{company}_{url}"
    return "wf_" + hashlib.md5(raw.encode()).hexdigest()[:12]


async def _scrape_wellfound_jobs(max_jobs: int = 30) -> List[Dict[str, Any]]:
    """Playwright scraper for wellfound.com job listings."""
    from playwright.async_api import async_playwright

    jobs = []
    seen_ids = set()

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--no-sandbox"])
        ctx = await browser.new_context(user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ))
        page = await ctx.new_page()

        # Attempt login
        try:
            await page.goto(f"{service_url('https_wellfound_com')}/login", timeout=20000, wait_until="domcontentloaded")
            await asyncio.sleep(1.5)
            email_field = await page.query_selector("input[type='email'], input[name='email']")
            pw_field = await page.query_selector("input[type='password'], input[name='password']")
            if email_field and pw_field:
                await email_field.fill(settings.WELLFOUND_USERNAME or ProfileRepository().load()["credentials"].get("standard_email", ""))
                await pw_field.fill(settings.WELLFOUND_PASSWORD or ProfileRepository().load()["credentials"].get("standard_password", ""))
                submit = await page.query_selector("button[type='submit']")
                if submit:
                    await submit.click()
                    await asyncio.sleep(3)
                    logger.info("[Wellfound] Login attempted")
        except Exception as e:
            logger.warning(f"[Wellfound] Login error (continuing as guest): {e}")

        # Scrape job listings
        for query,location in search_pairs():
            if len(jobs) >= max_jobs:
                break
            try:
                url = f"{service_url('https_wellfound_com_jobs')}?role={query}&location={location}"
                await page.goto(url, timeout=25000, wait_until="domcontentloaded")
                await asyncio.sleep(2)

                cards = await page.query_selector_all(
                    "[data-test='StartupResult'], .styles_component__BCKne, [class*='JobListing']"
                )
                logger.info(f"[Wellfound] Query='{query}' found {len(cards)} cards")

                for card in cards:
                    try:
                        title_el = await card.query_selector("h2, [class*='title'], [class*='role']")
                        company_el = await card.query_selector("[class*='company'], [class*='startup']")
                        link_el = await card.query_selector("a[href*='/jobs/']")
                        location_el = await card.query_selector("[class*='location']")

                        title = (await title_el.inner_text()).strip() if title_el else ""
                        company = (await company_el.inner_text()).strip() if company_el else ""
                        location_text = (await location_el.inner_text()).strip() if location_el else "India (Remote)"
                        href = await link_el.get_attribute("href") if link_el else ""
                        if href and not href.startswith("http"):
                            href = service_url('https_wellfound_com') + href

                        if not title or not company or not href:
                            continue
                        if any(bl in company.lower() for bl in ProfileRepository().get_excluded_companies()):
                            continue

                        job_id = _make_job_id(title, company, href)
                        if job_id in seen_ids:
                            continue
                        seen_ids.add(job_id)

                        jobs.append({
                            "job_id": job_id,
                            "title": title,
                            "company": company,
                            "url": href,
                            "location": location_text,
                            "age_days": 0,
                            "date_posted_str": "Recent",
                            "source": "wellfound",
                        })
                        if len(jobs) >= max_jobs:
                            break
                    except Exception as e:
                        logger.debug(f"[Wellfound] Card parse error: {e}")
            except Exception as e:
                logger.warning(f"[Wellfound] Scrape error for '{query}': {e}")
            await asyncio.sleep(3)

        await browser.close()

    return jobs


class WellfoundJobScraper:
    """Scrapes Wellfound (AngelList) and applies via Adaptive External ATS."""

    LEDGER_FILE = UserPath("DATA_DIR", "applied_jobs.json")
    BACKUP_LEDGER_FILE = UserPath("DATA_DIR", "wellfound_applied_jobs.json")

    def __init__(self, headless: bool = True):
        self.headless = headless

    def load_ledger(self) -> Dict[str, Any]:
        from src.core.db.store import load_applications
        from src.core.user_context import user_id
        return load_applications(user_id(), portal="wellfound")

    def save_ledger(self, ledger: Dict[str, Any]) -> None:
        merged = update_json_atomic(self.LEDGER_FILE, lambda current: {**current, **ledger})
        try:
            write_json_atomic(self.BACKUP_LEDGER_FILE, merged)
        except Exception:
            pass

    def record_ledger_entry(self, job_id: str, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Transactionally record a single job entry in SQLite and export non-authoritative JSON mirror."""
        from src.automation.apply_cycle_helper import mirror_ledger_entry_best_effort
        from src.core.db.store import load_applications, upsert_application
        from src.core.user_context import user_id

        uid = user_id()
        upsert_application(uid, job_id, entry, portal="wellfound")
        mirror_ledger_entry_best_effort(self.LEDGER_FILE, job_id, entry)
        return load_applications(uid, portal="wellfound")

    async def run_autonomous_apply_cycle(
        self,
        max_jobs_to_apply: int = 5,
        max_age_days: int = 20,
        dry_run: bool = True,
        target_location: str = "",
        excluded_companies: Optional[List[str]] = None,
        source_workflow: str = "batch_apply",
        **kwargs,
    ) -> Dict[str, Any]:
        from src.automation.apply_cycle_helper import execute_leased_apply_cycle, filter_unapplied_jobs

        repo = ProfileRepository()
        if excluded_companies is None:
            excluded_companies = repo.get_excluded_companies()

        ledger = self.load_ledger()
        try:
            scraped = await safe_playwright_exec(_scrape_wellfound_jobs, 30)
        except Exception as e:
            logger.error(f"[Wellfound] Scrape failed: {e}")
            return {"status": "error", "source": "wellfound", "message": str(e), "jobs_scraped": 0, "jobs_targeted": 0, "applications_executed": []}

        unapplied, already_applied_count, excluded_skipped_count = filter_unapplied_jobs(
            scraped,
            ledger,
            dry_run=dry_run,
            excluded_companies=excluded_companies,
            portal_label="Wellfound",
        )
        apply_queue = unapplied[:max_jobs_to_apply]
        logger.info(f"[Wellfound] Scraped={len(scraped)}, Unapplied={len(unapplied)}, Queue={len(apply_queue)}, Excluded={excluded_skipped_count}")

        apply_engine = NaukriAutoApplyEngine(headless=self.headless, dry_run=dry_run)

        async def _apply_one(job: Dict[str, Any]) -> Dict[str, Any]:
            return await apply_engine.apply_to_job(
                job_url=job["url"],
                location=target_location,
                dry_run=dry_run,
            )

        applied_results, _ = await execute_leased_apply_cycle(
            apply_queue=apply_queue,
            ledger=ledger,
            portal="wellfound",
            source_workflow=source_workflow,
            dry_run=dry_run,
            excluded_companies=excluded_companies,
            apply_fn=_apply_one,
            record_fn=self.record_ledger_entry,
            delay_seconds=5.0,
            portal_label="Wellfound",
        )

        return {
            "status": "cycle_completed",
            "source": "wellfound",
            "jobs_scraped": len(scraped),
            "already_applied_skipped": already_applied_count,
            "excluded_companies_skipped": excluded_skipped_count,
            "jobs_targeted": len(apply_queue),
            "applications_executed": applied_results,
            "dry_run": dry_run,
        }
