from config.service_urls import service_url
import os
from pathlib import Path
from typing import List, Optional
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore"
    )

    SERVICE_URLS: dict = {}
    CRON_INTERVAL_SECONDS: int = 3600
    CRON_DRY_RUN: bool = True
    APPLY_LIMIT: int = 100
    MAX_JOB_AGE_DAYS: int = 30
    MAX_PAGES_PER_FEED: int = 50
    MAX_DISCOVERED_JOBS: int = 1000
    MAX_QUEUE_BACKLOG: int = 1000
    MAX_QUEUE_BACKLOG_LIMIT: int = 5000

    # Base Paths
    PROJECT_ROOT: Path = BASE_DIR
    BASE_DIR: Path = BASE_DIR
    DATA_DIR: Path = BASE_DIR / "data"
    SESSIONS_DIR: Path = BASE_DIR / "sessions"
    LOGS_DIR: Path = BASE_DIR / "logs"
    SCREENSHOTS_DIR: Path = BASE_DIR / "logs" / "screenshots"
    REPORTS_DIR: Path = BASE_DIR / "logs" / "reports"
    GENERATED_RESUMES_DIR: Path = BASE_DIR / "data" / "generated_resumes"
    CRM_LOCAL_BACKUP_CSV: Path = BASE_DIR / "data" / "leads_crm_backup.csv"

    # Naukri Credentials
    NAUKRI_USERNAME: Optional[str] = None
    NAUKRI_PASSWORD: Optional[str] = None

    # Bayt Credentials
    BAYT_USERNAME: Optional[str] = None
    BAYT_PASSWORD: Optional[str] = None

    # Hirist Credentials & Config (hirist.tech)
    HIRIST_USERNAME: Optional[str] = None
    HIRIST_PASSWORD: Optional[str] = None
    HIRIST_BASE_URL: str = service_url('https_www_hirist_tech')

    # Other Supported Portals
    INDEED_USERNAME: Optional[str] = None
    INDEED_PASSWORD: Optional[str] = None
    CUTSHORT_USERNAME: Optional[str] = None
    CUTSHORT_PASSWORD: Optional[str] = None
    WELLFOUND_USERNAME: Optional[str] = None
    WELLFOUND_PASSWORD: Optional[str] = None

    # Browser Automation Settings
    HEADLESS: bool = True
    BROWSER_TIMEOUT_MS: int = 45000
    SLOW_MO: int = 50
    STEALTH_MODE: bool = True
    DEFAULT_USER_AGENT: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )

    # Timezones & Scheduling
    DEFAULT_TIMEZONE: str = "Asia/Kolkata"
    GULF_TIMEZONE: str = "Asia/Dubai"
    GULF_CRON_ENABLED: bool = True
    GULF_WINDOW_START_HOUR: int = 10
    GULF_WINDOW_END_HOUR: int = 13

    # Lead Generation (Module 2)
    APOLLO_API_KEY: Optional[str] = None
    HUNTER_API_KEY: Optional[str] = None
    TARGET_HUBS: List[str] = []
    TARGET_AGENCY_MIN_EMPLOYEES: int = 10
    TARGET_AGENCY_MAX_EMPLOYEES: int = 50
    TARGET_TITLES: List[str] = [
        "Chief Technology Officer",
        "CTO",
        "Founder",
        "Co-Founder",
        "VP of Engineering",
        "VP Engineering",
        "Head of AI",
        "Lead AI Engineer",
        "Director of Engineering",
        "Engineering Manager"
    ]

    # Google Workspace CRM & Gmail
    GOOGLE_APPLICATION_CREDENTIALS: Optional[str] = None
    GOOGLE_SHEETS_SPREADSHEET_ID: Optional[str] = None
    GOOGLE_SHEETS_RANGE: str = "Leads!A:I"
    GMAIL_USER_EMAIL: Optional[str] = None
    GMAIL_APP_PASSWORD: Optional[str] = None
    GMAIL_CLIENT_SECRET_FILE: Optional[str] = None

    # LLM Settings (Tiered Fallback: Ollama -> Groq -> Gemini)
    OLLAMA_BASE_URL: str = service_url('ollama_default')
    OLLAMA_MODEL: str = "llama3:latest"
    OLLAMA_TEMPERATURE: float = 0.2

    # Cloud LLM Fallbacks
    GROQ_API_KEY: Optional[str] = None
    GROQ_MODEL: str = "openai/gpt-oss-120b"

    GEMINI_API_KEY: Optional[str] = None
    GEMINI_MODEL: str = "gemini-3.8-flash"

    # ChromaDB (Vector DB for JD chunking & RAG)
    CHROMA_PERSIST_DIR: Path = BASE_DIR / "data" / "chroma_db"

    # Fallback Alerts
    FALLBACK_WEBHOOK_URL: Optional[str] = None

    def ensure_directories(self) -> None:
        """Create essential directories if they do not exist."""
        self.SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        self.LOGS_DIR.mkdir(parents=True, exist_ok=True)
        self.SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
        self.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        (self.DATA_DIR / "templates").mkdir(parents=True, exist_ok=True)
        self.GENERATED_RESUMES_DIR.mkdir(parents=True, exist_ok=True)
        self.CHROMA_PERSIST_DIR.mkdir(parents=True, exist_ok=True)



