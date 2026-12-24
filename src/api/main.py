from src.core.user_context import UserPath
import asyncio
import csv
import json
import os
import sys
import time
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import pytz
from fastapi import FastAPI, HTTPException, Request, UploadFile, File
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

# Enforce Windows Proactor Event Loop Policy for Playwright subprocesses
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from config.settings import settings
from src.core.logger import logger
from src.core.llm_router import LLMRouter
from src.core.env_manager import update_env_file
from src.core.locks import (
    enforce_single_process,
    get_active_worker_count,
    mark_shutting_down,
    release_process_lock,
    request_deferred_lock_release,
    wait_for_active_workers,
)
from src.core.profile_repository import ProfileRepository
from src.automation.browser_factory import safe_playwright_exec, BrowserFactory
from src.automation.sso_manager import SSOManager
from src.automation.naukri_session import quota_status
from src.automation.freshness_cron import (
    AlgorithmicFreshnessCron,
    bootstrap_interactive_session,
)
from src.agents.lead_generator.crm_agent import LeadGenerationCRMAgent
from src.agents.resume_tailor.tailor_graph import DynamicResumeTailorAgent
from src.agents.outreach_drafter.outreach_graph import ContextAwareOutreachAgent
from src.automation.auto_apply_orchestrator import AutoApplyOrchestrator
from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
from src.automation.naukri_scraper import NaukriJobScraper
from src.automation.portal_apply_engine import MultiPortalApplyEngine
from src.automation.pending_questions_manager import PendingQuestionsManager
from src.automation.hourly_apply_cron import hourly_cron_service
from src.agents.simulator.negotiation_engine import NegotiationSimulatorEngine

app = FastAPI(
    title="JobBlitz API",
    description="Command Center Backend for Autonomous Job Search in GenAI across Pune & Dubai",
    version="1.0.0",
)
enforce_single_process()


@app.on_event("startup")
async def _startup_phase2_recovery() -> None:
    """Initialize Phase 2 SQLite schema, reclaim expired job leases, and resume active cron users."""
    from src.core.db.engine import init_db
    from src.core.db.store import list_active_cron_users, recover_abandoned_quota_verify_slots, recover_expired_leases
    init_db()
    recovered = recover_expired_leases()
    if recovered:
        logger.info(f"[PHASE2-RECOVERY] Reclaimed {recovered} expired job lease(s) on startup.")
    recovered_slots = recover_abandoned_quota_verify_slots()
    if recovered_slots:
        logger.info(f"[PHASE2-RECOVERY] Cleared {recovered_slots} abandoned quota verification slot(s) on startup.")
    try:
        active_crons = list_active_cron_users()
        for row in active_crons:
            uid = row["user_id"]
            from config.settings import load_user_settings
            from src.core.user_context import current_settings, current_user
            t_user = current_user.set(uid)
            t_cfg = current_settings.set(load_user_settings(uid))
            try:
                res = hourly_cron_service.start(
                    portals=row.get("active_portals"),
                    dry_run=row.get("dry_run"),
                )
                logger.info(f"[PHASE2-RECOVERY] Resumed HourlyApplyCron for user {uid}: {res.get('status')}")
            finally:
                current_settings.reset(t_cfg)
                current_user.reset(t_user)
    except Exception as exc:
        logger.warning(f"[PHASE2-RECOVERY] Failed restoring active cron schedules: {exc}")


@app.on_event("shutdown")
async def _release_process_lock_on_shutdown() -> None:
    """Signal shutdown before teardown, drain active workers cleanly, then release process lock last."""
    mark_shutting_down()
    try:
        from src.automation.hourly_apply_cron import _CRON_INSTANCES
        for mgr in list(_CRON_INSTANCES.values()):
            try:
                if getattr(mgr, "_task", None) and not mgr._task.done():
                    mgr._task.cancel()
            except Exception:
                pass
    except Exception:
        pass
    drained = False
    try:
        drained = bool(await asyncio.to_thread(wait_for_active_workers, 8.0))
    except Exception:
        drained = False
    if request_deferred_lock_release():
        release_process_lock()
    else:
        logger.warning(
            f"[SHUTDOWN] {get_active_worker_count()} active worker(s) still running after drain timeout; "
            "keeping process lock held until cleanup finishes."
        )

# Comprehensive HTTP Request & Response Logging Middleware for All Routes
@app.middleware("http")
async def log_requests_middleware(request: Request, call_next):
    start_time = time.perf_counter()
    client_ip = request.client.host if request.client else "unknown"
    method = request.method
    url_path = request.url.path
    query_str = str(request.query_params)

    # Log incoming request (skip static asset poll noise to keep logs focused)
    is_api = url_path.startswith("/api") or url_path == "/"
    if is_api:
        logger.info(f"--> [{method}] {url_path} | Client: {client_ip} | Query: {query_str or 'None'}")

    try:
        response = await call_next(request)
        duration_ms = (time.perf_counter() - start_time) * 1000
        if is_api:
            logger.info(f"<-- [{method}] {url_path} | Status: {response.status_code} | Duration: {duration_ms:.2f}ms")
        return response
    except Exception as exc:
        duration_ms = (time.perf_counter() - start_time) * 1000
        logger.error(f"<xx [{method}] {url_path} | FAILED with error: {exc} | Duration: {duration_ms:.2f}ms", exc_info=True)
        raise exc

from src.core.accounts import router as account_router
from src.core.isolation import IsolationMiddleware
from src.core.user_context import user_id
app.include_router(account_router)
app.add_middleware(IsolationMiddleware)

@app.get("/login", response_class=HTMLResponse)
async def login_page():
    return HTMLResponse((Path(__file__).parent / "templates" / "login.html").read_text(encoding="utf-8"))

def private_asset_url(path):
    if not path:return None
    from urllib.parse import quote
    if str(path).startswith(("/screenshots/","/reports/","/resumes/","/logs/")):return str(path)
    candidate=Path(path).resolve()
    for area,root in (("screenshots",settings.SCREENSHOTS_DIR),("reports",settings.REPORTS_DIR),("resumes",settings.GENERATED_RESUMES_DIR),("logs",settings.LOGS_DIR)):
        if candidate.is_relative_to(root.resolve()):return "/"+area+"/"+quote(candidate.relative_to(root.resolve()).as_posix())
    return None

async def private_asset(asset_area: str, asset_path: str):
    # Registered last below so API and dashboard routes take precedence.
    roots = {"resumes":settings.GENERATED_RESUMES_DIR,"screenshots":settings.SCREENSHOTS_DIR,"reports":settings.REPORTS_DIR,"logs":settings.LOGS_DIR}
    root = roots.get(asset_area)
    if root is None: return JSONResponse({"detail":"Not found"},404)
    target=(root / asset_path).resolve()
    if not target.is_relative_to(root.resolve()) or not target.is_file(): return JSONResponse({"detail":"Not found"},404)
    import mimetypes
    headers={}
    if target.suffix.lower() in {".html",".htm"}:
        headers["Content-Security-Policy"]="sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"
    return FileResponse(target,media_type=mimetypes.guess_type(target.name)[0] or "application/octet-stream",filename=target.name,content_disposition_type="inline",headers=headers)

# =============================================================================
# REQUEST SCHEMAS
# =============================================================================
class FreshnessRequest(BaseModel):
    platform: str = "naukri"
    force: bool = True


class LeadSearchRequest(BaseModel):
    domain: str = ""
    location: Optional[str] = ""


class TailorResumeRequest(BaseModel):
    jd: str
    company: Optional[str] = "Target Company"
    location: Optional[str] = ""


class OutreachRequest(BaseModel):
    name: str = ""
    email: str = ""
    company: str = ""
    location: str = ""
    jd: str = ""


class AutoApplyRequest(BaseModel):
    @field_validator("url")
    @classmethod
    def validate_job_url(cls, value):
        from urllib.parse import urlsplit
        parsed=urlsplit(value)
        if parsed.scheme not in {"http","https"} or not parsed.hostname:
            raise ValueError("Enter an HTTP or HTTPS job URL")
        return value
    url: str
    location: str = ""
    dry_run: bool = True


class NaukriApplyRequest(BaseModel):
    @field_validator("job_url")
    @classmethod
    def validate_job_url(cls, value):
        return AutoApplyRequest.validate_job_url(value)
    job_url: str
    location: str = ""
    dry_run: bool = True
    excluded_companies: Optional[List[str]] = None


class ScrapeAndApplyRequest(BaseModel):
    supervised: bool = False
    limit: int = Field(default=5, ge=1, le=100)
    max_age_days: int = Field(default=30, ge=1, le=30)
    location: str = ""
    dry_run: bool = True
    excluded_companies: Optional[List[str]] = None
    portals: Optional[List[str]] = None


class ChatMessageRequest(BaseModel):
    message: str
    scenario: str = "pune_gcc"


class ResolveQuestionRequest(BaseModel):
    job_id: str
    question: str
    answer: str
    dry_run: bool = True


class ApiSettingsRequest(BaseModel):
    ollama_url: Optional[str] = None
    ollama_model: Optional[str] = None
    groq_api_key: Optional[str] = None
    groq_model: Optional[str] = None
    gemini_api_key: Optional[str] = None
    gemini_model: Optional[str] = None
    apollo_api_key: Optional[str] = None
    hunter_api_key: Optional[str] = None
    google_sheets_id: Optional[str] = None
    gmail_email: Optional[str] = None
    gmail_app_password: Optional[str] = None
    webhook_url: Optional[str] = None


class PortalSettingsRequest(BaseModel):
    naukri_username: Optional[str] = None
    naukri_password: Optional[str] = None
    bayt_username: Optional[str] = None
    bayt_password: Optional[str] = None
    gulf_window_start: Optional[int] = 10
    gulf_window_end: Optional[int] = 13
    current_offer_lpa: Optional[float] = None
    india_target_min: Optional[float] = None
    india_target_ideal: Optional[float] = None
    uae_target_min: Optional[int] = None
    uae_target_ideal: Optional[int] = None
    uae_relocation_status: Optional[str] = None


class BootstrapLoginRequest(BaseModel):
    platform: str = "naukri"
    timeout_seconds: int = 300


class SSOBootstrapRequest(BaseModel):
    platform: str = "naukri"
    timeout_seconds: int = 300


class SSOVerifyRequest(BaseModel):
    platform: str = "naukri"


class SSOImportRequest(BaseModel):
    platform: str = "naukri"
    raw_data: str


# =============================================================================
# ROUTES
# =============================================================================
@app.get("/", response_class=HTMLResponse)
async def serve_dashboard():
    """Serve the single-page Command Center Dashboard."""
    template_path = Path(__file__).parent / "templates" / "index.html"
    if template_path.exists():
        with open(template_path, "r", encoding="utf-8") as f:
            from config.service_urls import service_url
            from html import escape
            import re
            content = re.sub(r"\{\{ service_url:([a-z_]+) \}\}", lambda match: escape(service_url(match[1]), quote=True), f.read())
            return HTMLResponse(content=content)
    return HTMLResponse("<h1>JobBlitz Dashboard</h1>")


