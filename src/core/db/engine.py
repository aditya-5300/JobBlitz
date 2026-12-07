"""SQLAlchemy engine, WAL pragmas, session context manager, and schema initialization."""
import atexit
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, Optional

import shutil
from datetime import datetime, timezone
from sqlalchemy import Engine, create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from src.core.db.models import Base

_ENGINE_LOCK = threading.RLock()
_ENGINES: Dict[str, Engine] = {}
_SESSION_FACTORIES: Dict[str, sessionmaker] = {}
_INITIALIZED_URLS: set[str] = set()
_PROJECT_ROOT = Path(__file__).resolve().parents[3]


def get_database_url() -> str:
    """Resolve DATABASE_URL or default to STORAGE_ROOT/jobblitz.sqlite3."""
    explicit = os.environ.get("JOBBLITZ_DATABASE_URL", "").strip() or os.environ.get("DATABASE_URL", "").strip()
    if explicit:
        return explicit
    env_root = os.environ.get("JOB_HUNT_STORAGE_ROOT", "").strip()
    if env_root:
        root = Path(env_root).resolve()
    else:
        from src.core.user_context import STORAGE_ROOT
        root = Path(STORAGE_ROOT).resolve()
    root.mkdir(parents=True, exist_ok=True)
    db_path = root / "jobblitz.sqlite3"
    return f"sqlite:///{db_path.as_posix()}"


def get_engine(db_url: Optional[str] = None) -> Engine:
    """Return a cached SQLAlchemy Engine with SQLite WAL/busy_timeout configured."""
    url = db_url or get_database_url()
    with _ENGINE_LOCK:
        eng = _ENGINES.get(url)
        if eng is not None:
            return eng

        connect_args = {"timeout": 15, "check_same_thread": False} if url.startswith("sqlite") else {}
        eng = create_engine(url, connect_args=connect_args, future=True, pool_pre_ping=True)

        if url.startswith("sqlite"):
            @event.listens_for(eng, "connect")
            def _set_sqlite_pragmas(dbapi_conn, _conn_record):
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL;")
                cursor.execute("PRAGMA synchronous=NORMAL;")
                cursor.execute("PRAGMA busy_timeout=15000;")
                cursor.execute("PRAGMA foreign_keys=ON;")
                cursor.close()

        _ENGINES[url] = eng
        _SESSION_FACTORIES[url] = sessionmaker(bind=eng, autoflush=False, expire_on_commit=False, future=True)
        return eng


def _backup_sqlite_file(url: str) -> Optional[Path]:
    """Create a timestamped backup of an existing SQLite DB before running schema migrations."""
    if not url.startswith("sqlite:///"):
        return None
    db_path = Path(url.removeprefix("sqlite:///"))
    if not db_path.is_file() or db_path.stat().st_size == 0:
        return None
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_path = db_path.with_name(f"{db_path.name}.bak.{ts}")
    shutil.copy2(db_path, backup_path)
    return backup_path


def _build_alembic_config(url: str):
    from alembic.config import Config

    ini_path = _PROJECT_ROOT / "alembic.ini"
    cfg = Config(str(ini_path))
    cfg.set_main_option("script_location", str(_PROJECT_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def init_db(db_url: Optional[str] = None) -> Engine:
    """Apply authoritative Alembic schema migrations up to head (idempotent)."""
    url = db_url or get_database_url()
    eng = get_engine(url)
    with _ENGINE_LOCK:
        if url in _INITIALIZED_URLS:
            return eng

        from alembic import command
        from alembic.runtime.migration import MigrationContext
        from alembic.script import ScriptDirectory

        cfg = _build_alembic_config(url)
        script_dir = ScriptDirectory.from_config(cfg)
        head_rev = script_dir.get_current_head()

        insp = inspect(eng)
        tables = set(insp.get_table_names())
        with eng.connect() as conn:
            current_rev = MigrationContext.configure(conn).get_current_revision()

        # Legacy Phase 2 DBs created by create_all() lack alembic_version; stamp 0001 before upgrading.
        if current_rev is None and "applications" in tables:
            _backup_sqlite_file(url)
            command.stamp(cfg, "0001_phase2_initial")
            current_rev = "0001_phase2_initial"

        if current_rev != head_rev:
            if current_rev is not None:
                _backup_sqlite_file(url)
            command.upgrade(cfg, "head")

        _INITIALIZED_URLS.add(url)
    return eng


@contextmanager
def get_session(db_url: Optional[str] = None, immediate: bool = False) -> Iterator[Session]:
    """Yield a transactional SQLAlchemy Session, committing on exit or rolling back on error."""
    url = db_url or get_database_url()
    init_db(url)
    factory = _SESSION_FACTORIES[url]
    session = factory()
    try:
        if immediate and url.startswith("sqlite"):
            session.execute(text("BEGIN IMMEDIATE"))
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def dispose_all_engines() -> None:
    """Dispose all cached SQLAlchemy engines (releases SQLite file handles cleanly on exit)."""
    with _ENGINE_LOCK:
        for eng in _ENGINES.values():
            try:
                eng.dispose()
            except Exception:
                pass
        _ENGINES.clear()
        _SESSION_FACTORIES.clear()
        _INITIALIZED_URLS.clear()


atexit.register(dispose_all_engines)
