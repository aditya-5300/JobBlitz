from config.service_urls import service_url
from src.core.profile_repository import ProfileRepository
from src.core.user_context import UserPath
import asyncio
import email
from html import escape
import json
import os
import smtplib
import uuid
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Dict, List, Optional

from config.settings import settings
from src.core.logger import logger
from src.automation.browser_factory import safe_playwright_exec
from src.automation.naukri_scraper import NaukriJobScraper


async def _execute_scraper_cycle(dry_run: bool, portals: list = None, source_workflow: str = "autopilot") -> Dict[str, Any]:
    """Execute autonomous apply cycle within dedicated Proactor event loop on Windows.
    Supports multi-portal aggregation: naukri (default), cutshort, indeed, wellfound."""
    if portals is None:
        portals = ["naukri"]
    
    all_results = {}
    total_scraped = 0
    total_applied = 0
    total_skipped = 0
    total_excluded = 0
    all_executions = []
    naukri_max_age = settings.MAX_JOB_AGE_DAYS
    naukri_loc = ""
    naukri_roles = []

    # Naukri (always primary)
    if "naukri" in portals:
        scraper = NaukriJobScraper(headless=True)
        naukri_loc = next(iter(ProfileRepository().load().get("preferences", {}).get("target_locations", [])), "")
        result = await scraper.run_autonomous_apply_cycle(
            max_jobs_to_apply=settings.APPLY_LIMIT,
            max_age_days=settings.MAX_JOB_AGE_DAYS,
            dry_run=dry_run,
            target_location=naukri_loc,
            source_workflow=source_workflow,
        )
        all_results["naukri"] = result
        total_scraped += result.get("jobs_scraped", 0)
        total_applied += result.get("jobs_targeted", 0)
        total_skipped += result.get("already_applied_skipped", 0)
        total_excluded += result.get("excluded_companies_skipped", 0)
        naukri_max_age = result.get("max_age_days", settings.MAX_JOB_AGE_DAYS)
        naukri_roles = list(result.get("roles") or [])
        all_executions.extend(result.get("applications_executed", []))

    # Secondary portals (Cutshort, Indeed, Wellfound, Hirist) live automation is ON HOLD for Naukri-only release
    for sec_portal in ("cutshort", "indeed", "wellfound", "hirist"):
        if sec_portal in portals and not dry_run:
            logger.warning(f"[CRON] Skipping secondary portal '{sec_portal}' in Live Mode (ON HOLD).")
            all_results[sec_portal] = {
                "status": "disabled_on_hold",
                "message": f"Secondary portal live automation for '{sec_portal}' is currently ON HOLD.",
            }

    # Cutshort
    if "cutshort" in portals and dry_run:
        try:
            from src.automation.cutshort_scraper import CutshortJobScraper
            cs_scraper = CutshortJobScraper(headless=True)
            cs_result = await cs_scraper.run_autonomous_apply_cycle(
                max_jobs_to_apply=settings.APPLY_LIMIT, dry_run=dry_run, source_workflow=source_workflow
            )
            all_results["cutshort"] = cs_result
            total_scraped += cs_result.get("jobs_scraped", 0)
            total_applied += cs_result.get("jobs_targeted", 0)
            all_executions.extend(cs_result.get("applications_executed", []))
        except Exception as e:
            logger.warning(f"[CRON] Cutshort cycle failed: {e}")
            all_results["cutshort"] = {"status": "error", "message": str(e)}

    # Indeed
    if "indeed" in portals and dry_run:
        try:
            from src.automation.indeed_scraper import IndeedJobScraper
            indeed_scraper = IndeedJobScraper(headless=True)
            indeed_result = await indeed_scraper.run_autonomous_apply_cycle(
                max_jobs_to_apply=settings.APPLY_LIMIT, dry_run=dry_run, source_workflow=source_workflow
            )
            all_results["indeed"] = indeed_result
            total_scraped += indeed_result.get("jobs_scraped", 0)
            total_applied += indeed_result.get("jobs_targeted", 0)
            all_executions.extend(indeed_result.get("applications_executed", []))
        except Exception as e:
            logger.warning(f"[CRON] Indeed cycle failed: {e}")
            all_results["indeed"] = {"status": "error", "message": str(e)}

    # Wellfound
    if "wellfound" in portals and dry_run:
        try:
            from src.automation.wellfound_scraper import WellfoundJobScraper
            wf_scraper = WellfoundJobScraper(headless=True)
            wf_result = await wf_scraper.run_autonomous_apply_cycle(
                max_jobs_to_apply=settings.APPLY_LIMIT, dry_run=dry_run, source_workflow=source_workflow
            )
            all_results["wellfound"] = wf_result
            total_scraped += wf_result.get("jobs_scraped", 0)
            total_applied += wf_result.get("jobs_targeted", 0)
            all_executions.extend(wf_result.get("applications_executed", []))
        except Exception as e:
            logger.warning(f"[CRON] Wellfound cycle failed: {e}")
            all_results["wellfound"] = {"status": "error", "message": str(e)}

    # Hirist
    if "hirist" in portals and dry_run:
        try:
            from src.automation.hirist_scraper import HiristJobScraper
            hirist_scraper = HiristJobScraper(headless=True)
            hirist_result = await hirist_scraper.run_autonomous_apply_cycle(
                max_jobs_to_apply=settings.APPLY_LIMIT, dry_run=dry_run, source_workflow=source_workflow
            )
            all_results["hirist"] = hirist_result
            total_scraped += hirist_result.get("jobs_scraped", 0)
            total_applied += hirist_result.get("jobs_targeted", 0)
            all_executions.extend(hirist_result.get("applications_executed", []))
        except Exception as e:
            logger.warning(f"[CRON] Hirist cycle failed: {e}")
            all_results["hirist"] = {"status": "error", "message": str(e)}

    naukri_res = all_results.get("naukri") or {}
    from src.automation.naukri_session import MESSAGES
    cycle_status = naukri_res.get("status", "cycle_completed")
    if cycle_status not in ("quota_blocked", "shutdown", "stopped", *MESSAGES):
        cycle_status = "cycle_completed"
    return {
        "status": cycle_status,
        "stop_reason": naukri_res.get("stop_reason"),
        "quota_blocked": bool(naukri_res.get("quota_blocked", False)),
        "quota_reason": naukri_res.get("quota_reason"),
        "portals_run": portals,
        "jobs_scraped": total_scraped,
        "jobs_targeted": total_applied,
        "attempt_summary": all_results.get("naukri", {}).get("attempt_summary"),
        "already_applied_skipped": total_skipped,
        "excluded_companies_skipped": total_excluded,
        "max_age_days": naukri_max_age,
        "target_location": naukri_loc,
        "roles": naukri_roles,
        "applications_executed": all_executions,
        "portal_results": all_results,
        "dry_run": dry_run,
    }