@app.get("/api/status")
async def get_system_status():
    """Return live system health, LLM tier status, and Gulf recruiter window."""
    router = LLMRouter()
    gulf_tz = pytz.timezone(settings.GULF_TIMEZONE)
    now_gst = datetime.now(gulf_tz)
    gulf_active = settings.GULF_WINDOW_START_HOUR <= now_gst.hour < settings.GULF_WINDOW_END_HOUR

    active_tier = "Tier 4: Deterministic Heuristic"
    if await router._try_ollama("test"):
        active_tier = f"Tier 1: Local Ollama ({settings.OLLAMA_MODEL})"
    elif settings.GROQ_API_KEY and not settings.GROQ_API_KEY.startswith("gsk_your_"):
        active_tier = f"Tier 2: Groq Cloud ({settings.GROQ_MODEL})"
    elif settings.GEMINI_API_KEY and not settings.GEMINI_API_KEY.startswith("AIzaSy_your_"):
        active_tier = f"Tier 3: Google Gemini ({settings.GEMINI_MODEL})"

    naukri_info = SSOManager("naukri").get_sso_info()
    bayt_mgr = SSOManager("bayt")
    indeed_mgr = SSOManager("indeed")
    cutshort_mgr = SSOManager("cutshort")
    wellfound_mgr = SSOManager("wellfound")
    hirist_mgr = SSOManager("hirist")
    from src.core.db.store import load_portal_quota_state
    quota = load_portal_quota_state(user_id(), "naukri")
    return {
        "status": "operational",
        "llm_tier": active_tier,
        "gulf_time_gst": now_gst.strftime("%H:%M:%S GST"),
        "gulf_window_active": gulf_active,
        "playwright_headless": settings.HEADLESS,
        "naukri_authenticated": naukri_info["authenticated"],
        "naukri_sso": naukri_info,
        "naukri_quota_status": quota_status(quota.get("blocked")),
        "bayt_authenticated": bayt_mgr.has_session(),
        "bayt_sso": bayt_mgr.get_sso_info(),
        "indeed_authenticated": indeed_mgr.has_session(),
        "indeed_sso": indeed_mgr.get_sso_info(),
        "cutshort_authenticated": cutshort_mgr.has_session(),
        "cutshort_sso": cutshort_mgr.get_sso_info(),
        "wellfound_authenticated": wellfound_mgr.has_session(),
        "wellfound_sso": wellfound_mgr.get_sso_info(),
        "hirist_authenticated": hirist_mgr.has_session(),
        "hirist_sso": hirist_mgr.get_sso_info(),
        "candidate": ProfileRepository().load().get("personal", {}),
    }


# =============================================================================
# ADMIN PANEL 1: ENTERPRISE APIS & LLM CONFIGURATION
# =============================================================================
@app.get("/api/settings/apis")
async def get_api_settings():
    """Get current Enterprise API and LLM configurations (secrets masked)."""
    from src.core.secrets import mask_secret
    return {
        "ollama_url": settings.OLLAMA_BASE_URL,
        "ollama_model": settings.OLLAMA_MODEL,
        "groq_api_key": mask_secret(settings.GROQ_API_KEY),
        "groq_api_key_configured": bool(settings.GROQ_API_KEY),
        "groq_model": settings.GROQ_MODEL,
        "gemini_api_key": mask_secret(settings.GEMINI_API_KEY),
        "gemini_api_key_configured": bool(settings.GEMINI_API_KEY),
        "gemini_model": settings.GEMINI_MODEL,
        "apollo_api_key": mask_secret(settings.APOLLO_API_KEY),
        "apollo_api_key_configured": bool(settings.APOLLO_API_KEY),
        "hunter_api_key": mask_secret(settings.HUNTER_API_KEY),
        "hunter_api_key_configured": bool(settings.HUNTER_API_KEY),
        "google_sheets_id": settings.GOOGLE_SHEETS_SPREADSHEET_ID or "",
        "gmail_email": settings.GMAIL_USER_EMAIL or "",
        "gmail_app_password": mask_secret(settings.GMAIL_APP_PASSWORD),
        "gmail_app_password_configured": bool(settings.GMAIL_APP_PASSWORD),
        "webhook_url": mask_secret(settings.FALLBACK_WEBHOOK_URL),
        "webhook_url_configured": bool(settings.FALLBACK_WEBHOOK_URL),
    }


@app.post("/api/settings/apis")
async def save_api_settings(req: ApiSettingsRequest):
    """Save Enterprise API and LLM configurations directly to .env."""
    updates = {}
    if req.ollama_url is not None: updates["OLLAMA_BASE_URL"] = req.ollama_url
    if req.ollama_model is not None: updates["OLLAMA_MODEL"] = req.ollama_model
    if req.groq_api_key is not None: updates["GROQ_API_KEY"] = req.groq_api_key
    if req.groq_model is not None: updates["GROQ_MODEL"] = req.groq_model
    if req.gemini_api_key is not None: updates["GEMINI_API_KEY"] = req.gemini_api_key
    if req.gemini_model is not None: updates["GEMINI_MODEL"] = req.gemini_model
    if req.apollo_api_key is not None: updates["APOLLO_API_KEY"] = req.apollo_api_key
    if req.hunter_api_key is not None: updates["HUNTER_API_KEY"] = req.hunter_api_key
    if req.google_sheets_id is not None: updates["GOOGLE_SHEETS_SPREADSHEET_ID"] = req.google_sheets_id
    if req.gmail_email is not None: updates["GMAIL_USER_EMAIL"] = req.gmail_email
    if req.gmail_app_password is not None: updates["GMAIL_APP_PASSWORD"] = req.gmail_app_password
    if req.webhook_url is not None: updates["FALLBACK_WEBHOOK_URL"] = req.webhook_url

    update_env_file(updates)

    # Sync back to settings object
    for k, v in updates.items():
        if hasattr(settings, k):
            pass  # settings persisted by update_env_file

    return {"status": "success", "message": "Your integration settings were saved."}


# =============================================================================
# ADMIN PANEL 2: JOB PORTAL INTEGRATIONS & RELOCATION SETTINGS
# =============================================================================
@app.get("/api/settings/portals")
async def get_portal_settings():
    """Get current Naukri, Bayt, and compensation settings (passwords masked)."""
    from src.core.secrets import mask_secret
    naukri_mgr = SSOManager("naukri")
    bayt_mgr = SSOManager("bayt")
    indeed_mgr = SSOManager("indeed")
    cutshort_mgr = SSOManager("cutshort")
    wellfound_mgr = SSOManager("wellfound")
    hirist_mgr = SSOManager("hirist")

    profile=ProfileRepository().load()
    comp=profile.get("compensation",{})
    comp_data={"india":{"current_offer":comp.get("current_offer_lpa"),"target_minimum":comp.get("expected_ctc_min_lpa"),"target_ideal":comp.get("expected_ctc_ideal_lpa")},"uae":{"target_minimum":comp.get("dubai_min_aed_monthly"),"target_ideal":comp.get("dubai_expected_aed_monthly")}}
    personal_data=profile.get("personal",{})
    return {
        "naukri_username": settings.NAUKRI_USERNAME or "",
        "naukri_password": mask_secret(settings.NAUKRI_PASSWORD),
        "naukri_password_configured": bool(settings.NAUKRI_PASSWORD),
        "naukri_has_session": naukri_mgr.has_session(),
        "naukri_sso": naukri_mgr.get_sso_info(),
        "bayt_username": settings.BAYT_USERNAME or "",
        "bayt_password": mask_secret(settings.BAYT_PASSWORD),
        "bayt_password_configured": bool(settings.BAYT_PASSWORD),
        "bayt_has_session": bayt_mgr.has_session(),
        "bayt_sso": bayt_mgr.get_sso_info(),
        "indeed_has_session": indeed_mgr.has_session(),
        "indeed_sso": indeed_mgr.get_sso_info(),
        "cutshort_has_session": cutshort_mgr.has_session(),
        "cutshort_sso": cutshort_mgr.get_sso_info(),
        "wellfound_has_session": wellfound_mgr.has_session(),
        "wellfound_sso": wellfound_mgr.get_sso_info(),
        "hirist_username": getattr(settings, "HIRIST_USERNAME", "") or "",
        "hirist_password": mask_secret(getattr(settings, "HIRIST_PASSWORD", "")),
        "hirist_password_configured": bool(getattr(settings, "HIRIST_PASSWORD", "")),
        "hirist_has_session": hirist_mgr.has_session(),
        "hirist_sso": hirist_mgr.get_sso_info(),
        "gulf_window_start": settings.GULF_WINDOW_START_HOUR,
        "gulf_window_end": settings.GULF_WINDOW_END_HOUR,
        "current_offer_lpa": comp_data.get("india", {}).get("current_offer", 0),
        "india_target_min": comp_data.get("india", {}).get("target_minimum", 0),
        "india_target_ideal": comp_data.get("india", {}).get("target_ideal", 0),
        "uae_target_min": comp_data.get("uae", {}).get("target_minimum", 0),
        "uae_target_ideal": comp_data.get("uae", {}).get("target_ideal", 0),
        "uae_relocation_status": personal_data.get("uae_relocation_status", ""),
    }


@app.post("/api/settings/portals")
async def save_portal_settings(req: PortalSettingsRequest):
    """Save portal credentials to .env and update compensation in profile_data.json."""
    env_updates = {}
    if req.naukri_username is not None: env_updates["NAUKRI_USERNAME"] = req.naukri_username
    if req.naukri_password is not None: env_updates["NAUKRI_PASSWORD"] = req.naukri_password
    if req.bayt_username is not None: env_updates["BAYT_USERNAME"] = req.bayt_username
    if req.bayt_password is not None: env_updates["BAYT_PASSWORD"] = req.bayt_password
    if req.gulf_window_start is not None: env_updates["GULF_WINDOW_START_HOUR"] = str(req.gulf_window_start)
    if req.gulf_window_end is not None: env_updates["GULF_WINDOW_END_HOUR"] = str(req.gulf_window_end)

    update_env_file(env_updates)
    for k, v in env_updates.items():
        if hasattr(settings, k):
            pass  # update_env_file already validated and updated this user setting

    repo=ProfileRepository(); profile=repo.load(); comp=profile.setdefault("compensation",{})
    for key,value in {"current_offer_lpa":req.current_offer_lpa,"expected_ctc_min_lpa":req.india_target_min,"expected_ctc_ideal_lpa":req.india_target_ideal,"dubai_min_aed_monthly":req.uae_target_min,"dubai_expected_aed_monthly":req.uae_target_ideal}.items():
        if value is not None: comp[key]=value
    if req.uae_relocation_status is not None: profile.setdefault("personal",{})["uae_relocation_status"]=req.uae_relocation_status
    repo.save(profile)
    return {"status": "success", "message": "Portal credentials and regional parameters updated successfully."}


# =============================================================================
# CANDIDATE PROFILE REPOSITORY ROUTES
# =============================================================================
@app.get("/api/profile")
async def get_candidate_profile():
    """Retrieve full candidate profile repository."""
    repo = ProfileRepository()
    return repo.load()


@app.post("/api/profile")
async def update_candidate_profile(data: Dict[str, Any]):
    """Update candidate profile repository with resume, summary, links, and Q&A."""
    repo = ProfileRepository()
    try:
        repo.save(data)
    except ValueError as exc:
        return JSONResponse({"detail":str(exc)},400)
    return {"status": "success", "message": "Candidate profile repository updated successfully."}


