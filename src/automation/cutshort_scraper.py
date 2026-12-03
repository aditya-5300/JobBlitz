from config.service_urls import service_url
from src.core.search_preferences import keywords as user_keywords, pairs as search_pairs, naukri_urls
from src.core.user_context import UserPath
"""
Cutshort Job Scraper & Auto-Apply Engine
Uses Cutshort's API to fetch GenAI/LLM/Agentic job listings and applies via
the Adaptive External ATS engine (Path 3).
"""
import asyncio
import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from loguru import logger

from config.settings import settings
from src.automation.browser_factory import safe_playwright_exec
from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
from src.core.json_store import update_json_atomic, write_json_atomic
from src.core.profile_repository import ProfileRepository

CUTSHORT_SEARCH_URL = service_url('https_cutshort_io_api_v1_jobs')
CUTSHORT_KEYWORDS = []
BLACKLISTED_COMPANIES = []


def _make_job_id(title: str, company: str, url: str) -> str:
    raw = f"{title}_{company}_{url}"
    return "cs_" + hashlib.md5(raw.encode()).hexdigest()[:12]


class CutshortJobScraper:
    """Scrapes Cutshort.io via API and applies via Adaptive External ATS."""

    LEDGER_FILE = UserPath("DATA_DIR", "applied_jobs.json")
    BACKUP_LEDGER_FILE = UserPath("DATA_DIR", "cutshort_applied_jobs.json")

    def __init__(self, headless: bool = True):
        self.headless = headless
        self.profile_repo = ProfileRepository()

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

    async def scrape_jobs(self, keywords: List[str] = None, max_jobs: int = 30) -> List[Dict[str, Any]]:
        """Fetch GenAI jobs from Cutshort API."""
        if keywords is None:
            keywords = user_keywords()
        
        jobs = []
        seen_ids = set()

        async with httpx.AsyncClient(timeout=15) as client:
            for kw in keywords[:4]:  # Limit API calls
                try:
                    resp = await client.get(
                        service_url('https_cutshort_io_api_v1_jobs'),
                        params={"q":kw, **ProfileRepository().load().get("preferences",{}).get("cutshort_filters",{})},
                        headers={"User-Agent": "Mozilla/5.0"},
                    )
                    if resp.status_code != 200:
                        logger.warning(f"[Cutshort] API returned {resp.status_code} for '{kw}'")
                        continue
                    data = resp.json()
                    listings = data.get("data", data.get("jobs", []))
                    for item in listings:
                        title = item.get("title", "")
                        company = item.get("company", {}).get("name", "") if isinstance(item.get("company"), dict) else item.get("company", "")
                        url = item.get("url") or item.get("external_url") or f"{service_url('cutshort_job_base')}/{item.get('id', '')}"
                        location = item.get("location", "")
                        
                        if not title or not company or not url:
                            continue
                        
                        # Blacklist check
                        if any(bl in company.lower() for bl in ProfileRepository().get_excluded_companies()):
                            continue
                        
                        job_id = _make_job_id(title, company, url)
                        if job_id in seen_ids:
                            continue
                        seen_ids.add(job_id)
                        
                        jobs.append({
                            "job_id": job_id,
                            "title": title,
                            "company": company,
                            "url": url,
                            "location": location,
                            "age_days": 0,
                            "date_posted_str": "Recent",
                            "source": "cutshort",
                        })
                        if len(jobs) >= max_jobs:
                            break
                except Exception as e:
                    logger.warning(f"[Cutshort] Error fetching '{kw}': {e}")
                
                if len(jobs) >= max_jobs:
                    break

        logger.info(f"[Cutshort] Scraped {len(jobs)} unique jobs across keywords")
        return jobs

    async def run_autonomous_apply_cycle(
        self,
        max_jobs_to_apply: int = 5,
        max_age_days: int = 20,
        dry_run: bool = True,
        target_location: str = "",
        excluded_companies: Optional[List[str]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Scrape Cutshort and apply via Path 3 Adaptive Engine."""
        repo = ProfileRepository()
        if excluded_companies is None:
            excluded_companies = repo.get_excluded_companies()

        ledger = self.load_ledger()
        scraped = await self.scrape_jobs()
        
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
                logger.info(f"[Cutshort EXCLUDED] Skipping '{j.get('title')}' @ '{j.get('company')}'")
                continue

            unapplied.append(j)

        apply_queue = unapplied[:max_jobs_to_apply]
        
        logger.info(f"[Cutshort] Scraped={len(scraped)}, Unapplied={len(unapplied)}, Queue={len(apply_queue)}, Excluded={excluded_skipped_count}")
        
        apply_engine = NaukriAutoApplyEngine(headless=self.headless, dry_run=dry_run)
        applied_results = []
        applied_this_run: set = set()

        for idx, job in enumerate(apply_queue):
            if job["job_id"] in applied_this_run:
                continue
            applied_this_run.add(job["job_id"])
            prev_retry_count = ledger.get(job["job_id"], {}).get("retry_count", job.get("retry_count", 0))
            
            logger.info(f"[Cutshort {idx+1}/{len(apply_queue)}] Applying: {job['title']} @ {job['company']}")
            try:
                result = await apply_engine.apply_to_job(
                    job_url=job["url"],
                    location=target_location,
                    dry_run=dry_run,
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
                logger.error(f"[Cutshort] Error on {job['title']}: {e}")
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
            "source": "cutshort",
            "jobs_scraped": len(scraped),
            "already_applied_skipped": already_applied_count,
            "excluded_companies_skipped": excluded_skipped_count,
            "jobs_targeted": len(apply_queue),
            "applications_executed": applied_results,
            "dry_run": dry_run,
        }