class ScopedSettings:
    """Proxy that delegates attribute access to the active user's Settings ContextVar."""

    def _value(self):
        from src.core.user_context import current_settings
        value = current_settings.get()
        if value is None:
            raise RuntimeError("Settings require an authenticated user context")
        return value
    def __getattr__(self, name): return getattr(self._value(), name)
    def __setattr__(self, name, value): setattr(self._value(), name, value)
settings = ScopedSettings()


def load_user_settings(uid):
    """Build an isolated Settings instance scoped to a specific user's storage directory."""
    from src.core.json_store import read_json, write_json_atomic
    from src.core.secrets import SECRET_SETTING_FIELDS, decrypt_secret, has_encryption_key, is_encrypted, migrate_plaintext_secrets
    from src.core.user_context import STORAGE_ROOT
    base = STORAGE_ROOT / "users" / uid
    # Construct without re-reading global .env defaults over user-isolated directories
    value = Settings.model_construct()
    value.DATA_DIR = base / "data"
    value.SESSIONS_DIR = base / "sessions"
    value.LOGS_DIR = base / "logs"
    value.SCREENSHOTS_DIR = value.LOGS_DIR / "screenshots"
    value.REPORTS_DIR = value.LOGS_DIR / "reports"
    value.GENERATED_RESUMES_DIR = value.DATA_DIR / "generated_resumes"
    value.CRM_LOCAL_BACKUP_CSV = value.DATA_DIR / "leads_crm_backup.csv"
    value.CHROMA_PERSIST_DIR = value.DATA_DIR / "chroma_db"
    config_file = base / "settings.json"
    if config_file.exists():
        raw_cfg = read_json(config_file, default={})
        if isinstance(raw_cfg, dict):
            has_enc = any(isinstance(raw_cfg.get(k), str) and is_encrypted(raw_cfg.get(k)) for k in SECRET_SETTING_FIELDS)
            if has_enc and not has_encryption_key():
                raise RuntimeError("Encrypted credentials exist in settings.json, but encryption key is missing.")
            migrated_cfg, changed = migrate_plaintext_secrets(raw_cfg)
            if changed:
                write_json_atomic(config_file, migrated_cfg)
            for key, item in migrated_cfg.items():
                # Only allow non-path settings to be overridden from user config
                if key in USER_SETTING_FIELDS:
                    if key in SECRET_SETTING_FIELDS and isinstance(item, str):
                        item = decrypt_secret(item)
                    setattr(value, key, item)
            # Preserve existing live automation limits when CRON_DRY_RUN was saved as False
            # without an explicit APPLY_LIMIT preference so existing live users are not silently bumped.
            if raw_cfg.get("CRON_DRY_RUN") is False and "APPLY_LIMIT" not in raw_cfg:
                value.APPLY_LIMIT = 5
    if (value.DATA_DIR / "google_service_account.json").is_file(): value.GOOGLE_APPLICATION_CREDENTIALS=str(value.DATA_DIR / "google_service_account.json")
    if (value.DATA_DIR / "gmail_client.json").is_file(): value.GMAIL_CLIENT_SECRET_FILE=str(value.DATA_DIR / "gmail_client.json")
    value.ensure_directories()
    return value

# Filesystem locations and service-account file paths cannot be supplied by clients.
USER_SETTING_FIELDS = {k for k in Settings.model_fields if not any(x in k for x in ("DIR", "PATH", "ROOT", "FILE", "CREDENTIALS"))} - {"BASE_DIR", "CRM_LOCAL_BACKUP_CSV"}
