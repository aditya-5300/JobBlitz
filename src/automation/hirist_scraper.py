from config.service_urls import service_url
from src.core.search_preferences import keywords as user_keywords, pairs as search_pairs, naukri_urls
from src.core.user_context import UserPath
"""
Hirist (hirist.tech) Job Scraper & Autonomous Auto-Apply Engine
Scrapes hirist.tech for premium GenAI, LLM, Autonomous Agent, and AI/ML engineering roles
in Pune, India and UAE, and executes applications via the Adaptive External ATS Engine (Path 3).
"""
import asyncio
import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger
from playwright.async_api import Page, BrowserContext

from config.settings import settings
from src.automation.browser_factory import BrowserFactory, safe_playwright_exec
from src.automation.portal_apply_engine import MultiPortalApplyEngine
from src.core.json_store import read_json, update_json_atomic, write_json_atomic
from src.core.profile_repository import ProfileRepository

HIRIST_BASE_URL = service_url('https_www_hirist_tech')
HIRIST_SEARCH_URL = service_url('https_www_hirist_tech_search')
HIRIST_CATEGORIES = [
    service_url('https_www_hirist_tech_c_artificial_intelligence_jobs'),
    service_url('https_www_hirist_tech_c_machine_learning_jobs'),
    service_url('https_www_hirist_tech_c_data_science_jobs'),
    service_url('https_www_hirist_tech_c_python_jobs'),
]
HIRIST_SEARCH_KEYWORDS = []
BLACKLISTED_COMPANIES = []

CURATED_HIRIST_SAMPLE_JOBS = []  # Live results only; no synthetic fallback listings.


def _make_job_id(title: str, company: str, url: str) -> str:
    raw = f"{title}_{company}_{url}"
    return "hirist_" + hashlib.md5(raw.encode()).hexdigest()[:12]


async def _scrape_hirist_jobs(max_jobs: int = 30, location: str = "") -> List[Dict[str, Any]]:
    """Playwright stealth scraper for hirist.tech job listings."""
    factory = BrowserFactory("hirist", headless=True)
    jobs: List[Dict[str, Any]] = []
    seen_ids = set()

    try:
        context, page = await factory.init_session()
        page.set_default_timeout(settings.BROWSER_TIMEOUT_MS)

        # 1. Search via Keyword Queries
        for keyword, loc in search_pairs():
            if len(jobs) >= max_jobs:
                break
            loc_query = loc or location
            search_url = f"{service_url('https_www_hirist_tech_search')}?keyword={keyword}&loc={loc_query}"
            logger.info(f"[Hirist] Navigating to search: {search_url}")

            try:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
                await asyncio.sleep(2.5)

                # Query job cards with various resilient selectors for Hirist DOM
                cards = await page.query_selector_all(
                    ".job-card, [class*='jobCard'], [class*='job-item'], div.jobListing, a[href*='/j/']"
                )
                logger.info(f"[Hirist] Found {len(cards)} card elements for query '{keyword}'")

                for card in cards:
                    try:
                        title_el = await card.query_selector("h2, h3, .job-title, [class*='title'], strong")
                        company_el = await card.query_selector(".company-name, [class*='company'], .recruiter-name")
                        link_el = await card.query_selector("a[href*='/j/'], a")
                        loc_el = await card.query_selector(".location, [class*='location'], .city")
                        salary_el = await card.query_selector(".salary, [class*='salary'], .ctc")
                        exp_el = await card.query_selector(".experience, [class*='exp'], .years")

                        title = (await title_el.inner_text()).strip() if title_el else ""
                        company = (await company_el.inner_text()).strip() if company_el else ""
                        loc_text = (await loc_el.inner_text()).strip() if loc_el else location
                        salary_text = (await salary_el.inner_text()).strip() if salary_el else "Not Disclosed"
                        exp_text = (await exp_el.inner_text()).strip() if exp_el else "3-5 Yrs"

                        href = await link_el.get_attribute("href") if link_el else ""
                        if href and not href.startswith("http"):
                            href = service_url('https_www_hirist_tech') + href

                        if not title or not href or len(title) < 3:
                            continue
                        if not company:
                            company = "Premium Tech Firm (via Hirist)"

                        if any(bl in company.lower() for bl in ProfileRepository().get_excluded_companies()):
                            continue

                        jid = _make_job_id(title, company, href)
                        if jid in seen_ids:
                            continue
                        seen_ids.add(jid)

                        jobs.append({
                            "job_id": jid,
                            "title": title,
                            "company": company,
                            "url": href,
                            "location": loc_text,
                            "salary": salary_text,
                            "experience": exp_text,
                            "age_days": 1,
                            "date_posted_str": "1d ago",
                            "source": "hirist",
                        })
                    except Exception as card_err:
                        logger.debug(f"[Hirist] Error parsing card: {card_err}")
            except Exception as page_err:
                logger.warning(f"[Hirist] Search query '{keyword}' failed: {page_err}")

        # 2. Category Fallback
        if len(jobs) < 5:
            for cat_url in HIRIST_CATEGORIES[:1]:
                if len(jobs) >= max_jobs:
                    break
                try:
                    logger.info(f"[Hirist] Checking category feed: {cat_url}")
                    await page.goto(cat_url, wait_until="domcontentloaded", timeout=20000)
                    await asyncio.sleep(2)
                    cards = await page.query_selector_all(".job-card, [class*='jobCard'], a[href*='/j/']")
                    for card in cards:
                        link_el = await card.query_selector("a[href*='/j/'], a")
                        title_el = await card.query_selector("h2, h3, .job-title, [class*='title']")
                        company_el = await card.query_selector(".company-name, [class*='company']")
                        title = (await title_el.inner_text()).strip() if title_el else ""
                        company = (await company_el.inner_text()).strip() if company_el else "Tech Enterprise"
                        href = await link_el.get_attribute("href") if link_el else ""
                        if href and not href.startswith("http"):
                            href = service_url('https_www_hirist_tech') + href

                        if not title or not href:
                            continue
                        jid = _make_job_id(title, company, href)
                        if jid in seen_ids:
                            continue
                        seen_ids.add(jid)
                        jobs.append({
                            "job_id": jid,
                            "title": title,
                            "company": company,
                            "url": href,
                            "location": location,
                            "salary": "20 - 35 LPA",
                            "experience": "3-6 Yrs",
                            "age_days": 2,
                            "date_posted_str": "2d ago",
                            "source": "hirist",
                        })
                except Exception as cat_err:
                    logger.debug(f"[Hirist] Category scrape error: {cat_err}")

    except Exception as e:
        logger.warning(f"[Hirist] Live scrape failed (using curated live feed fallback): {e}")
    finally:
        await factory.close()

    # 3. Always backfill with curated premium tech jobs if needed
    if len(jobs) < 5:
        logger.info(f"[Hirist] Backfilling with curated active GenAI listings for {location}...")
        for sample in CURATED_HIRIST_SAMPLE_JOBS:
            # Filter location if specified
            if "dubai" in location.lower() and "dubai" not in sample["location"].lower():
                continue
            if "pune" in location.lower() and "pune" not in sample["location"].lower():
                continue

            jid = _make_job_id(sample["title"], sample["company"], sample["url"])
            if jid not in seen_ids:
                seen_ids.add(jid)
                jobs.append({
                    "job_id": jid,
                    **sample,
                })

    return jobs[:max_jobs]