@app.post("/api/profile/upload-resume")
async def upload_candidate_resume(file: UploadFile = File(...)):
    """Upload and activate a custom PDF or DOCX resume."""
    try:
        raw_name = Path(file.filename).name
        # Sanitize filename (replace spaces, preserve extension)
        safe_name = raw_name.replace(" ", "_")
        lower_name = safe_name.lower()

        allowed_exts = (".pdf", ".docx", ".doc")
        if not any(lower_name.endswith(ext) for ext in allowed_exts):
            return JSONResponse(
                status_code=400,
                content={"status": "error", "message": "Supported formats: PDF, DOCX, DOC."}
            )

        settings.GENERATED_RESUMES_DIR.mkdir(parents=True, exist_ok=True)
        save_path = settings.GENERATED_RESUMES_DIR / safe_name
        content = await file.read()
        with open(save_path, "wb") as f:
            f.write(content)

        logger.info(f"Saved uploaded resume ({len(content)} bytes) to: {save_path}")

        # Persistent storage in data/resumes/candidate_resume.pdf
        persistent_dir = settings.DATA_DIR / "resumes"
        persistent_dir.mkdir(parents=True, exist_ok=True)
        persistent_path = persistent_dir / ("candidate_resume" + Path(safe_name).suffix.lower())
        with open(persistent_path, "wb") as pf:
            pf.write(content)

        upload_timestamp = datetime.now().isoformat()
        file_size_kb = round(len(content) / 1024, 2)
        resume_metadata = {
            "filename": safe_name,
            "upload_timestamp": upload_timestamp,
            "file_size_kb": file_size_kb,
            "file_path": str(persistent_path),
        }

        repo = ProfileRepository()
        profile = repo.load()
        profile["active_resume_filename"] = safe_name
        profile["resume_file"] = resume_metadata
        repo.save(profile)

        return {
            "status": "success",
            "filename": safe_name,
            "message": f"Resume '{safe_name}' uploaded and set as active.",
            "url": f"/resumes/{safe_name}",
            "resume_file": resume_metadata,
        }
    except Exception as e:
        logger.exception(f"Error handling resume upload: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


@app.get("/api/profile/resume")
async def get_active_candidate_resume():
    """Download or preview candidate's active persistent resume."""
    repo = ProfileRepository()
    persistent = repo.get_persistent_resume_path()
    if persistent and persistent.exists():
        return FileResponse(
            path=str(persistent),
            filename=persistent.name,
            media_type=__import__("mimetypes").guess_type(persistent.name)[0] or "application/octet-stream",
        )
    try:
        active_path = repo.get_resume_path()
        if active_path and active_path.exists():
            return FileResponse(
                path=str(active_path),
                filename=active_path.name,
                media_type=__import__("mimetypes").guess_type(active_path.name)[0] or "application/octet-stream",
            )
    except Exception:
        pass
    return JSONResponse(status_code=404, content={"status": "error", "message": "No active candidate resume found."})


async def _execute_sync_resume_to_naukri() -> Dict[str, Any]:
    engine = NaukriAutoApplyEngine(headless=True)
    return await engine.sync_resume_to_naukri()


@app.post("/api/profile/sync-to-naukri")
async def sync_resume_to_naukri_api():
    """Upload active candidate resume directly to live Naukri profile."""
    try:
        result = await safe_playwright_exec(_execute_sync_resume_to_naukri)
        return result
    except Exception as e:
        logger.error(f"Failed to sync resume to Naukri profile: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


# =============================================================================
# NAUKRI MULTI-PATH AUTO-APPLY ROUTES
# =============================================================================
@app.post("/api/naukri/auto-apply")
async def naukri_auto_apply_api(req: NaukriApplyRequest):
    """Execute 3-Path Naukri Auto-Apply Engine via the shared leased apply pipeline."""
    from src.automation.apply_cycle_helper import execute_leased_apply_cycle, filter_unapplied_jobs
    from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
    from src.automation.naukri_scraper import NaukriJobScraper
    from src.core.db.store import (
        classify_job_block_status,
        list_queue_items,
        load_portal_quota_state,
        mark_portal_quota_notified,
        resolve_canonical_job_id,
    )
    from src.core.locks import is_shutting_down
    from src.core.user_context import user_id

    logger.info(
        f"API Route: POST /api/naukri/auto-apply | URL: {req.job_url} | Location: {req.location} | "
        f"DryRun: {req.dry_run} | Excluded: {req.excluded_companies}"
    )

    url_ok, clean_url, canonical_id, url_err = _validate_naukri_probe_url(req.job_url)
    if not url_ok or not clean_url or not canonical_id:
        return JSONResponse(
            status_code=400,
            content={"status": "failed", "error_type": "invalid_naukri_url", "message": url_err},
        )

    if is_shutting_down():
        return JSONResponse(
            status_code=503,
            content={"status": "shutdown", "message": "Server shutting down before Naukri apply attempt."},
        )

    uid = user_id()
    job_key = resolve_canonical_job_id(uid, url=clean_url, portal="naukri") or canonical_id

    if not req.dry_run:
        quota_state = load_portal_quota_state(uid, "naukri")
        if quota_state.get("blocked"):
            mark_portal_quota_notified(uid, "naukri")
            return JSONResponse(
                status_code=409,
                content={
                    "status": "quota_blocked",
                    "quota_blocked": True,
                    "message": quota_state.get("message") or "Naukri daily application quota is currently blocked.",
                },
            )

    pre_health = NaukriJobScraper.check_session_health()
    if pre_health.get("reason") == "access_denied":
        return {
            "status": "stopped",
            "stop_reason": "auth_required",
            "path": "auth_required",
            "message": pre_health.get("message"),
        }

    from src.core.profile_repository import ProfileRepository
    effective_excluded = (
        req.excluded_companies
        if req.excluded_companies is not None
        else (ProfileRepository().load().get("excluded_companies") or [])
    )

    scraper = NaukriJobScraper(headless=True)
    ledger = scraper.load_applied_ledger()
    job_entry = {
        "job_id": job_key,
        "title": "",
        "company": "",
        "url": clean_url,
        "location": "",
        "portal": "naukri",
    }
    unapplied, _, _ = filter_unapplied_jobs(
        [job_entry],
        ledger,
        dry_run=req.dry_run,
        excluded_companies=effective_excluded,
        portal_label="Naukri",
    )
    active_leased = any(
        str(q.get("job_id") or "") == str(job_key) and str(q.get("portal") or "naukri").lower() == "naukri"
        for q in list_queue_items(uid, statuses=("leased",))
    )
    if not unapplied and not active_leased:
        # Permit explicit Manual Single URL retry for dismissed pre-submission needs_user_answer records
        # (Batch/Autopilot keep filter_unapplied_jobs protection); engine still verifies live Naukri #already-applied first.
        from src.core.db.store import load_pending_questions
        prev_entry = ledger.get(job_key) if isinstance(ledger, dict) else None
        if isinstance(prev_entry, dict):
            prev_status = str(prev_entry.get("status") or "").strip().lower()
            prev_attempt = str(prev_entry.get("attempt_state") or "").strip().lower()
            prev_retries = int(prev_entry.get("retry_count", 0) or 0)
            if (
                prev_status == "needs_user_answer"
                and not prev_entry.get("uncertain")
                and prev_attempt == "pre_submission"
                and prev_retries < 3
                and job_key not in load_pending_questions(uid)
            ):
                job_entry["retry_count"] = prev_retries
                unapplied = [job_entry]
    if not unapplied or active_leased:
        block_status, block_message = classify_job_block_status(uid, job_key, dry_run=req.dry_run)
        return JSONResponse(status_code=409, content={"status": block_status, "message": block_message})

    async def _run_manual_naukri_apply() -> list[Dict[str, Any]]:
        engine = NaukriAutoApplyEngine(headless=True, dry_run=req.dry_run)

        async def _apply_fn(job_obj: Dict[str, Any]) -> Dict[str, Any]:
            return await engine.apply_to_job(
                job_url=job_obj.get("url", clean_url),
                location=req.location,
                dry_run=req.dry_run,
                excluded_companies=effective_excluded,
                job_info=job_obj,
            )

        applied_results, _ = await execute_leased_apply_cycle(
            apply_queue=[job_entry],
            ledger=ledger,
            dry_run=req.dry_run,
            excluded_companies=effective_excluded,
            portal="naukri",
            source_workflow="direct_apply",
            apply_fn=_apply_fn,
            record_fn=scraper._record_ledger_entry,
            delay_seconds=0.0,
        )
        return applied_results

    try:
        applied_results = await safe_playwright_exec(_run_manual_naukri_apply)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error(f"Naukri auto-apply failed: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

    if not applied_results:
        if is_shutting_down():
            return JSONResponse(
                status_code=503,
                content={"status": "shutdown", "message": "Deferred cleanly during server shutdown (pre-submission)."},
            )
        block_status, block_message = classify_job_block_status(uid, job_key, dry_run=req.dry_run)
        return JSONResponse(status_code=409, content={"status": block_status, "message": block_message})

    result = dict(applied_results[0].get("result") or {})
    result.setdefault("job_id", job_key)
    proof_p = result.get("proof_screenshot")
    if proof_p:
        result["proof_screenshot"] = private_asset_url(proof_p)
    return result


async def _execute_scrape_and_apply(
    limit: int,
    max_age: int,
    location: str,
    dry_run: bool,
    excluded_companies: Optional[List[str]] = None,
    portals: Optional[List[str]] = None,
    supervised: bool = False,
) -> Dict[str, Any]:
    # Default to naukri only if no portals specified
    if not portals:
        portals = ["naukri"]
    selected = [p.strip().lower() for p in portals if p.strip()]
    if not selected:
        selected = ["naukri"]

    all_results = {}
    total_scraped = 0
    total_skipped = 0
    total_excluded = 0
    total_applied = 0
    all_executions = []

    # Secondary portals (Cutshort, Indeed, Wellfound, Hirist) live automation is ON HOLD for Naukri-only release
    for sec_portal in ("cutshort", "indeed", "wellfound", "hirist"):
        if sec_portal in selected and not dry_run:
            logger.warning(f"[API] Skipping secondary portal '{sec_portal}' in Live Mode (ON HOLD).")
            all_results[sec_portal] = {
                "status": "disabled_on_hold",
                "message": f"Secondary portal live automation for '{sec_portal}' is currently ON HOLD.",
            }
            selected = [p for p in selected if p != sec_portal]

    # 1. Naukri
    if "naukri" in selected:
        scraper = NaukriJobScraper(headless=True)
        res = await scraper.run_autonomous_apply_cycle(
            max_jobs_to_apply=limit,
            max_age_days=max_age,
            dry_run=dry_run,
            target_location=location,
            excluded_companies=excluded_companies,
            **({"supervised": True} if supervised else {}),
        )
        all_results["naukri"] = res
        total_scraped += res.get("jobs_scraped", 0)
        total_skipped += res.get("already_applied_skipped", 0)
        total_excluded += res.get("excluded_companies_skipped", 0)
        total_applied += res.get("jobs_targeted", 0)
        all_executions.extend(res.get("applications_executed", []))

    # 2. Indeed
    if "indeed" in selected:
        try:
            from src.automation.indeed_scraper import IndeedJobScraper
            ind_scraper = IndeedJobScraper(headless=True)
            res = await ind_scraper.run_autonomous_apply_cycle(
                max_jobs_to_apply=limit,
                max_age_days=max_age,
                dry_run=dry_run,
                target_location=location,
                excluded_companies=excluded_companies,
                source_workflow="batch_apply",
            )
            all_results["indeed"] = res
            total_scraped += res.get("jobs_scraped", 0)
            total_skipped += res.get("already_applied_skipped", 0)
            total_excluded += res.get("excluded_companies_skipped", 0)
            total_applied += res.get("jobs_targeted", 0)
            all_executions.extend(res.get("applications_executed", []))
        except Exception as e:
            logger.error(f"[API] Indeed apply cycle error: {e}")
            all_results["indeed"] = {"status": "error", "message": str(e)}

    # 3. Cutshort
    if "cutshort" in selected:
        try:
            from src.automation.cutshort_scraper import CutshortJobScraper
            cs_scraper = CutshortJobScraper(headless=True)
            res = await cs_scraper.run_autonomous_apply_cycle(
                max_jobs_to_apply=limit,
                max_age_days=max_age,
                dry_run=dry_run,
                target_location=location,
                excluded_companies=excluded_companies,
                source_workflow="batch_apply",
            )
            all_results["cutshort"] = res
            total_scraped += res.get("jobs_scraped", 0)
            total_skipped += res.get("already_applied_skipped", 0)
            total_excluded += res.get("excluded_companies_skipped", 0)
            total_applied += res.get("jobs_targeted", 0)
            all_executions.extend(res.get("applications_executed", []))
        except Exception as e:
            logger.error(f"[API] Cutshort apply cycle error: {e}")
            all_results["cutshort"] = {"status": "error", "message": str(e)}

    # 4. Wellfound
    if "wellfound" in selected:
        try:
            from src.automation.wellfound_scraper import WellfoundJobScraper
            wf_scraper = WellfoundJobScraper(headless=True)
            res = await wf_scraper.run_autonomous_apply_cycle(
                max_jobs_to_apply=limit,
                max_age_days=max_age,
                dry_run=dry_run,
                target_location=location,
                excluded_companies=excluded_companies,
                source_workflow="batch_apply",
            )
            all_results["wellfound"] = res
            total_scraped += res.get("jobs_scraped", 0)
            total_skipped += res.get("already_applied_skipped", 0)
            total_excluded += res.get("excluded_companies_skipped", 0)
            total_applied += res.get("jobs_targeted", 0)
            all_executions.extend(res.get("applications_executed", []))
        except Exception as e:
            logger.error(f"[API] Wellfound apply cycle error: {e}")
            all_results["wellfound"] = {"status": "error", "message": str(e)}

    # 5. Hirist (hirist.tech)
    if "hirist" in selected:
        try:
            from src.automation.hirist_scraper import HiristJobScraper
            hirist_scraper = HiristJobScraper(headless=True)
            res = await hirist_scraper.run_autonomous_apply_cycle(
                max_jobs_to_apply=limit,
                max_age_days=max_age,
                dry_run=dry_run,
                target_location=location,
                excluded_companies=excluded_companies,
                source_workflow="batch_apply",
            )
            all_results["hirist"] = res
            total_scraped += res.get("jobs_scraped", 0)
            total_skipped += res.get("already_applied_skipped", 0)
            total_excluded += res.get("excluded_companies_skipped", 0)
            total_applied += res.get("jobs_targeted", 0)
            all_executions.extend(res.get("applications_executed", []))
        except Exception as e:
            logger.error(f"[API] Hirist apply cycle error: {e}")
            all_results["hirist"] = {"status": "error", "message": str(e)}

    nk = all_results.get("naukri", {})
    from src.automation.naukri_session import MESSAGES
    stopped = nk.get("stop_reason") in (*MESSAGES, "auth_required")
    return {
        "status": "stopped" if stopped else (nk["status"] if supervised else "cycle_completed"),
        "stop_reason": nk.get("stop_reason") or (nk.get("status") if supervised else None),
        "portals_run": selected,
        "jobs_scraped": total_scraped,
        "already_applied_skipped": total_skipped,
        "excluded_companies_skipped": total_excluded,
        "jobs_targeted": total_applied,
        "attempt_summary": all_results.get("naukri", {}).get("attempt_summary"),
        "applications_executed": all_executions,
        "portal_results": all_results,
        "dry_run": dry_run,
    }


def _sanitized_error_response(exc: Exception, context: str, status_code: int = 500) -> JSONResponse:
    """Log technical diagnostics server-side and return a sanitized error payload with correlation ID."""
    import uuid as _uuid
    err_id = _uuid.uuid4().hex[:10]
    is_integrity = "IntegrityError" in type(exc).__name__ or "UNIQUE constraint" in str(exc)
    error_code = "queue_integrity_error" if is_integrity else "internal_error"
    logger.error(f"[ERR-{err_id}] {context} ({error_code}): {exc}")
    return JSONResponse(
        status_code=status_code,
        content={
            "status": "error",
            "error_code": error_code,
            "correlation_id": err_id,
            "message": f"Operation failed safely ({error_code}, ref: {err_id}). Please review server logs or try again later.",
        },
    )


@app.post("/api/naukri/scrape-and-apply")
@app.post("/api/multi-portal/scrape-and-apply")
async def scrape_and_apply_api(req: ScrapeAndApplyRequest):
    """Scrape selected job portals and apply concurrently using SQLite job-level leases."""
    active_portals = req.portals or ["naukri"]
    if req.supervised and (req.dry_run or active_portals != ["naukri"]):
        return JSONResponse(status_code=422, content={"status": "error", "message": "Supervision requires Live Batch Apply with only Naukri selected."})
    logger.info(
        f"API Route: POST /api/scrape-and-apply | Portals: {active_portals} | Limit: {req.limit} | "
        f"Location: {req.location} | DryRun: {req.dry_run} | ExcludedCompanies: {req.excluded_companies}"
    )
    try:
        result = await safe_playwright_exec(
            _execute_scrape_and_apply,
            req.limit,
            req.max_age_days,
            req.location,
            req.dry_run,
            req.excluded_companies,
            active_portals,
            req.supervised,
        )
        return result
    except Exception as e:
        return _sanitized_error_response(e, "Autonomous multi-portal scrape and apply failed")


@app.get("/api/naukri/applied-jobs")
@app.get("/api/jobs/applied")
@app.get("/api/applied-jobs")
async def get_applied_jobs_history():
    """Retrieve history of applied jobs from local ledger."""
    logger.info("API Route: GET /api/naukri/applied-jobs | Fetching ledger history")
    scraper = NaukriJobScraper()
    ledger = scraper.load_applied_ledger()
    jobs_list = sorted(ledger.values(), key=lambda x: x.get("applied_at", ""), reverse=True)
    jobs_list = [dict(item, proof_screenshot=private_asset_url(item.get("proof_screenshot"))) for item in jobs_list]
    return {
        "count": len(jobs_list),
        "jobs": jobs_list,
    }


class DeleteJobsRequest(BaseModel):
    job_ids: List[str]


def _remove_jobs_from_ledger_files(job_ids_to_delete: List[str]) -> Tuple[int, List[str], int, Dict[str, str]]:
    """Remove non-protected job IDs atomically from Phase 2 SQLite store, job_queue, and JSON mirrors."""
    from src.core.db.store import delete_applications_guarded, load_applications
    from src.core.json_store import get_path_lock, read_json, write_json_atomic
    from src.core.user_context import user_id
    uid = user_id()
    guard_res = delete_applications_guarded(uid, job_ids_to_delete)
    db_deleted = list(guard_res.get("deleted_ids") or [])
    protected = dict(guard_res.get("protected") or {})
    primary_file = settings.DATA_DIR / 'applied_jobs.json'

    deleted_set = set(db_deleted)
    allowed_targets = [str(j) for j in job_ids_to_delete if str(j) not in protected]
    if allowed_targets:
        with get_path_lock(primary_file):
            current_ledger = read_json(primary_file, default={})
            if not isinstance(current_ledger, dict):
                current_ledger = {}
            for jid in allowed_targets:
                if jid in current_ledger:
                    del current_ledger[jid]
                    deleted_set.add(jid)
            write_json_atomic(primary_file, current_ledger, indent=2)

        for backup_file in settings.DATA_DIR.glob("*_applied_jobs.json"):
            try:
                with get_path_lock(backup_file):
                    backup_data = read_json(backup_file, default={})
                    if isinstance(backup_data, dict):
                        for jid in allowed_targets:
                            backup_data.pop(jid, None)
                        write_json_atomic(backup_file, backup_data, indent=2)
            except Exception:
                logger.warning(f"Could not clean backup ledger {backup_file.name}")

    remaining_count = len(load_applications(uid))
    deleted_ids = list(deleted_set)
    return len(deleted_ids), deleted_ids, remaining_count, protected


@app.delete("/api/jobs/applied/{job_id}")
@app.delete("/api/applied-jobs/{job_id}")
@app.delete("/api/naukri/applied-jobs/{job_id}")
async def delete_single_applied_job(job_id: str):
    """Delete a single non-protected job entry from the applied jobs ledger."""
    logger.info(f"API Route: DELETE /api/jobs/applied/{job_id}")
    count, deleted, remaining, protected = _remove_jobs_from_ledger_files([job_id])
    if job_id in protected:
        reason = protected[job_id]
        return JSONResponse(
            status_code=409,
            content={
                "status": "protected",
                "message": f"Job '{job_id}' is protected ({reason}) and cannot be deleted.",
                "protected": protected,
                "deleted_count": 0,
                "remaining_count": remaining,
            },
        )
    if count == 0:
        return JSONResponse(status_code=404, content={"status": "not_found", "message": f"Job '{job_id}' not found in ledger."})
    return {
        "status": "success",
        "message": f"Job '{job_id}' deleted successfully from ledger.",
        "deleted_count": count,
        "deleted_ids": deleted,
        "remaining_count": remaining,
    }


@app.post("/api/jobs/applied/delete")
@app.post("/api/applied-jobs/delete")
@app.post("/api/jobs/delete")
async def delete_bulk_applied_jobs(req: DeleteJobsRequest):
    """Delete multiple non-protected job entries from the applied jobs ledger."""
    logger.info(f"API Route: POST /api/jobs/applied/delete | Request to delete {len(req.job_ids)} jobs")
    if not req.job_ids:
        return {"status": "success", "message": "No job IDs provided.", "deleted_count": 0, "deleted_ids": [], "protected_count": 0, "protected": {}, "remaining_count": 0}
    count, deleted, remaining, protected = _remove_jobs_from_ledger_files(req.job_ids)
    msg = f"Deleted {count} job(s) from ledger."
    if protected:
        msg += f" Protected {len(protected)} record(s) from deletion."
    return {
        "status": "success",
        "message": msg,
        "deleted_count": count,
        "deleted_ids": deleted,
        "protected_count": len(protected),
        "protected": protected,
        "remaining_count": remaining,
    }


class RetryFailedRequest(BaseModel):
    dry_run: Optional[bool] = None


async def _execute_retry_failed_jobs(dry_run: bool) -> Dict[str, Any]:
    from src.core.locks import is_shutting_down, register_active_worker, unregister_active_worker

    if is_shutting_down():
        return {
            "status": "shutdown",
            "message": "Server shutting down; retry_failed aborted before claiming jobs.",
            "retried_count": 0,
            "jobs_retried": [],
        }

    register_active_worker()
    try:
        return await _execute_retry_failed_jobs_impl(dry_run)
    finally:
        unregister_active_worker()


async def _execute_retry_failed_jobs_impl(dry_run: bool) -> Dict[str, Any]:
    from urllib.parse import urlparse
    from src.automation.submission_state import (
        ATTEMPT_CONFIRMED,
        ATTEMPT_PRE_SUBMISSION,
        ATTEMPT_SUBMITTED_UNCONFIRMED,
        ATTEMPT_UNKNOWN,
        classify_attempt_state,
        classify_outcome,
        should_requeue_on_shutdown,
    )
    from src.core.locks import is_shutting_down

    scraper = NaukriJobScraper()
    ledger = scraper.load_applied_ledger()

    failed_jobs = []
    for jid, entry in list(ledger.items()):
        status = entry.get("status", "").lower()
        if entry.get("uncertain") or status == "uncertain":
            continue
        if status in ["failed", "error"]:
            failed_jobs.append(entry)

    logger.info(f"[RETRY-FAILED] Located {len(failed_jobs)} failed/error applications in ledger.")

    if not failed_jobs:
        return {
            "status": "completed",
            "message": "No failed applications found in ledger to retry.",
            "retried_count": 0,
            "jobs_retried": [],
        }

    retried_results = []
    import uuid as _uuid
    from src.core.db.store import (
        claim_specific_job,
        complete_job_lease,
        load_portal_quota_state,
        mark_portal_quota_notified,
        set_portal_quota_blocked,
        upsert_application,
    )
    from src.core.user_context import user_id as _user_id
    uid = _user_id()
    if not dry_run:
        q_state = load_portal_quota_state(uid, "naukri")
        if q_state.get("blocked"):
            if not q_state.get("notified"):
                logger.warning(f"[RETRY-FAILED] Naukri daily quota blocked for {uid}: {q_state.get('message')}")
                mark_portal_quota_notified(uid, "naukri")
            return {
                "status": "quota_blocked",
                "quota_blocked": True,
                "message": q_state.get("message") or "Naukri daily application quota is currently blocked.",
                "retried_count": 0,
                "jobs_retried": [],
            }
    worker_id = f"retry_failed:{_uuid.uuid4().hex[:8]}"

    for job in failed_jobs:
        if is_shutting_down():
            logger.warning("[RETRY-FAILED] Shutdown detected before claiming next job; stopping cleanly.")
            break
        if not dry_run and load_portal_quota_state(uid, "naukri").get("blocked"):
            logger.warning("[RETRY-FAILED] Naukri quota blocked mid-run; stopping cleanly.")
            break

        job_id = job.get("job_id")
        job_url = job.get("url") or job.get("job_url")
        if not job_id or not job_url:
            continue

        claim = claim_specific_job(
            uid,
            job_id,
            worker_id=worker_id,
            lease_seconds=300,
            portal=job.get("source") or "naukri",
            source_workflow="retry_failed",
            payload=job,
            dry_run=dry_run,
        )
        if claim is None:
            logger.info(f"[RETRY-FAILED] Skipping {job_id}: currently leased or protected by ledger.")
            continue

        if is_shutting_down():
            complete_job_lease(
                uid,
                claim["queue_id"],
                worker_id,
                "queued",
                error_message="Deferred cleanly before retry execution (shutdown).",
                requeue_on_shutdown=True,
            )
            break

        prev_count = int(job.get("retry_count", 0) or 0)
        new_count = prev_count + 1
        source = (job.get("source") or "").lower()

        # Identify target portal strictly
        url_lower = job_url.lower()
        host = (urlparse(job_url).hostname or "").lower()
        if source == "cutshort" or job_id.startswith("cs_") or "cutshort.io" in url_lower:
            portal = "cutshort"
        elif source == "indeed" or job_id.startswith("ind_") or "indeed.com" in url_lower:
            portal = "indeed"
        elif source == "wellfound" or job_id.startswith("wf_") or "wellfound.com" in url_lower:
            portal = "wellfound"
        elif source == "hirist" or job_id.startswith("hirist_") or "hirist.tech" in url_lower or "hirist.com" in url_lower:
            portal = "hirist"
        else:
            portal = "naukri"

        logger.info(f"[RETRY-FAILED] Retrying {job.get('title')} @ {job.get('company')} via {portal.upper()} (attempt {new_count})...")

        try:
            from src.automation.apply_cycle_helper import LeaseLostError, run_with_lease_heartbeat

            if portal != "naukri" and not dry_run:
                hold_msg = f"Secondary portal live automation for '{portal}' is currently ON HOLD (Naukri-only release)."
                complete_job_lease(uid, claim["queue_id"], worker_id, "failed", error_message=hold_msg)
                retried_results.append({
                    "job_id": job_id,
                    "title": job.get("title"),
                    "company": job.get("company"),
                    "portal": portal,
                    "status": "disabled_on_hold",
                    "message": hold_msg,
                })
                continue

            if portal == "naukri":
                pre_health = NaukriJobScraper.check_session_health()
                if pre_health.get("reason") == "access_denied":
                    complete_job_lease(
                        uid,
                        claim["queue_id"],
                        worker_id,
                        "queued",
                        error_message=pre_health.get("message") or "Naukri denied access.",
                        requeue_on_shutdown=True,
                    )
                    return {
                        "status": "stopped",
                        "stop_reason": "auth_required",
                        "message": pre_health.get("message"),
                        "retried_count": len(retried_results),
                        "jobs_retried": retried_results,
                    }
                engine = NaukriAutoApplyEngine(headless=True, dry_run=dry_run)
                apply_coro = engine.apply_to_job(
                    job_url=job_url,
                    location=job.get("location", ""),
                    dry_run=dry_run,
                    job_info=job,
                )
            else:
                engine = MultiPortalApplyEngine(platform=portal, headless=True, dry_run=dry_run)
                apply_coro = engine.apply_to_job(
                    job_url=job_url,
                    location=job.get("location", ""),
                    dry_run=dry_run,
                    job_info=job,
                )

            res = await run_with_lease_heartbeat(
                uid=uid,
                queue_id=claim["queue_id"],
                worker_id=worker_id,
                coro=apply_coro,
                lease_seconds=300,
                heartbeat_interval=60.0,
            )

            res_status = str(res.get("status") or "").strip().lower()
            raw_msg = str(res.get("message") or "")
            attempt_state = classify_attempt_state(res)

            if res.get("quota_blocked") or res_status == "quota_blocked":
                set_portal_quota_blocked(
                    uid,
                    portal,
                    reason=str(res.get("error_type") or "daily_quota_expired"),
                    workflow="retry_failed",
                    message=raw_msg or "Naukri daily application quota exhausted.",
                )
                if attempt_state == ATTEMPT_PRE_SUBMISSION:
                    complete_job_lease(
                        uid,
                        claim["queue_id"],
                        worker_id,
                        "queued",
                        error_message=raw_msg or "Deferred on Naukri daily quota limit.",
                        requeue_on_shutdown=True,
                    )
                else:
                    complete_job_lease(
                        uid,
                        claim["queue_id"],
                        worker_id,
                        "uncertain",
                        error_message=raw_msg or "Portal daily quota observed after click; status uncertain.",
                        dry_run=dry_run,
                        applied_at=datetime.now().isoformat(),
                        proof_screenshot=res.get("proof_screenshot"),
                    )
                retried_results.append({
                    "job_id": job_id,
                    "title": job.get("title"),
                    "company": job.get("company"),
                    "portal": portal,
                    "result": res,
                    "status": "quota_blocked",
                })
                break

            if should_requeue_on_shutdown(res, is_shutdown=is_shutting_down()):
                complete_job_lease(
                    uid,
                    claim["queue_id"],
                    worker_id,
                    "queued",
                    error_message="Deferred cleanly during server shutdown (pre-submission).",
                    requeue_on_shutdown=True,
                )
                break

            res_path = res.get("path", job.get("path", "unknown"))
            final_status, q_status, err_msg, attempt_state = classify_outcome(
                res, dry_run=dry_run, is_shutdown=is_shutting_down()
            )
            if res_path == "already_applied" and res_status in ("applied", "already_applied"):
                final_status = "applied"
                q_status = "completed"
                err_msg = None

            proven_no_reach = (
                res.get("clicked_apply") is False
                and res.get("naukri_reached") is False
                and not res.get("apply_click_started")
                and attempt_state == ATTEMPT_PRE_SUBMISSION
            )
            effective_retry_count = prev_count if proven_no_reach else new_count

            from src.core.json_store import update_json_atomic
            retry_entry = {
                **job,
                "applied_at": datetime.now().isoformat(),
                "path": res_path,
                "status": final_status,
                "retry_count": effective_retry_count,
                "error_message": err_msg,
                "dry_run": dry_run,
                "proof_screenshot": res.get("proof_screenshot") or job.get("proof_screenshot"),
                "message": raw_msg or err_msg or f"Retried via {portal}.",
                "attempt_state": attempt_state,
            }
            if final_status == "uncertain":
                retry_entry["uncertain"] = True

            complete_job_lease(
                uid,
                claim["queue_id"],
                worker_id,
                q_status,
                error_message=err_msg,
                dry_run=dry_run,
                applied_at=retry_entry["applied_at"],
                proof_screenshot=retry_entry.get("proof_screenshot"),
            )
            upsert_application(uid, job_id, retry_entry, portal=portal, require_existing=True)

            def _apply_retry_update(cur: Dict[str, Any]) -> Dict[str, Any]:
                if job_id not in cur:
                    # Preserve concurrent deletion/clear by user
                    return cur
                existing = cur.get(job_id, {})
                if existing.get("status") in ("applied", "submitted") and final_status != "applied":
                    return cur
                return {**cur, job_id: retry_entry}

            update_json_atomic(scraper.APPLIED_LEDGER_PATH, _apply_retry_update)
            retried_results.append({
                "job_id": job_id,
                "title": job.get("title"),
                "company": job.get("company"),
                "portal": portal,
                "result": res,
                "status": final_status,
                "path": res_path,
            })
            if portal == "naukri" and (
                res_path == "auth_required"
                or res.get("error_type") in ("access_denied", "session_expired", "challenge", "rate_limited")
                or "403" in raw_msg.lower()
                or "denied access" in raw_msg.lower()
            ):
                return {"status": "stopped", "stop_reason": "auth_required",
                        "message": "Naukri access could not be verified. Retry stopped.",
                        "retried_count": len(retried_results), "jobs_retried": retried_results}
            if is_shutting_down():
                break
            await asyncio.sleep(2)
        except LeaseLostError as e:
            logger.warning(f"[RETRY-FAILED] {e} (job={job_id})")
            lost_entry = {
                **job,
                "applied_at": datetime.now().isoformat(),
                "status": "uncertain",
                "uncertain": True,
                "retry_count": prev_count,
                "error_message": str(e),
                "dry_run": dry_run,
                "message": str(e),
            }
            upsert_application(uid, job_id, lost_entry, portal=portal, require_existing=True)
            retried_results.append({
                "job_id": job_id,
                "title": job.get("title"),
                "company": job.get("company"),
                "portal": portal,
                "status": "uncertain",
                "error": str(e),
            })
        except asyncio.CancelledError:
            complete_job_lease(
                uid,
                claim["queue_id"],
                worker_id,
                "uncertain",
                error_message="Retry cancelled mid-flight; status uncertain until reconciled.",
            )
            upsert_application(
                uid,
                job_id,
                {
                    **job,
                    "status": "uncertain",
                    "uncertain": True,
                    "dry_run": dry_run,
                    "error_message": "Retry cancelled mid-flight; status uncertain until reconciled.",
                    "message": "Retry cancelled mid-flight; status uncertain until reconciled.",
                },
                portal=portal,
                require_existing=True,
            )
            raise
        except Exception as e:
            logger.error(f"[RETRY-FAILED] Exception retrying {job.get('title')}: {e}")
            from src.core.json_store import update_json_atomic
            err_retry_entry = {
                **job,
                "applied_at": datetime.now().isoformat(),
                "status": "failed",
                "retry_count": new_count,
                "error_message": str(e),
                "dry_run": dry_run,
                "message": f"Retry error: {e}",
            }
            complete_job_lease(uid, claim["queue_id"], worker_id, "failed", error_message=str(e))
            upsert_application(uid, job_id, err_retry_entry, portal=portal, require_existing=True)

            def _apply_retry_err(cur: Dict[str, Any]) -> Dict[str, Any]:
                if job_id not in cur:
                    return cur
                if cur.get(job_id, {}).get("status") in ("applied", "submitted"):
                    return cur
                return {**cur, job_id: err_retry_entry}

            update_json_atomic(scraper.APPLIED_LEDGER_PATH, _apply_retry_err)
            retried_results.append({
                "job_id": job_id,
                "title": job.get("title"),
                "company": job.get("company"),
                "portal": portal,
                "status": "failed",
                "error": str(e),
            })

    return {
        "status": "completed",
        "message": f"Retried {len(retried_results)} failed application(s).",
        "retried_count": len(retried_results),
        "jobs_retried": retried_results,
    }


@app.post("/api/jobs/retry-failed")
async def retry_failed_applications(req: Optional[RetryFailedRequest] = None):
    """Collect failed/error jobs and retry concurrently using SQLite job-level leases."""
    # Default safely to dry_run=True when callers omit the execution mode.
    dry_run = req.dry_run if (req and req.dry_run is not None) else True
    logger.info(f"API Route: POST /api/jobs/retry-failed | DryRun: {dry_run}")
    try:
        return await safe_playwright_exec(_execute_retry_failed_jobs, dry_run)
    except Exception as e:
        logger.error(f"Error in retry_failed_applications: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


class ReconcileJobRequest(BaseModel):
    job_id: str
    resolution: str  # "mark_applied" or "mark_failed"


@app.post("/api/jobs/reconcile")
async def reconcile_job_api(req: ReconcileJobRequest):
    """Explicitly reconcile an uncertain application as verified-applied or safe-to-retry failed."""
    from src.core.db.store import reconcile_uncertain_job
    from src.core.user_context import user_id

    if req.resolution not in ("mark_applied", "mark_failed"):
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "resolution must be 'mark_applied' or 'mark_failed'."},
        )
    ok = reconcile_uncertain_job(user_id(), req.job_id, resolution=req.resolution)
    if not ok:
        return JSONResponse(
            status_code=404,
            content={"status": "error", "message": f"Job '{req.job_id}' not found."},
        )
    return {"status": "reconciled", "job_id": req.job_id, "resolution": req.resolution}


@app.get("/api/queue/status")
async def get_queue_status_api():
    """Return active/recent SQLite job_queue items plus Phase 2.4 discovery/backlog summary."""
    from src.core.db.store import get_queue_summary, list_queue_items
    from src.core.user_context import user_id
    uid = user_id()
    items = list_queue_items(uid)
    summary = get_queue_summary(uid)
    return {"count": len(items), "items": items, "summary": summary}


@app.get("/api/logs/recent")
async def get_recent_logs(lines: int = 60):
    """Retrieve recent server execution log lines."""
    log_file = settings.LOGS_DIR / 'orchestrator.log'
    if not log_file.exists():
        return {"lines": []}
    try:
        with open(log_file, "r", encoding="utf-8", errors="replace") as f:
            all_lines = f.readlines()
            recent = [line.strip() for line in all_lines[-lines:] if line.strip()]
            return {"count": len(recent), "lines": recent}
    except Exception as e:
        return {"error": str(e), "lines": []}


# =============================================================================
# PENDING SCREENING QUESTIONS & HOURLY CRON ROUTES
# =============================================================================
@app.get("/api/naukri/pending-questions")
async def get_pending_questions_api():
    """Retrieve all unanswered screening questions requiring candidate input."""
    mgr = PendingQuestionsManager()
    pending = mgr.load_pending()
    logger.info(f"API Route: GET /api/naukri/pending-questions | Returning {len(pending)} pending questions")
    
    formatted_questions = []
    for q in pending.values():
        item = dict(q)
        ps = item.get("proof_screenshot")
        if ps:
            fname = Path(ps).name
            if (settings.SCREENSHOTS_DIR / fname).exists():
                item["proof_screenshot_url"] = f"/screenshots/{fname}"
            else:
                item["proof_screenshot_url"] = f"/logs/{fname}"
        formatted_questions.append(item)

    return {
        "count": len(formatted_questions),
        "questions": formatted_questions,
    }


@app.post("/api/naukri/resolve-question")
async def resolve_question_api(req: ResolveQuestionRequest):
    """Save candidate's answer to profile repository and immediately re-trigger auto-apply for that job."""
    logger.info(f"API Route: POST /api/naukri/resolve-question | Job: {req.job_id} | Answer: '{req.answer}'")
    mgr = PendingQuestionsManager()
    result = await mgr.resolve_and_reapply(
        job_id=req.job_id,
        question=req.question,
        answer=req.answer,
        dry_run=req.dry_run,
    )
    if isinstance(result, dict) and result.get("status") in ("busy_job", "uncertain", "already_applied"):
        return JSONResponse(status_code=409, content=result)
    return result


@app.delete("/api/naukri/pending-questions/{job_id}")
async def dismiss_pending_question_api(job_id: str):
    """Dismiss a paused screening question without applying."""
    logger.info(f"API Route: DELETE /api/naukri/pending-questions/{job_id}")
    mgr = PendingQuestionsManager()
    removed = mgr.remove_pending(job_id)
    return {
        "status": "dismissed" if removed else "not_found",
        "job_id": job_id,
    }


@app.get("/api/cron/status")
async def get_cron_status_api():
    """Get the live status of the 1-hour autonomous scraper cron job."""
    return hourly_cron_service.get_status()


@app.post("/api/cron/toggle")
async def toggle_cron_api(portals: Optional[str] = None, dry_run: Optional[bool] = None):
    """Start or stop the 1-hour autonomous background scraper cron."""
    if hourly_cron_service.is_running:
        res = hourly_cron_service.stop()
    else:
        portals_list = [p.strip().lower() for p in portals.split(",") if p.strip()] if portals else None
        res = hourly_cron_service.start(portals=portals_list, dry_run=dry_run)
    return res


@app.post("/api/cron/run-now")
async def run_cron_now_api(dry_run: bool = False, portals: str = "naukri"):
    """Trigger an immediate autonomous apply run across portals and send report to email."""
    portals_list = [p.strip().lower() for p in portals.split(",") if p.strip()]
    if not portals_list:
        portals_list = ["naukri"]
    logger.info(f"API Route: POST /api/cron/run-now | Executing immediate cycle (dry_run={dry_run}, portals={portals_list})")
    try:
        summary = await hourly_cron_service.run_single_cycle(dry_run=dry_run, portals=portals_list)
        if summary.get("status") == "skipped_overlap":
            return {
                "status": "skipped_overlap",
                "message": "Previous autopilot cycle is still in progress; skipped duplicate email digest.",
                "summary": summary,
            }
        await hourly_cron_service._send_email_report(summary)
        return {
            "status": "success",
            "message": f"Autonomous run completed across {', '.join(portals_list)} and report dispatched to {hourly_cron_service.recipient_email}",
            "summary": summary,
        }
    except Exception as e:
        return _sanitized_error_response(e, "Error in manual cron run")


class QuotaVerifyRequest(BaseModel):
    operator_authorized: bool = False
    probe_url: Optional[str] = None
    allow_single_live_probe: bool = False


def _validate_naukri_probe_url(raw_url: Optional[str]) -> Tuple[bool, Optional[str], Optional[str], str]:
    """Validate strict HTTPS Naukri job-listing URL and extract canonical job_id."""
    import re as _re
    from urllib.parse import urlparse as _urlparse

    url_s = str(raw_url or "").strip()
    if not url_s:
        return False, None, None, "A target Naukri job-listing URL is required for supervised live verification."
    parsed = _urlparse(url_s)
    if parsed.scheme.lower() != "https" or parsed.username or parsed.password:
        return False, None, None, "Probe URL must be a clean HTTPS Naukri job-listing URL."
    host = (parsed.hostname or "").lower()
    if host not in ("www.naukri.com", "naukri.com"):
        return False, None, None, f"Unsupported probe host '{host}'; only naukri.com job listings are permitted."
    if not parsed.path.lower().startswith("/job-listings-"):
        return False, None, None, "Probe URL path must point to a Naukri /job-listings-... page."
    nums = _re.findall(r"\d{6,}", parsed.path)
    if not nums:
        return False, None, None, "Probe URL does not contain a valid canonical Naukri job ID."
    return True, url_s, nums[-1], "ok"


@app.post("/api/naukri/quota/verify")
async def verify_naukri_quota_api(req: Optional[QuotaVerifyRequest] = None):
    """Verify live Naukri quota availability via the shared leased pipeline with explicit authorization."""
    from src.automation.apply_cycle_helper import execute_leased_apply_cycle, filter_unapplied_jobs
    from src.automation.naukri_apply_engine import NaukriAutoApplyEngine
    from src.automation.naukri_scraper import NaukriJobScraper
    from src.automation.submission_state import ATTEMPT_CONFIRMED, classify_attempt_state
    from src.core.db.store import (
        acquire_quota_verify_slot,
        classify_job_block_status,
        clear_portal_quota_blocked,
        load_applications,
        load_portal_quota_state,
        release_quota_verify_slot,
    )
    from src.core.locks import is_shutting_down, register_active_worker, unregister_active_worker
    from src.core.user_context import user_id as _user_id

    uid = _user_id()
    body = req or QuotaVerifyRequest()
    if is_shutting_down():
        return JSONResponse(status_code=503, content={"status": "shutdown", "quota_blocked": True, "message": "Server is shutting down."})
    if not body.operator_authorized:
        return JSONResponse(
            status_code=403,
            content={
                "status": "blocked",
                "quota_blocked": bool(load_portal_quota_state(uid, "naukri").get("blocked")),
                "message": "Explicit operator authorization is required before verifying or clearing Naukri quota-blocked state.",
            },
        )

    pre_health = NaukriJobScraper.check_session_health()
    if pre_health.get("reason") == "access_denied":
        return {
            "status": "access_denied",
            "quota_status": "UNKNOWN",
            "quota_blocked": bool(load_portal_quota_state(uid, "naukri").get("blocked")),
            "reason": "access_denied",
            "verified": False,
            "message": pre_health.get("message"),
        }

    if not body.allow_single_live_probe:
        try:
            eng = NaukriAutoApplyEngine(headless=True, dry_run=True)
            probe = await safe_playwright_exec(
                eng.verify_quota_available,
                body.probe_url,
                operator_authorized=True,
            )
            blocked = bool(load_portal_quota_state(uid, "naukri").get("blocked") or
                           (probe.get("verified") and probe.get("reason") == "daily_quota_expired"))
            if probe.get("verified") and probe.get("reason") == "daily_quota_expired":
                from src.core.db.store import set_portal_quota_blocked
                set_portal_quota_blocked(uid, workflow="read_only_verification")
            status = quota_status(blocked, probe.get("remaining") if probe.get("verified") else None)
            return {
                "status": "unverified" if status == "UNKNOWN" else status.lower(),
                "quota_status": status,
                "quota_blocked": status == "BLOCKED",
                "reason": probe.get("reason"),
                "verified": bool(probe.get("verified", False)),
                "message": probe.get("message"),
            }
        except Exception:
            return JSONResponse(status_code=503, content={"status": "unverified", "quota_status": "UNKNOWN", "verified": False,
                                                           "message": "Unable to verify Naukri quota."})

    ok_url, norm_url, canonical_jid, url_err = _validate_naukri_probe_url(body.probe_url)
    if not ok_url or not norm_url or not canonical_jid:
        return JSONResponse(
            status_code=400,
            content={
                "status": "invalid_url",
                "quota_blocked": bool(load_portal_quota_state(uid, "naukri").get("blocked")),
                "message": url_err,
            },
        )

    scraper = NaukriJobScraper(headless=True)
    ledger = scraper.load_applied_ledger()
    candidate = {"job_id": canonical_jid, "url": norm_url, "title": f"Quota Probe {canonical_jid}", "company": "Naukri", "location": ""}
    eligible, _, _ = filter_unapplied_jobs([candidate], ledger, dry_run=False, excluded_companies=None, portal_label="Naukri")
    if not eligible:
        block_status, block_msg = classify_job_block_status(uid, canonical_jid, dry_run=False)
        return JSONResponse(
            status_code=409,
            content={
                "status": block_status,
                "quota_blocked": bool(load_portal_quota_state(uid, "naukri").get("blocked")),
                "message": block_msg or f"Job '{canonical_jid}' is not eligible for live verification.",
            },
        )
    block_status, block_msg = classify_job_block_status(uid, canonical_jid, dry_run=False)
    if block_status != "busy_job":
        # Check if an active lease/block exists only when classify reports busy/uncertain/already_applied
        pass
    from src.core.db.store import list_queue_items
    active_leased = any(
        q.get("job_id") == canonical_jid and q.get("status") == "leased"
        for q in list_queue_items(uid, statuses=("leased",))
    )
    if active_leased:
        return JSONResponse(
            status_code=409,
            content={
                "status": "busy_job",
                "quota_blocked": bool(load_portal_quota_state(uid, "naukri").get("blocked")),
                "message": "Target job is currently leased by another workflow.",
            },
        )

    slot = acquire_quota_verify_slot(uid, "naukri")
    if slot is None:
        return JSONResponse(
            status_code=409,
            content={
                "status": "verify_in_progress",
                "quota_blocked": bool(load_portal_quota_state(uid, "naukri").get("blocked")),
                "message": "Another supervised quota verification is already in progress for this account.",
            },
        )
    expected_gen, expected_blocked_at, verify_owner = slot

    register_active_worker()
    try:
        async def _run_supervised_probe() -> Dict[str, Any]:
            eng = NaukriAutoApplyEngine(headless=True, dry_run=False)

            async def _apply_one(job: Dict[str, Any]) -> Dict[str, Any]:
                return await eng.apply_to_job(job_url=job["url"], location=job.get("location", ""), dry_run=False)

            results, _ = await execute_leased_apply_cycle(
                apply_queue=[eligible[0]],
                ledger=ledger,
                portal="naukri",
                source_workflow="quota_verify",
                dry_run=False,
                excluded_companies=None,
                apply_fn=_apply_one,
                record_fn=scraper._record_ledger_entry,
                delay_seconds=0.0,
                portal_label="Naukri",
                bypass_quota_guard=True,
            )
            return {"results": results}

        probe_out = await safe_playwright_exec(_run_supervised_probe)
        results = probe_out.get("results") or []
        res = (results[0].get("result") if results else None) or {}
        app_rec = load_applications(uid).get(canonical_jid) or {}
        confirmed = (
            res.get("status") == "applied"
            and not res.get("uncertain")
            and classify_attempt_state(res) == ATTEMPT_CONFIRMED
            and app_rec.get("status") == "applied"
            and not bool(app_rec.get("dry_run", True))
        )
        if confirmed:
            cleared = clear_portal_quota_blocked(
                uid,
                "naukri",
                verified_by="supervised_single_probe",
                expected_generation=expected_gen,
                expected_blocked_at=expected_blocked_at,
                owner_id=verify_owner,
            )
            if cleared:
                return {
                    # Legacy status indicates clearing the old block, not remaining capacity.
                    "status": "available",
                    "quota_blocked": False,
                    "job_id": canonical_jid,
                    "quota_status": "UNKNOWN",
                    "message": "One application was confirmed. Remaining quota is unknown.",
                }
            return {
                "status": "blocked",
                "quota_blocked": bool(load_portal_quota_state(uid, "naukri").get("blocked")),
                "job_id": canonical_jid,
                "message": "A newer quota restriction was recorded during verification; retaining quota-blocked state.",
            }

        return {
            "status": "blocked",
            "quota_blocked": bool(load_portal_quota_state(uid, "naukri").get("blocked")),
            "job_id": canonical_jid,
            "attempt_status": res.get("status") or "unverified",
            "message": res.get("message") or "Supervised probe did not yield confirmed submission; retaining quota-blocked state.",
        }
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "quota_blocked": bool(load_portal_quota_state(uid, "naukri").get("blocked")), "message": str(e)})
    finally:
        release_quota_verify_slot(uid, "naukri", owner_id=verify_owner)
        unregister_active_worker()