class HourlyApplyCron:
    """Hourly background autonomous scraper and auto-apply cron job.

    Executes every 1 hour, discovers fresh GenAI listings (<= 20d),
    applies through Path 1, 2, or 3, and dispatches a comprehensive
    application digest to the candidate's email.
    """

    CRON_FILE = UserPath("DATA_DIR", "cron_history.json")
    DEFAULT_INTERVAL_SECONDS = 3600  # 1 hour
    SUPPORTED_PORTALS = ["naukri", "cutshort", "indeed", "wellfound", "hirist"]
    ON_HOLD_PORTALS = {"cutshort", "indeed", "wellfound", "hirist"}

    @classmethod
    def _sanitize_portals(cls, portals: Optional[List[str]], dry_run: Optional[bool] = None) -> List[str]:
        effective_dry = settings.CRON_DRY_RUN if dry_run is None else bool(dry_run)
        raw = [str(p).strip().lower() for p in (portals or []) if str(p).strip().lower() in cls.SUPPORTED_PORTALS]
        if not effective_dry:
            raw = [p for p in raw if p not in cls.ON_HOLD_PORTALS]
        return raw or ["naukri"]

    def __init__(self, recipient_email: str = ""):
        self.DEFAULT_INTERVAL_SECONDS = max(60, settings.CRON_INTERVAL_SECONDS)
        self.recipient_email = recipient_email or ProfileRepository().load().get("personal", {}).get("email", "")
        self.is_running = False
        self._task: Optional[asyncio.Task] = None
        self.last_run: Optional[str] = None
        self.next_run: Optional[str] = None
        self.total_cycles: int = 0
        self.active_portals: List[str] = ["naukri"]
        # Explicit UI-provided dry_run override; falls back to settings.CRON_DRY_RUN when None
        self.dry_run: Optional[bool] = None
        self.last_cycle_status: Optional[str] = None
        self.last_cycle_error: Optional[str] = None
        self._cycle_in_progress: bool = False
        self._load_history()

    def set_active_portals(self, portals: List[str]) -> None:
        """Dynamically configure which portals the hourly cron aggregates."""
        self.active_portals = self._sanitize_portals(portals, dry_run=self.dry_run)

    def _load_history(self) -> None:
        from src.core.db.store import load_cron_state
        from src.core.user_context import user_id
        data = load_cron_state(user_id())
        if isinstance(data, dict):
            self.last_run = data.get("last_run")
            self.next_run = data.get("next_run")
            self.total_cycles = data.get("total_cycles", 0)
            if "dry_run" in data and data["dry_run"] is not None:
                self.dry_run = data["dry_run"]
            if "active_portals" in data and isinstance(data["active_portals"], list):
                self.active_portals = self._sanitize_portals(data["active_portals"], dry_run=self.dry_run)
            latest = data.get("latest_summary")
            if isinstance(latest, dict):
                self.last_cycle_status = latest.get("status")
                if self.last_cycle_status in ("failed", "paused_error"):
                    self.last_cycle_error = latest.get("message")

    def _compute_initial_delay_seconds(self) -> float:
        """Return remaining cooldown seconds until next_run, or 0.0 if due/missed."""
        now = datetime.now()
        target_dt: Optional[datetime] = None
        if self.next_run:
            try:
                target_dt = datetime.fromisoformat(self.next_run)
            except Exception:
                target_dt = None
        if target_dt is None and self.last_run:
            try:
                target_dt = datetime.fromisoformat(self.last_run) + timedelta(seconds=self.DEFAULT_INTERVAL_SECONDS)
            except Exception:
                target_dt = None
        if target_dt is not None and target_dt > now:
            return max(0.0, (target_dt - now).total_seconds())
        return 0.0

    def _save_history(self, cycle_summary: Optional[Dict[str, Any]] = None) -> None:
        from src.core.db.store import save_cron_state
        from src.core.json_store import write_json_atomic
        from src.core.user_context import user_id
        history = {
            "is_running": self.is_running,
            "dry_run": self.dry_run if self.dry_run is not None else settings.CRON_DRY_RUN,
            "last_run": self.last_run,
            "next_run": self.next_run,
            "total_cycles": self.total_cycles,
            "active_portals": self.active_portals,
            "latest_summary": cycle_summary,
            "updated_at": datetime.now().isoformat(),
        }
        save_cron_state(user_id(), history)
        write_json_atomic(self.CRON_FILE, history, indent=2)

    def start(self, portals: Optional[List[str]] = None, dry_run: Optional[bool] = None) -> Dict[str, Any]:
        """Start the background 1-hour cron loop."""
        profile=ProfileRepository().load()
        if not profile.get("personal",{}).get("full_name") or not profile.get("personal",{}).get("email") or not profile.get("preferences",{}).get("keywords"):
            return {"status":"needs_profile","message":"Save your name, email and search keywords before starting the scheduler."}
        self.recipient_email=profile["personal"]["email"]
        if dry_run is not None:
            self.dry_run = dry_run
        self.active_portals = self._sanitize_portals(portals or self.active_portals, dry_run=self.dry_run)

        if self.is_running and self._task and not self._task.done():
            return {
                "status": "already_running",
                "message": "Hourly cron is already active.",
                "active_portals": self.active_portals,
            }

        self.is_running = True
        self._save_history()
        self._task = asyncio.create_task(self._cron_loop())
        logger.info(f"Hourly Autonomous Apply Cron started across {self.active_portals}. Recipient: {self.recipient_email}")
        return {
            "status": "started",
            "interval_seconds": self.DEFAULT_INTERVAL_SECONDS,
            "recipient": self.recipient_email,
            "active_portals": self.active_portals,
        }

    def stop(self) -> Dict[str, Any]:
        """Stop the background cron loop."""
        self.is_running = False
        self._save_history()
        if self._task and not self._task.done():
            self._task.cancel()
        logger.info("Hourly Autonomous Apply Cron stopped.")
        return {"status": "stopped", "message": "Hourly cron stopped successfully."}

    def get_status(self) -> Dict[str, Any]:
        """Return current status of the hourly cron job."""
        try:
            apply_limit = int(getattr(settings, "APPLY_LIMIT", 100) or 100)
        except Exception:
            apply_limit = 100
        return {
            "scheduler_enabled": self.is_running,
            "is_running": self.is_running and bool(self._task and not self._task.done()),
            "last_run": self.last_run,
            "next_run": self.next_run,
            "total_cycles": self.total_cycles,
            "recipient_email": self.recipient_email,
            "active_portals": self.active_portals,
            "frequency": f"Every {self.DEFAULT_INTERVAL_SECONDS} seconds",
            "dry_run": self.dry_run if self.dry_run is not None else settings.CRON_DRY_RUN,
            "apply_limit": apply_limit,
            "last_cycle_status": self.last_cycle_status,
            "last_cycle_error": self.last_cycle_error,
        }

    @staticmethod
    def _compute_next_run_after_cycle(
        cycle_start: datetime,
        cycle_end: datetime,
        interval_seconds: int,
    ) -> datetime:
        """Compute next aligned 60-minute tick, skipping missed intervals if a cycle overruns."""
        interval = max(60, int(interval_seconds))
        elapsed = max(0.0, (cycle_end - cycle_start).total_seconds())
        missed_intervals = int(elapsed // interval)
        return cycle_start + timedelta(seconds=(missed_intervals + 1) * interval)

    async def _cron_loop(self) -> None:
        """Loop running on a 60-minute cadence, honoring restart cooldown and skipping missed ticks on overrun."""
        initial_delay = self._compute_initial_delay_seconds()
        if initial_delay > 0:
            logger.info(f"[CRON] Cooldown active on startup; waiting {initial_delay:.1f}s until {self.next_run}.")
            try:
                await asyncio.sleep(initial_delay)
            except asyncio.CancelledError:
                logger.info("[CRON] Hourly cron loop cancelled during startup cooldown.")
                return

        while self.is_running:
            sleep_seconds = float(self.DEFAULT_INTERVAL_SECONDS)
            try:
                from config.settings import load_user_settings
                from src.core.user_context import user_id, current_settings
                current_settings.set(load_user_settings(user_id()))
                self.DEFAULT_INTERVAL_SECONDS = max(60, settings.CRON_INTERVAL_SECONDS)
                self.recipient_email = ProfileRepository().load().get("personal", {}).get("email", "")
                cycle_start = datetime.now()
                self.last_run = cycle_start.isoformat()

                effective_dry_run = self.dry_run if self.dry_run is not None else settings.CRON_DRY_RUN
                effective_portals = self._sanitize_portals(self.active_portals, dry_run=effective_dry_run)
                self.active_portals = effective_portals
                if "naukri" in effective_portals:
                    from src.automation.naukri_scraper import NaukriJobScraper
                    pre_health = NaukriJobScraper.check_session_health()
                    if not pre_health.get("healthy") and pre_health.get("reason") == "access_denied":
                        logger.warning(f"[CRON] Skipping cycle because Naukri access is blocked: {pre_health.get('message')}")
                        self.last_cycle_status = "access_denied"
                        self.last_cycle_error = pre_health.get("message")
                        cycle_end = datetime.now()
                        next_dt = self._compute_next_run_after_cycle(cycle_start, cycle_end, self.DEFAULT_INTERVAL_SECONDS)
                        self.next_run = next_dt.isoformat()
                        sleep_seconds = max(1.0, (next_dt - cycle_end).total_seconds())
                        continue
                logger.info(f"[CRON] Running hourly autonomous apply cycle #{self.total_cycles + 1} across {effective_portals} (dry_run={effective_dry_run})...")
                summary = await self.run_single_cycle(dry_run=effective_dry_run, portals=effective_portals)

                self.total_cycles += 1
                self.last_cycle_status = str(summary.get("status") or "cycle_completed")
                self.last_cycle_error = None
                cycle_end = datetime.now()
                next_dt = self._compute_next_run_after_cycle(cycle_start, cycle_end, self.DEFAULT_INTERVAL_SECONDS)
                self.next_run = next_dt.isoformat()
                sleep_seconds = max(1.0, (next_dt - cycle_end).total_seconds())
                self._save_history(summary)

                # Send email report only for executed cycles (suppress on overlap guard)
                if summary.get("status") != "skipped_overlap":
                    await self._send_email_report(summary)

            except asyncio.CancelledError:
                logger.info("[CRON] Hourly cron loop cancelled.")
                break
            except Exception as e:
                err_id = uuid.uuid4().hex[:10]
                is_integrity = "IntegrityError" in type(e).__name__ or "UNIQUE constraint" in str(e)
                logger.error(f"[CRON] Error during hourly cycle (ref={err_id}, integrity={is_integrity}): {e}")
                if is_integrity:
                    self.is_running = False
                    self.last_cycle_status = "paused_error"
                    self.last_cycle_error = f"Queue integrity error (ref: {err_id}). Autopilot paused."
                    self.next_run = None
                    self._save_history({
                        "status": "paused_error",
                        "error_code": "queue_integrity_error",
                        "correlation_id": err_id,
                        "message": self.last_cycle_error,
                    })
                    break
                self.last_cycle_status = "failed"
                self.last_cycle_error = f"Autopilot cycle failed safely (ref: {err_id})."
                cycle_end = datetime.now()
                next_dt = self._compute_next_run_after_cycle(datetime.now(), cycle_end, self.DEFAULT_INTERVAL_SECONDS)
                self.next_run = next_dt.isoformat()
                sleep_seconds = max(1.0, (next_dt - cycle_end).total_seconds())
                self._save_history({
                    "status": "failed",
                    "error_code": "cycle_error",
                    "correlation_id": err_id,
                    "message": self.last_cycle_error,
                })

            await asyncio.sleep(sleep_seconds)

    async def run_single_cycle(self, dry_run: bool = False, portals: Optional[list] = None) -> Dict[str, Any]:
        """Execute one autonomous apply cycle across multi-portal feeds safely, preventing same-scheduler overlap."""
        if self._cycle_in_progress:
            logger.warning("[CRON] Previous autopilot cycle still in progress; skipping overlapping cycle.")
            return {
                "status": "skipped_overlap",
                "message": "Previous autopilot cycle is still in progress.",
                "jobs_scraped": 0,
                "jobs_targeted": 0,
                "applications_executed": [],
                "dry_run": dry_run,
            }
        self._cycle_in_progress = True
        try:
            effective_portals = [p.strip().lower() for p in (portals or ["naukri"]) if p.strip()] or ["naukri"]
            return await safe_playwright_exec(_execute_scraper_cycle, dry_run, effective_portals, "autopilot")
        finally:
            self._cycle_in_progress = False

    async def _send_email_report(self, cycle_data: Dict[str, Any]) -> bool:
        """Format and dispatch the email summary report to the candidate."""
        raw_status = str(cycle_data.get("status") or "cycle_completed").strip().lower()
        if raw_status == "skipped_overlap":
            logger.info("[CRON] Suppressing email digest for skipped_overlap cycle.")
            return False

        jobs_targeted = int(cycle_data.get("jobs_targeted", 0) or 0)
        jobs_scraped = int(cycle_data.get("jobs_scraped", 0) or 0)
        skipped = int(cycle_data.get("already_applied_skipped", 0) or 0)
        excluded_skipped = int(cycle_data.get("excluded_companies_skipped", 0) or 0)
        executed = cycle_data.get("applications_executed", [])
        is_dry = bool(cycle_data.get("dry_run", settings.CRON_DRY_RUN))
        mode_label = "Dry-Run" if is_dry else "LIVE"
        max_age_days = int(cycle_data.get("max_age_days") or settings.MAX_JOB_AGE_DAYS or 30)

        profile = ProfileRepository().load()
        prefs = profile.get("preferences", {}) if isinstance(profile, dict) else {}
        target_locs = cycle_data.get("target_location") or ", ".join(prefs.get("target_locations") or []) or "Configured Locations"
        target_roles = ", ".join(cycle_data.get("roles") or prefs.get("keywords") or []) or "Configured Roles"

        applied_cnt = sum(1 for x in executed if str((x.get("result") or {}).get("status", "")).lower() in ("applied", "submitted"))
        uncertain_cnt = sum(1 for x in executed if bool((x.get("result") or {}).get("uncertain")) or str((x.get("result") or {}).get("status", "")).lower() == "uncertain")
        failed_cnt = sum(1 for x in executed if str((x.get("result") or {}).get("status", "")).lower() in ("failed", "error"))

        summary = cycle_data.get("attempt_summary") or {}
        attempt_details = ""
        if summary:
            applied_cnt, uncertain_cnt, failed_cnt = summary["applied"], summary["uncertain"], summary["failed"]
            reasons = ", ".join(f"{escape(k)}: {v}" for k, v in summary["skipped_by_reason"].items())
            attempt_details = (
                f"<p>Inspected {summary['inspected']} · Attempted {summary['attempted']} · "
                f"Pending {summary['pending']} · Skipped by reason: {reasons or 'none'}</p>"
            )
        inspected = summary.get("inspected", jobs_targeted)
        if raw_status == "quota_blocked" or cycle_data.get("quota_blocked"):
            outcome_label = "Quota-Blocked"
        elif raw_status in ("shutdown", "interrupted", "cancelled") or summary.get("stop_reason") in (
            "lease_lost", "interrupted", "shutdown"
        ):
            outcome_label = "Interrupted"
        elif raw_status in ("failed", "error", "stopped", "session_expired", "session_partial", "session_missing", "auth_unverified", "account_mismatch", "access_denied", "challenge", "invalid_response", "network_error", "rate_limited") or (inspected > 0 and applied_cnt == 0 and uncertain_cnt == 0 and failed_cnt > 0):
            outcome_label = "Failed"
        elif jobs_scraped == 0 and inspected == 0:
            outcome_label = "Empty"
        else:
            outcome_label = "Completed"

        subject = f"[JobBlitz {mode_label}] {outcome_label} Cycle Digest ({max_age_days}d · {datetime.now().strftime('%d %b %H:%M')})"

        # Build clean HTML email body
        items_html = ""
        for item in executed:
            j = item.get("job", {})
            r = item.get("result", {})
            status_color = "#10b981" if "success" in r.get("status", "") or "applied" in r.get("status", "") else "#f59e0b"
            items_html += f"""
            <tr style="border-bottom: 1px solid #334155;">
                <td style="padding: 10px; font-weight: bold; color: #f8fafc;">{j.get('title', 'Role')}</td>
                <td style="padding: 10px; color: #38bdf8;">{j.get('company', 'Company')}</td>
                <td style="padding: 10px; color: #94a3b8;">{j.get('date_posted_str', 'Fresh')}</td>
                <td style="padding: 10px; color: #c084fc;">{r.get('path', 'Applied')}</td>
                <td style="padding: 10px; font-weight: bold; color: {status_color};">{r.get('status', 'Completed')}</td>
            </tr>
            """

        if not items_html:
            empty_msg = (
                "Portal daily quota limit reached; live submissions paused safely."
                if outcome_label == "Quota-Blocked"
                else "No new eligible listings executed during this cycle."
            )
            items_html = f"<tr><td colspan='5' style='padding: 12px; color: #94a3b8; text-align: center;'>{empty_msg}</td></tr>"

        html_content = f"""
        <html>
        <body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0f172a; color: #e2e8f0; padding: 20px;">
            <div style="max-width: 650px; margin: 0 auto; background-color: #1e293b; border-radius: 12px; border: 1px solid #334155; overflow: hidden;">
                <div style="background: linear-gradient(135deg, #059669, #0284c7); padding: 20px; color: #ffffff;">
                    <h2 style="margin: 0; font-size: 20px;">JobBlitz Autonomous Digest ({mode_label} · {outcome_label})</h2>
                    <p style="margin: 5px 0 0; opacity: 0.9; font-size: 13px;">{target_locs} · {target_roles} (&le;{max_age_days}d)</p>
                </div>
                <div style="padding: 20px;">
                    {attempt_details}
                    <div style="display: flex; gap: 10px; margin-bottom: 20px;">
                        <div style="background-color: #0f172a; padding: 12px; border-radius: 8px; flex: 1; text-align: center; border: 1px solid #334155;">
                            <span style="display: block; font-size: 11px; color: #94a3b8;">Fresh Jobs (&le;{max_age_days}d)</span>
                            <strong style="font-size: 18px; color: #f8fafc;">{jobs_scraped}</strong>
                        </div>
                        <div style="background-color: #0f172a; padding: 12px; border-radius: 8px; flex: 1; text-align: center; border: 1px solid #334155;">
                            <span style="display: block; font-size: 11px; color: #94a3b8;">Applied / Uncertain / Failed</span>
                            <strong style="font-size: 16px; color: #10b981;">{applied_cnt} / {uncertain_cnt} / {failed_cnt}</strong>
                        </div>
                        <div style="background-color: #0f172a; padding: 12px; border-radius: 8px; flex: 1; text-align: center; border: 1px solid #334155;">
                            <span style="display: block; font-size: 11px; color: #94a3b8;">Already In Ledger</span>
                            <strong style="font-size: 18px; color: #f59e0b;">{skipped}</strong>
                        </div>
                    </div>

                    <h3 style="font-size: 14px; margin-bottom: 10px; color: #e2e8f0;">Applications Executed in this Cycle:</h3>
                    <table style="width: 100%; border-collapse: collapse; font-size: 12px; text-align: left;">
                        <thead>
                            <tr style="background-color: #0f172a; color: #94a3b8; font-size: 11px; text-transform: uppercase;">
                                <th style="padding: 10px;">Role</th>
                                <th style="padding: 10px;">Company</th>
                                <th style="padding: 10px;">Age</th>
                                <th style="padding: 10px;">Path</th>
                                <th style="padding: 10px;">Status</th>
                            </tr>
                        </thead>
                        <tbody>
                            {items_html}
                        </tbody>
                    </table>
                    
                    <p style="margin-top: 20px; font-size: 11px; color: #64748b; text-align: center;">
                        Generated autonomously by Antigravity JobBlitz for {self.recipient_email}
                    </p>
                </div>
            </div>
        </body>
        </html>
        """

        # 1. Dispatch via SMTP if credentials exist in .env
        smtp_user = (settings.GMAIL_USER_EMAIL or self.recipient_email or "").strip()
        smtp_pass = (getattr(settings, "GMAIL_APP_PASSWORD", "") or "").replace(" ", "").strip()

        sent_via_smtp = False
        if smtp_user and smtp_pass:
            try:
                msg = MIMEMultipart("alternative")
                msg["Subject"] = subject
                msg["From"] = smtp_user
                msg["To"] = self.recipient_email
                msg.attach(MIMEText(html_content, "html"))

                # Try SSL 465 first, fallback to TLS 587
                try:
                    with smtplib.SMTP_SSL(service_url('smtp_host'), 465, timeout=12) as server:
                        server.login(smtp_user, smtp_pass)
                        server.sendmail(smtp_user, self.recipient_email, msg.as_string())
                    sent_via_smtp = True
                    logger.info(f"[CRON] Successfully dispatched email report to {self.recipient_email} via Gmail SSL (port 465).")
                except Exception as ssl_err:
                    logger.debug(f"[CRON] SSL 465 attempt failed: {ssl_err}. Trying TLS 587...")
                    with smtplib.SMTP(service_url('smtp_host'), 587, timeout=12) as server:
                        server.starttls()
                        server.login(smtp_user, smtp_pass)
                        server.sendmail(smtp_user, self.recipient_email, msg.as_string())
                    sent_via_smtp = True
                    logger.info(f"[CRON] Successfully dispatched email report to {self.recipient_email} via Gmail TLS (port 587).")
            except Exception as e:
                logger.warning(f"[CRON] Gmail SMTP send error: {e}. If using 2FA, generate a Google App Password at https://myaccount.google.com/apppasswords")

        # 2. Dispatch to webhook if configured (Discord, Slack, or generic webhook)
        webhook_url = settings.FALLBACK_WEBHOOK_URL or ""
        if webhook_url:
            try:
                import urllib.request
                from datetime import timezone
                is_discord = "discord.com/api/webhooks" in webhook_url or "discordapp.com/api/webhooks" in webhook_url

                if is_discord:
                    executed_lines = []
                    for idx, item in enumerate(executed[:6], 1):
                        j = item.get("job", {})
                        r = item.get("result", {})
                        p = r.get("path", "unknown").replace("_", " ").title()
                        s = r.get("status", "completed").replace("_", " ").title()
                        executed_lines.append(f"**{idx}. {j.get('company', 'Unknown')}** - {j.get('title', 'Role')}\n└ *{p}* • `{s}`")

                    app_desc = "\n".join(executed_lines) if executed_lines else "No new applications executed in this cycle."

                    discord_payload = {
                        "username": "JobBlitz Autopilot",
                        "avatar_url": service_url('https_img_icons8_com_color_96_artificial_intelligence_png'),
                        "embeds": [
                            {
                                "title": f"🚀 Autonomous Apply Digest ({datetime.now().strftime('%d %b %H:%M')})",
                                "color": 0x10b981 if jobs_targeted > 0 else 0x06b6d4,
                                "description": f"**Applications Processed:** `{jobs_targeted}` | **Fresh Scanned:** `{jobs_scraped}`\n**Skipped (Ledger):** `{skipped}` | **Blacklisted:** `{excluded_skipped}`\n\n### Application Results:\n{app_desc}",
                                "fields": [
                                    {"name": "🎯 Target Locations", "value": target_locs, "inline": True},
                                    {"name": "💼 Roles", "value": target_roles[:200], "inline": True},
                                    {"name": "⚙️ Execution", "value": f"{mode_label} ({outcome_label}, {max_age_days}d)", "inline": True}
                                ],
                                "footer": {"text": "Antigravity Autonomous JobBlitz"},
                                "timestamp": datetime.now(timezone.utc).isoformat()
                            }
                        ]
                    }
                    hook_data = json.dumps(discord_payload).encode("utf-8")
                else:
                    generic_payload = {
                        "text": f"🚀 JobBlitz Digest: {jobs_targeted} applications processed, {jobs_scraped} fresh jobs scanned.",
                        "content": f"🚀 JobBlitz Digest: {jobs_targeted} applications processed, {jobs_scraped} fresh jobs scanned.",
                        "subject": subject,
                        "cycle_data": {
                            "jobs_targeted": jobs_targeted,
                            "jobs_scraped": jobs_scraped,
                            "skipped": skipped,
                            "excluded_skipped": excluded_skipped
                        }
                    }
                    hook_data = json.dumps(generic_payload).encode("utf-8")

                req = urllib.request.Request(
                    webhook_url,
                    data=hook_data,
                    headers={"Content-Type": "application/json", "User-Agent": "JobBlitzOrchestrator"}
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    logger.info(f"[CRON] Successfully dispatched digest summary to webhook ({webhook_url[:35]}...). HTTP {resp.status}")
            except Exception as hook_err:
                logger.warning(f"[CRON] Webhook dispatch notice: {hook_err}")

        # 3. Always save structured HTML report in dedicated reports directory
        settings.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        digest_file = settings.REPORTS_DIR / f"email_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.html"
        with open(digest_file, "w", encoding="utf-8") as f:
            f.write(html_content)
        logger.info(f"[CRON] Hourly email digest generated and saved to: {digest_file} (Recipient: {self.recipient_email})")
        return sent_via_smtp or True


# Global singleton instance
_user_crons = {}
class UserCronProxy:
    def __getattr__(self, name):
        from src.core.user_context import user_id
        uid=user_id()
        if uid not in _user_crons: _user_crons[uid]=HourlyApplyCron()
        return getattr(_user_crons[uid],name)
hourly_cron_service = UserCronProxy()