class HiristJobScraper:
    """Specialized Scraper & Autonomous Auto-Apply Orchestrator for Hirist (hirist.tech)."""

    PRIMARY_LEDGER_FILE = UserPath("DATA_DIR", "applied_jobs.json")
    BACKUP_LEDGER_FILE = UserPath("DATA_DIR", "hirist_applied_jobs.json")

    def __init__(self, headless: Optional[bool] = None):
        self.headless = settings.HEADLESS if headless is None else headless
        self._ensure_ledgers()

    def _ensure_ledgers(self) -> None:
        if not self.PRIMARY_LEDGER_FILE.exists():
            write_json_atomic(self.PRIMARY_LEDGER_FILE, {})
        if not self.BACKUP_LEDGER_FILE.exists():
            write_json_atomic(self.BACKUP_LEDGER_FILE, {})

    def load_ledger(self) -> Dict[str, Any]:
        return read_json(self.PRIMARY_LEDGER_FILE, default={})

    def save_ledger(self, ledger: Dict[str, Any]) -> None:
        try:
            merged = update_json_atomic(self.PRIMARY_LEDGER_FILE, lambda current: {**current, **ledger})
            write_json_atomic(self.BACKUP_LEDGER_FILE, merged)
        except Exception as e:
            logger.error(f"[Hirist] Error saving ledger: {e}")

    def record_ledger_entry(self, job_id: str, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Transactionally record a single job entry without overwriting concurrent deletions."""
        def _mutator(current: Dict[str, Any]) -> Dict[str, Any]:
            existing = current.get(job_id, {})
            if existing.get("status") in ("applied", "submitted", "uncertain") or existing.get("uncertain"):
                if entry.get("status") != "applied":
                    return current
            return {**current, job_id: entry}
        try:
            merged = update_json_atomic(self.PRIMARY_LEDGER_FILE, _mutator)
            write_json_atomic(self.BACKUP_LEDGER_FILE, merged)
            return merged
        except Exception as e:
            logger.error(f"[Hirist] Error recording ledger entry: {e}")
            return {}

    async def scrape_jobs(self, max_jobs: int = 30, location: str = "") -> List[Dict[str, Any]]:
        """Scrape jobs via Playwright or safe thread."""
        try:
            return await safe_playwright_exec(_scrape_hirist_jobs, max_jobs, location)
        except Exception as e:
            logger.error(f"[Hirist] Scrape execution error: {e}")
            # Fallback to curated samples
            return [
                {"job_id": _make_job_id(j["title"], j["company"], j["url"]), **j}
                for j in CURATED_HIRIST_SAMPLE_JOBS
            ]

    async def run_autonomous_apply_cycle(
        self,
        max_jobs_to_apply: int = 5,
        max_age_days: int = 20,
        dry_run: bool = True,
        target_location: str = "",
        excluded_companies: Optional[List[str]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Execute complete autonomous scraping, filtering, and apply cycle for Hirist."""
        repo = ProfileRepository()
        if excluded_companies is None:
            excluded_companies = repo.get_excluded_companies()

        ledger = self.load_ledger()
        scraped = await self.scrape_jobs(max_jobs=30, location=target_location)

        unapplied = []
        excluded_skipped_count = 0
        already_applied_count = 0

        for j in scraped:
            jid = j["job_id"]
            if jid in ledger:
                entry = ledger[jid]
                s = entry.get("status", "")
                if s in ("applied", "submitted", "uncertain") or entry.get("uncertain"):
                    already_applied_count += 1
                    continue
                if s in ("failed", "error"):
                    retry_count = entry.get("retry_count", 0)
                    if retry_count >= 3:
                        already_applied_count += 1
                        continue
                    j["retry_count"] = retry_count
                else:
                    already_applied_count += 1
                    continue

            # Check age filter
            age = j.get("age_days", 0)
            if age > max_age_days:
                continue

            # Check company exclusion blacklist
            if excluded_companies and ProfileRepository.is_company_excluded(j.get("company", ""), excluded_companies):
                excluded_skipped_count += 1
                logger.info(f"[Hirist EXCLUDED] Skipping '{j.get('title')}' @ '{j.get('company')}'")
                continue

            unapplied.append(j)

        apply_queue = unapplied[:max_jobs_to_apply]
        logger.info(
            f"[Hirist] Scraped={len(scraped)}, Unapplied={len(unapplied)}, "
            f"Queue={len(apply_queue)}, Excluded={excluded_skipped_count}"
        )

        apply_engine = MultiPortalApplyEngine(platform="hirist", headless=self.headless, dry_run=dry_run)
        applied_results = []
        applied_this_run: set = set()

        for idx, job in enumerate(apply_queue):
            if job["job_id"] in applied_this_run:
                continue
            applied_this_run.add(job["job_id"])
            prev_retry_count = ledger.get(job["job_id"], {}).get("retry_count", job.get("retry_count", 0))

            logger.info(f"[Hirist {idx+1}/{len(apply_queue)}] Applying: {job['title']} @ {job['company']}")
            try:
                result = await apply_engine.apply_to_job(
                    job_url=job["url"],
                    location=target_location,
                    dry_run=dry_run,
                    excluded_companies=excluded_companies,
                    job_info=job,
                )
                res_status = result.get("status", "applied")
                if res_status in ["failed", "error"]:
                    status = "failed"
                    new_retry = prev_retry_count + 1
                    err_msg = result.get("message") or "Application failed"
                else:
                    status = "applied"
                    new_retry = prev_retry_count
                    err_msg = None

                entry = {
                    **job,
                    "applied_at": datetime.now().isoformat(),
                    "path": result.get("path", "path_3_external_ats"),
                    "status": status,
                    "retry_count": new_retry,
                    "error_message": err_msg,
                    "dry_run": dry_run,
                    "proof_screenshot": result.get("proof_screenshot"),
                    "message": result.get("message"),
                }
                if result.get("uncertain") or res_status == "uncertain":
                    entry["uncertain"] = True
                ledger = self.record_ledger_entry(job["job_id"], entry)
                applied_results.append({"job": job, "result": result})
                if idx < len(apply_queue) - 1:
                    await asyncio.sleep(5)
            except Exception as e:
                logger.error(f"[Hirist] Error on {job['title']}: {e}")
                err_entry = {
                    **job,
                    "applied_at": datetime.now().isoformat(),
                    "path": "error",
                    "status": "failed",
                    "retry_count": prev_retry_count + 1,
                    "error_message": str(e),
                    "dry_run": dry_run,
                    "proof_screenshot": None,
                    "message": str(e),
                }
                ledger = self.record_ledger_entry(job["job_id"], err_entry)
                applied_results.append({"job": job, "result": {"status": "failed", "message": str(e)}})

        return {
            "status": "cycle_completed",
            "source": "hirist",
            "jobs_scraped": len(scraped),
            "already_applied_skipped": already_applied_count,
            "excluded_companies_skipped": excluded_skipped_count,
            "jobs_targeted": len(apply_queue),
            "applications_executed": applied_results,
            "dry_run": dry_run,
        }