# =============================================================================
# SSO AUTHENTICATION & SESSION MANAGEMENT ROUTES
# =============================================================================
@app.get("/api/sso/status")
async def get_sso_status_api():
    """Retrieve active SSO authentication status, candidate names, and cookie counts for all platforms."""
    return {
        "naukri": {**SSOManager("naukri").get_sso_info(),
                   "cancellable": user_id() in _reconnect_cancel,
                   "connecting": (user_id(), "naukri") in _active_sso_tasks},
        "bayt": SSOManager("bayt").get_sso_info(),
        "indeed": SSOManager("indeed").get_sso_info(),
        "cutshort": SSOManager("cutshort").get_sso_info(),
        "wellfound": SSOManager("wellfound").get_sso_info(),
        "hirist": SSOManager("hirist").get_sso_info(),
    }


_active_sso_tasks: Dict[Tuple[str, str], asyncio.Task] = {}
_reconnect_cancel = {}


@app.post("/api/sso/naukri/cancel")
async def cancel_naukri_reconnect():
    event = _reconnect_cancel.get(user_id())
    if event:
        event.set()
    return {"status": "cancelling" if event else "idle"}


async def _background_sso_bootstrap(platform: str, timeout: int) -> None:
    """Execute interactive SSO login in background without blocking the HTTP response."""
    try:
        logger.info(f"[SSO-BOOTSTRAP] Launching visible browser for [{platform}] (timeout={timeout}s)...")
        res = await safe_playwright_exec(_exec_sso_bootstrap, platform, timeout,
                                         _reconnect_cancel.get(user_id()))
        logger.info(f"[SSO-BOOTSTRAP] Completed for [{platform}]: {res.get('status')} - {res.get('message')}")
    except Exception:
        logger.error("[SSO-BOOTSTRAP] Interactive sign-in failed")
    finally:
        if platform == "naukri":
            _reconnect_cancel.pop(user_id(), None)
        _active_sso_tasks.pop((user_id(), platform), None)


