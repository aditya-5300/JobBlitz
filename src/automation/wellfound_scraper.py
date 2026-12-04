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
        data = {}
        if self.LEDGER_FILE.exists():
            try:
                with open(self.LEDGER_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                data = {}
        if not data and self.BACKUP_LEDGER_FILE.exists():
            try:
                with open(self.BACKUP_LEDGER_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                pass
        return data

    def save_ledger(self, ledger: Dict[str, Any]) -> None:
        merged = update_json_atomic(self.LEDGER_FILE, lambda current: {**current, **ledger})
        try:
            write_json_atomic(self.BACKUP_LEDGER_FILE, merged)
        except Exception:
            pass

    def record_ledger_entry(self, job_id: str, entry: Dict[str, Any]) -> Dict[str, Any]:
        """Transactionally record a single job entry without overwriting concurrent deletions."""
        def _mutator(current: Dict[str, Any]) -> Dict[str, Any]:
            existing = current.get(job_id, {})
            if existing.get("status") in ("applied", "submitted", "uncertain") or existing.get("uncertain"):
                if entry.get("status") != "applied":
                    return current
            return {**current, job_id: entry}
        merged = update_json_atomic(self.LEDGER_FILE, _mutator)
        try:
            write_json_atomic(self.BACKUP_LEDGER_FILE, merged)
        except Exception:
            pass
        return merged

    async def run_autonomous_apply_cycle(
        self,
        max_jobs_to_apply: int = 5,
        max_age_days: int = 20,
        dry_run: bool = True,
        target_location: str = "",
        excluded_companies: Optional[List[str]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        repo = ProfileRepository()
        if excluded_companies is None:
            excluded_companies = repo.get_excluded_companies()

        ledger = self.load_ledger()
        try:
            scraped = await safe_playwright_exec(_scrape_wellfound_jobs, 30)
        except Exception as e:
            logger.error(f"[Wellfound] Scrape failed: {e}")
            return {"status": "error", "source": "wellfound", "message": str(e), "jobs_scraped": 0, "jobs_targeted": 0, "applications_executed": []}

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

            if excluded_companies and ProfileRepository.is_company_excluded(j.get("company", ""), excluded_companies):
                excluded_skipped_count += 1
                logger.info(f"[Wellfound EXCLUDED] Skipping '{j.get('title')}' @ '{j.get('company')}'")
                continue

            unapplied.append(j)

        apply_queue = unapplied[:max_jobs_to_apply]
        logger.info(f"[Wellfound] Scraped={len(scraped)}, Unapplied={len(unapplied)}, Queue={len(apply_queue)}, Excluded={excluded_skipped_count}")

        apply_engine = NaukriAutoApplyEngine(headless=self.headless, dry_run=dry_run)
        applied_results = []
        applied_this_run: set = set()

        for idx, job in enumerate(apply_queue):
            if job["job_id"] in applied_this_run:
                continue
            applied_this_run.add(job["job_id"])
            prev_retry_count = ledger.get(job["job_id"], {}).get("retry_count", job.get("retry_count", 0))
            logger.info(f"[Wellfound {idx+1}/{len(apply_queue)}] Applying: {job['title']} @ {job['company']}")
            try:
                result = await apply_engine.apply_to_job(
                    job_url=job["url"], location=target_location, dry_run=dry_run,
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
                logger.error(f"[Wellfound] Error on {job['title']}: {e}")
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
            "source": "wellfound",
            "jobs_scraped": len(scraped),
            "already_applied_skipped": already_applied_count,
            "excluded_companies_skipped": excluded_skipped_count,
            "jobs_targeted": len(apply_queue),
            "applications_executed": applied_results,
            "dry_run": dry_run,
        }
