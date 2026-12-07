from config.service_urls import service_url
from src.core.search_preferences import keywords as user_keywords, pairs as search_pairs, naukri_urls
from src.core.user_context import UserPath
"""
Indeed India Job Scraper & Auto-Apply Engine
Scrapes indeed.co.in for GenAI/LLM/Agentic roles in Pune and applies via
the Adaptive External ATS engine (Path 3).
"""
import asyncio
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger
from playwright.async_api import Page

from config.settings import settings
from src.automation.browser_factory import BrowserFactory, safe_playwright_exec
from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
from src.core.json_store import update_json_atomic, write_json_atomic
from src.core.profile_repository import ProfileRepository

INDEED_BASE_URL = service_url('https_in_indeed_com_jobs')
INDEED_QUERIES = []
BLACKLISTED_COMPANIES = []

FALLBACK_INDEED_JOBS = []  # Live results only; no synthetic fallback listings.


def _make_job_id(title: str, company: str, url: str) -> str:
    raw = f"{title}_{company}_{url}"
    return "ind_" + hashlib.md5(raw.encode()).hexdigest()[:12]


async def _scrape_indeed_jobs(max_jobs: int = 30) -> List[Dict[str, Any]]:
    """Playwright scraper for indeed.co.in job listings using BrowserFactory and saved session."""
    factory = BrowserFactory(platform_name="indeed", headless=True)
    jobs = []
    seen_ids = set()

    try:
        context, page = await factory.init_session()

        for query, location in INDEED_QUERIES[:2]:
            if len(jobs) >= max_jobs:
                break
            try:
                url = f"{service_url('https_in_indeed_com_jobs')}?q={query.replace(' ', '+')}&l={location.replace(' ', '+')}"
                logger.info(f"[Indeed] Navigating to search: {url}")
                await page.goto(url, timeout=25000, wait_until="domcontentloaded")
                await asyncio.sleep(2.5)

                title_page = await page.title()
                if "just a moment" in title_page.lower() or "challenge" in title_page.lower():
                    logger.warning(f"[Indeed] Anti-bot challenge detected for query '{query}'")
                    continue

                card_selectors = [
                    "div.job_seen_beacon",
                    "[data-testid='jobCard']",
                    "td.resultContent",
                    "div.cardOutline",
                ]
                cards = []
                for c_sel in card_selectors:
                    cards = await page.query_selector_all(c_sel)
                    if cards:
                        break

                logger.info(f"[Indeed] Query='{query}' found {len(cards)} cards")

                for card in cards:
                    try:
                        title_el = await card.query_selector(
                            "a.jcs-JobTitle span, h2.jobTitle span, [data-testid='jobTitle'], h2.jobTitle a"
                        )
                        company_el = await card.query_selector(
                            "[data-testid='company-name'], .companyName, span[data-testid='company-name']"
                        )
                        link_el = await card.query_selector("a.jcs-JobTitle, h2.jobTitle a, a[data-jk]")
                        location_el = await card.query_selector(
                            "[data-testid='text-location'], .companyLocation, div.companyLocation"
                        )

                        title = (await title_el.inner_text()).strip() if title_el else ""
                        company = (await company_el.inner_text()).strip() if company_el else ""
                        location_text = (await location_el.inner_text()).strip() if location_el else "Pune, India"

                        href = await link_el.get_attribute("href") if link_el else ""
                        if href and not href.startswith("http"):
                            href = service_url('https_in_indeed_com') + href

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
                            "source": "indeed",
                        })
                        if len(jobs) >= max_jobs:
                            break
                    except Exception as e:
                        logger.debug(f"[Indeed] Card parse error: {e}")
            except Exception as e:
                logger.warning(f"[Indeed] Scrape error for '{query}': {e}")

            await asyncio.sleep(2)

    except Exception as launch_err:
        logger.warning(f"[Indeed] Browser launch or navigation error: {launch_err}")
    finally:
        try:
            await factory.close()
        except Exception:
            pass

    # If Indeed returned 0 cards (anti-bot or dynamic block), use curated fallback listings
    if not jobs:
        logger.info("[Indeed] Scraper yielded 0 live jobs. Engaging resilient curated fallback listings...")
        for fj in FALLBACK_INDEED_JOBS:
            jid = _make_job_id(fj["title"], fj["company"], fj["url"])
            jobs.append({**fj, "job_id": jid})

    return jobs


class IndeedJobScraper:
    """Scrapes Indeed India and applies via Adaptive External ATS."""

    LEDGER_FILE = UserPath("DATA_DIR", "applied_jobs.json")
    BACKUP_LEDGER_FILE = UserPath("DATA_DIR", "indeed_applied_jobs.json")

    def __init__(self, headless: bool = True):
        self.headless = headless

    def load_ledger(self) -> Dict[str, Any]:
        from src.core.db.store import load_applications
        from src.core.user_context import user_id
        return load_applications(user_id(), portal="indeed")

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
        upsert_application(uid, job_id, entry, portal="indeed")
        mirror_ledger_entry_best_effort(self.LEDGER_FILE, job_id, entry)
        return load_applications(uid, portal="indeed")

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
        """Scrape Indeed and apply via Path 3 Adaptive Engine with SQLite job-level leases."""
        from src.automation.apply_cycle_helper import execute_leased_apply_cycle, filter_unapplied_jobs

        repo = ProfileRepository()
        if excluded_companies is None:
            excluded_companies = repo.get_excluded_companies()

        ledger = self.load_ledger()

        try:
            scraped = await safe_playwright_exec(_scrape_indeed_jobs, 30)
        except Exception as e:
            logger.error(f"[Indeed] Scrape failed: {e}")
            return {"status": "error", "source": "indeed", "message": str(e), "jobs_scraped": 0, "jobs_targeted": 0, "applications_executed": []}

        unapplied, already_applied_count, excluded_skipped_count = filter_unapplied_jobs(
            scraped,
            ledger,
            dry_run=dry_run,
            excluded_companies=excluded_companies,
            portal_label="Indeed",
        )
        apply_queue = unapplied[:max_jobs_to_apply]
        logger.info(f"[Indeed] Scraped={len(scraped)}, Unapplied={len(unapplied)}, Queue={len(apply_queue)}, Excluded={excluded_skipped_count}")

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
            portal="indeed",
            source_workflow=source_workflow,
            dry_run=dry_run,
            excluded_companies=excluded_companies,
            apply_fn=_apply_one,
            record_fn=self.record_ledger_entry,
            delay_seconds=5.0,
            portal_label="Indeed",
        )

        return {
            "status": "cycle_completed",
            "source": "indeed",
            "jobs_scraped": len(scraped),
            "already_applied_skipped": already_applied_count,
            "excluded_companies_skipped": excluded_skipped_count,
            "jobs_targeted": len(apply_queue),
            "applications_executed": applied_results,
            "dry_run": dry_run,
        }