async def _exec_sso_bootstrap(platform: str, timeout: int, cancel=None) -> Dict[str, Any]:
    mgr = SSOManager(platform)
    if platform == "naukri":
        return await mgr.bootstrap_sso_session(timeout_seconds=timeout, cancel=cancel)
    return await mgr.bootstrap_sso_session(timeout_seconds=timeout)


@app.post("/api/sso/bootstrap")
async def run_sso_bootstrap_api(req: SSOBootstrapRequest):
    """Start interactive portal sign-in for the current user."""
    if req.platform.lower() not in SSOManager.PLATFORM_CONFIGS:
        raise HTTPException(status_code=400, detail="Unsupported portal")

    # If already running for this platform, notify client
    req.platform = req.platform.lower()
    task_key = (user_id(), req.platform)
    if task_key in _active_sso_tasks and not _active_sso_tasks[task_key].done():
        return {
            "status": "already_running",
            "platform": req.platform,
            "message": f"Interactive login window for {req.platform.upper()} is ALREADY active on your desktop! Please check your open browser windows.",
        }

    # Launch in background async task using safe_playwright_exec (works on Windows & Linux)
    if req.platform == "naukri":
        _reconnect_cancel[user_id()] = threading.Event()
    task = asyncio.create_task(_background_sso_bootstrap(req.platform, req.timeout_seconds))
    _active_sso_tasks[task_key] = task

    return {
        "status": "launched",
        "platform": req.platform,
        "message": "Complete sign-in on Naukri in the browser window. Only a matching verified profile will be saved."
        if req.platform == "naukri" else f"Interactive browser window launched on your desktop for {req.platform.upper()}! Please complete sign-in with Google/LinkedIn in the opened window. Cookies and profile will be saved automatically.",
    }


async def _exec_sso_verify(platform: str) -> Dict[str, Any]:
    mgr = SSOManager(platform)
    return await mgr.verify_session()


@app.post("/api/sso/verify")
async def run_sso_verify_api(req: SSOVerifyRequest):
    """Verify saved state once, sharing the reconnect admission guard."""
    if req.platform.lower() not in SSOManager.PLATFORM_CONFIGS:
        raise HTTPException(status_code=400, detail="Unsupported portal")
    if req.platform.lower() != "naukri":
        return await safe_playwright_exec(_exec_sso_verify, req.platform)
    key = (user_id(), "naukri")
    if key in _active_sso_tasks:
        return {"status": "already_running", "authenticated": False,
                "message": "A Naukri check is in progress. Wait for the current result."}
    _active_sso_tasks[key] = asyncio.current_task()
    try:
        return await safe_playwright_exec(_exec_sso_verify, "naukri")
    finally:
        _active_sso_tasks.pop(key, None)


@app.post("/api/sso/import")
async def import_sso_session_api(req: SSOImportRequest):
    """Import raw cookies or Playwright storageState JSON for a portal."""
    mgr = SSOManager(req.platform)
    return mgr.import_session_json(req.raw_data)


@app.post("/api/integrations/bootstrap-login")
async def bootstrap_login_api(req: BootstrapLoginRequest):
    """Launch visible browser for user to log in and save cookies interactively (Windows-safe)."""
    return await run_sso_bootstrap_api(SSOBootstrapRequest(platform=req.platform, timeout_seconds=req.timeout_seconds))


# =============================================================================
# MODULE EXECUTION ROUTES (WINDOWS-SAFE PLAYWRIGHT EXECUTION)
# =============================================================================
async def _execute_freshness(platform: str, force: bool) -> Dict[str, Any]:
    cron = AlgorithmicFreshnessCron(headless=True, force=force)
    result = {"platform": platform, "success": True}
    if platform in ("naukri", "all"):
        result["naukri"] = await cron.run_naukri()
    if platform in ("bayt", "all"):
        result["bayt"] = await cron.run_bayt()
    proof_file = settings.LOGS_DIR / 'naukri_freshness_success.png'
    if proof_file.exists():
        result["proof_image"] = f"/logs/{proof_file.name}?t={datetime.now().timestamp()}"
    return result


@app.post("/api/freshness/run")
async def run_freshness_job(req: FreshnessRequest):
    """Trigger the Algorithmic Freshness Job for Naukri or Bayt (Windows Proactor safe)."""
    try:
        result = await safe_playwright_exec(_execute_freshness, req.platform, req.force)
        return result
    except Exception as e:
        logger.error(f"Failed running freshness job: {e}")
        return JSONResponse(
            status_code=500,
            content={"success": False, "error": str(e), "message": "Execution error. Please configure credentials in Portal Admin."}
        )


@app.post("/api/leads/search")
async def search_leads_api(req: LeadSearchRequest):
    """Search for founders, CTOs, and VP Engineering at target domain."""
    agent = LeadGenerationCRMAgent()
    leads = await agent.run_pipeline(
        target_domains=[req.domain],
        location=req.location,
    )
    return {
        "domain": req.domain,
        "leads_found": len(leads),
        "leads": [l.model_dump() for l in leads],
    }


@app.get("/api/leads/list")
async def list_crm_leads():
    """Retrieve all leads from the local CSV CRM backup."""
    csv_file = settings.CRM_LOCAL_BACKUP_CSV
    leads: List[Dict[str, str]] = []
    if csv_file.exists():
        with open(csv_file, "r", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for r in reader:
                leads.append({
                    "company_name": r.get("Company Name", ""),
                    "domain": r.get("Domain", ""),
                    "contact_name": r.get("Contact Name", ""),
                    "title": r.get("Title", ""),
                    "email": r.get("Email", ""),
                    "location": r.get("Location", ""),
                    "source": r.get("Notes", "apollo.io"),
                })
    return {"count": len(leads), "leads": leads}


@app.post("/api/resume/tailor")
async def tailor_resume_api(req: TailorResumeRequest):
    """LangGraph dynamic resume tailoring endpoint."""
    agent = DynamicResumeTailorAgent()
    result = await agent.tailor_resume(
        jd_text=req.jd,
        company_name=req.company,
        target_location=req.location,
    )

    pdf_p = result.get("pdf_path")
    pdf_url = f"/resumes/{Path(pdf_p).name}" if pdf_p else "#"
    html_url = pdf_url.replace(".pdf", ".html")

    return {
        "status": result.get("status"),
        "company": result.get("company_name"),
        "target_focus_area": result.get("target_focus_area"),
        "top_project": (result.get("ranked_projects") or [{}])[0].get("name"),
        "tailored_summary": result.get("tailored_summary"),
        "pdf_url": pdf_url,
        "html_url": html_url,
    }


@app.post("/api/outreach/generate")
async def generate_outreach_api(req: OutreachRequest):
    """LangGraph Cover Letter and 150-word InMail drafter endpoint."""
    agent = ContextAwareOutreachAgent()
    result = await agent.generate_outreach(
        jd_text=req.jd,
        company_name=req.company,
        recipient_name=req.name,
        recipient_email=req.email,
        target_location=req.location,
    )
    return {
        "pain_point": result.get("pain_point"),
        "matched_project": result.get("matched_anchor_project", {}).get("name"),
        "cover_letter": result.get("cover_letter_markdown"),
        "direct_message": result.get("direct_message_150words"),
        "draft_status": result.get("gmail_draft_result", {}).get("status"),
    }


async def _execute_auto_apply(url: str, location: str, dry_run: bool) -> Dict[str, Any]:
    orchestrator = AutoApplyOrchestrator(headless=True, dry_run=dry_run)
    result = await orchestrator.apply_to_job(application_url=url, target_location=location)
    proof_p = result.get("proof_screenshot")
    if proof_p:
        result["proof_screenshot"] = private_asset_url(proof_p)
    return result


@app.post("/api/auto-apply/run")
async def auto_apply_api(req: AutoApplyRequest):
    """Playwright Auto-Apply execution endpoint (Windows Proactor safe) with job-level lease."""
    import uuid as _uuid
    import uuid as _uuid
    from src.automation.apply_cycle_helper import LeaseLostError, run_with_lease_heartbeat
    from src.core.db.store import claim_specific_job, classify_job_block_status, complete_job_lease, resolve_canonical_job_id
    from src.core.job_identity import infer_portal_from_url
    from src.core.user_context import user_id
    uid = user_id()
    portal_name = infer_portal_from_url(req.url, fallback="external")
    if portal_name in ("indeed", "cutshort", "wellfound", "hirist") and not req.dry_run:
        return JSONResponse(
            status_code=403,
            content={
                "status": "disabled_on_hold",
                "message": f"Secondary portal live automation for '{portal_name}' is currently ON HOLD (Naukri-only release).",
            },
        )
    job_key = resolve_canonical_job_id(uid, url=req.url, portal=portal_name)
    worker_id = f"auto_apply:{_uuid.uuid4().hex[:8]}"
    claim = claim_specific_job(
        uid,
        job_key,
        worker_id=worker_id,
        lease_seconds=300,
        portal=portal_name,
        source_workflow="direct_apply",
        payload={"url": req.url, "location": req.location},
        dry_run=req.dry_run,
    )
    if claim is None:
        block_status, block_message = classify_job_block_status(uid, job_key, dry_run=req.dry_run)
        return JSONResponse(
            status_code=409,
            content={"status": block_status, "message": block_message},
        )
    try:
        result = await run_with_lease_heartbeat(
            uid=uid,
            queue_id=claim["queue_id"],
            worker_id=worker_id,
            coro=safe_playwright_exec(_execute_auto_apply, req.url, req.location, req.dry_run),
            lease_seconds=300,
            heartbeat_interval=60.0,
        )
        from src.automation.submission_state import classify_outcome
        from src.core.locks import is_shutting_down

        _, q_status, err_msg, _ = classify_outcome(
            result if isinstance(result, dict) else None,
            dry_run=req.dry_run,
            is_shutdown=is_shutting_down(),
        )
        complete_job_lease(uid, claim["queue_id"], worker_id, q_status, error_message=err_msg)
        return result
    except LeaseLostError as exc:
        return JSONResponse(status_code=409, content={"status": "uncertain", "message": str(exc)})
    except asyncio.CancelledError:
        complete_job_lease(
            uid,
            claim["queue_id"],
            worker_id,
            "uncertain",
            error_message="Direct auto-apply cancelled mid-flight; status uncertain until reconciled.",
        )
        raise
    except Exception as e:
        complete_job_lease(uid, claim["queue_id"], worker_id, "failed", error_message=str(e))
        logger.error(f"Auto apply failed: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


sim_sessions: Dict[str, NegotiationSimulatorEngine] = {}

@app.post("/api/negotiation/chat")
async def chat_negotiation_api(req: ChatMessageRequest):
    """Turn-based compensation negotiation sparring endpoint."""
    key = (user_id(), req.scenario)
    if key not in sim_sessions:
        sim_sessions[key] = NegotiationSimulatorEngine(scenario=req.scenario)

    engine = sim_sessions[key]
    engine.profile_data = engine._load_profile_data()
    last_challenge = engine.conversation_history[-1]["content"] if engine.conversation_history else engine.get_initial_opener()

    evaluation = await engine.evaluate_candidate_response(
        candidate_response=req.message,
        last_recruiter_challenge=last_challenge,
    )

    recruiter_reply = await engine.generate_recruiter_counter(candidate_response=req.message)

    return {
        "candidate_message": req.message,
        "recruiter_reply": recruiter_reply,
        "evaluation": evaluation,
    }


# =============================================================================
# CLI RUNNER
# =============================================================================
@app.get("/api/settings/worker")
async def worker_settings():
    from config.service_urls import DEFAULT_URLS
    return {
        "SERVICE_URLS": {**DEFAULT_URLS, **settings.SERVICE_URLS},
        "CRON_INTERVAL_SECONDS": settings.CRON_INTERVAL_SECONDS,
        "CRON_DRY_RUN": settings.CRON_DRY_RUN,
        "APPLY_LIMIT": settings.APPLY_LIMIT,
        "MAX_JOB_AGE_DAYS": settings.MAX_JOB_AGE_DAYS,
        "MAX_PAGES_PER_FEED": getattr(settings, "MAX_PAGES_PER_FEED", 50),
        "MAX_DISCOVERED_JOBS": getattr(settings, "MAX_DISCOVERED_JOBS", 1000),
        "MAX_QUEUE_BACKLOG": getattr(settings, "MAX_QUEUE_BACKLOG", 1000),
    }

@app.post("/api/settings/worker")
async def save_worker_settings(data: Dict[str, Any]):
    allowed = {
        "SERVICE_URLS",
        "CRON_INTERVAL_SECONDS",
        "CRON_DRY_RUN",
        "APPLY_LIMIT",
        "MAX_JOB_AGE_DAYS",
        "MAX_PAGES_PER_FEED",
        "MAX_DISCOVERED_JOBS",
        "MAX_QUEUE_BACKLOG",
    }
    if set(data) - allowed:
        return JSONResponse({"detail": "Unsupported setting"}, 400)
    try:
        if "CRON_INTERVAL_SECONDS" in data and int(data["CRON_INTERVAL_SECONDS"]) < 60:
            raise ValueError("Interval must be at least 60 seconds")
        if "APPLY_LIMIT" in data and not 1 <= int(data["APPLY_LIMIT"]) <= 100:
            raise ValueError("Apply limit must be 1 to 100")
        if "MAX_JOB_AGE_DAYS" in data and not 1 <= int(data["MAX_JOB_AGE_DAYS"]) <= 30:
            raise ValueError("Max job age must be 1 to 30 days")
        if "MAX_PAGES_PER_FEED" in data and not 1 <= int(data["MAX_PAGES_PER_FEED"]) <= 50:
            raise ValueError("Max pages per feed must be 1 to 50")
        if "MAX_DISCOVERED_JOBS" in data and not 1 <= int(data["MAX_DISCOVERED_JOBS"]) <= 1000:
            raise ValueError("Max discovered jobs must be 1 to 1000")
        hard_cap = int(getattr(settings, "MAX_QUEUE_BACKLOG_LIMIT", 5000) or 5000)
        if "MAX_QUEUE_BACKLOG" in data and not 1 <= int(data["MAX_QUEUE_BACKLOG"]) <= hard_cap:
            raise ValueError(f"Max queue backlog must be 1 to {hard_cap}")
        for key, url in data.get("SERVICE_URLS", {}).items():
            if key == "smtp_host":
                continue
            if not isinstance(url, str) or not url.startswith(("https://", "http://")):
                raise ValueError("URLs must use HTTP or HTTPS")
        update_env_file(data)
    except (ValueError, TypeError) as exc:
        return JSONResponse({"detail": str(exc)}, 400)
    return {"status": "success"}

@app.post("/api/settings/credentials/{kind}")
async def upload_integration_credentials(kind: str, file: UploadFile = File(...)):
    names={"google_service_account":"google_service_account.json","gmail_client":"gmail_client.json","gmail_token":"gmail_token.json"}
    if kind not in names: return JSONResponse({"detail":"Unsupported credential type"},400)
    contents=await file.read(1048577)
    if len(contents)>1048576: return JSONResponse({"detail":"Credential file must be under 1 MB"},400)
    try:
        data=json.loads(contents)
        if not isinstance(data,dict): raise ValueError()
        if kind=="google_service_account" and data.get("type")!="service_account": raise ValueError()
        if kind=="gmail_client" and not any(k in data for k in ("installed","web")): raise ValueError()
        if kind=="gmail_token" and not any(k in data for k in ("token","refresh_token")): raise ValueError()
    except (ValueError,UnicodeDecodeError): return JSONResponse({"detail":"Invalid credential JSON for the selected type"},400)
    import os,tempfile
    fd,temp=tempfile.mkstemp(dir=settings.DATA_DIR)
    with os.fdopen(fd,"wb") as stream: stream.write(contents)
    os.replace(temp,settings.DATA_DIR / names[kind])
    return {"status":"success","message":"Credential file saved to your account"}

@app.post("/api/negotiation/reset")
async def reset_negotiation(req: Dict[str, Any]):
    scenario=str(req.get("scenario","pune_gcc"))
    sim_sessions.pop((user_id(),scenario),None)
    engine=NegotiationSimulatorEngine(scenario=scenario)
    return {"status":"reset","opener":engine.get_initial_opener()}

@app.get("/demo/ats", response_class=HTMLResponse)
async def demo_ats():
    return HTMLResponse("""<!doctype html><title>Local ATS demonstration</title><h1>Local demonstration application</h1><p>This form tests the application workflow locally. It does not apply to a real vacancy.</p><form method="post" action="/demo/submitted"><label>Full name<input name="fullName" required></label><label>Email<input type="email" name="email" required></label><label>Phone<input type="tel" name="phone"></label><label>Resume<input type="file" name="resume"></label><button type="submit">Submit Application</button></form>""")

@app.post("/demo/submitted", response_class=HTMLResponse)
async def demo_submitted():
    return HTMLResponse("<title>Demo completed</title><h1>Application submitted successfully — local demonstration only</h1>")

app.add_api_route("/{asset_area}/{asset_path:path}", private_asset, methods=["GET"])

if __name__ == "__main__":
    import uvicorn
    # Enforce loop="asyncio" with Proactor on Windows and bind to 0.0.0.0 for LAN/Tunnel access
    uvicorn.run("src.api.main:app", host="0.0.0.0", port=8000, reload=True, loop="asyncio")
