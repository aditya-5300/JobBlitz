"""Per-user execution locks safe across asyncio event loops and worker threads.

Multiprocess limitation:
  These locks coordinate executions within a single Python/Uvicorn process.
  Running multiple Uvicorn worker processes (--workers > 1) requires moving
  execution leases into a shared database (planned in Phase 2 SQLite/WAL).
"""
import atexit
import os
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

_REGISTRY_LOCK = threading.Lock()
_USER_LOCKS: Dict[Tuple[str, str], threading.Lock] = {}
_PROCESS_LOCK_GUARD = threading.Lock()
_PROCESS_LOCK_HANDLE: Optional[Any] = None
_PROCESS_LOCK_ROOT: Optional[Path] = None
_SHUTDOWN_EVENT = threading.Event()
_ACTIVE_WORKERS_COND = threading.Condition()
_ACTIVE_WORKERS: int = 0
_RELEASE_LOCK_ON_LAST_WORKER: bool = False


def mark_shutting_down() -> None:
    """Signal active background loops to drain and stop scheduling new work."""
    _SHUTDOWN_EVENT.set()


def is_shutting_down() -> bool:
    """Return True when server/executor shutdown is in progress."""
    return _SHUTDOWN_EVENT.is_set()


def reset_shutdown_flag() -> None:
    """Clear the shutdown signal (used on fresh startup or in isolated tests)."""
    _SHUTDOWN_EVENT.clear()


def register_active_worker() -> None:
    """Track an active background apply/cron worker so shutdown waits for cleanup."""
    global _ACTIVE_WORKERS
    with _ACTIVE_WORKERS_COND:
        _ACTIVE_WORKERS += 1


def unregister_active_worker() -> None:
    """Release an active worker registration and notify shutdown waiters."""
    global _ACTIVE_WORKERS, _RELEASE_LOCK_ON_LAST_WORKER
    should_release = False
    with _ACTIVE_WORKERS_COND:
        _ACTIVE_WORKERS = max(0, _ACTIVE_WORKERS - 1)
        if _ACTIVE_WORKERS == 0:
            _ACTIVE_WORKERS_COND.notify_all()
            if _RELEASE_LOCK_ON_LAST_WORKER:
                _RELEASE_LOCK_ON_LAST_WORKER = False
                should_release = True
    if should_release:
        release_process_lock()


def get_active_worker_count() -> int:
    """Return the number of currently registered active workers."""
    with _ACTIVE_WORKERS_COND:
        return _ACTIVE_WORKERS


def request_deferred_lock_release() -> bool:
    """Return True if no active workers remain; otherwise arm deferred release on last worker."""
    global _RELEASE_LOCK_ON_LAST_WORKER
    with _ACTIVE_WORKERS_COND:
        if _ACTIVE_WORKERS == 0:
            _RELEASE_LOCK_ON_LAST_WORKER = False
            return True
        _RELEASE_LOCK_ON_LAST_WORKER = True
        return False


def wait_for_active_workers(timeout: float = 8.0) -> bool:
    """Block until active workers finish draining or timeout expires."""
    import time as _time
    deadline = _time.monotonic() + max(0.0, float(timeout))
    with _ACTIVE_WORKERS_COND:
        while _ACTIVE_WORKERS > 0:
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                return False
            _ACTIVE_WORKERS_COND.wait(timeout=remaining)
        return True


def _resolve_storage_root(storage_root: Optional[Path] = None) -> Path:
    if storage_root is not None:
        return Path(storage_root).resolve()
    env_root = os.environ.get("JOB_HUNT_STORAGE_ROOT", "").strip()
    if env_root:
        return Path(env_root).resolve()
    from src.core.user_context import STORAGE_ROOT
    return Path(STORAGE_ROOT).resolve()


def acquire_process_lock(storage_root: Optional[Path] = None) -> Path:
    """Acquire a non-blocking OS-level process lock for the active storage root.

    Held for the lifetime of the server process and released automatically on crash
    or explicitly via release_process_lock() on shutdown.
    """
    global _PROCESS_LOCK_HANDLE, _PROCESS_LOCK_ROOT
    root = _resolve_storage_root(storage_root)
    with _PROCESS_LOCK_GUARD:
        if _PROCESS_LOCK_HANDLE is not None and _PROCESS_LOCK_ROOT == root:
            return root / ".jobblitz.process.lock"

        root.mkdir(parents=True, exist_ok=True)
        lock_path = root / ".jobblitz.process.lock"
        fh = open(lock_path, "a+", encoding="utf-8")
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n")
            fh.flush()
        except OSError as exc:
            try:
                fh.close()
            except Exception:
                pass
            raise RuntimeError(
                f"Another JobBlitz process already holds the storage lock at {lock_path}. "
                "Single-process execution is required in Phase 1 (do not run --workers > 1)."
            ) from exc

        _PROCESS_LOCK_HANDLE = fh
        _PROCESS_LOCK_ROOT = root
        _SHUTDOWN_EVENT.clear()
        with _ACTIVE_WORKERS_COND:
            global _RELEASE_LOCK_ON_LAST_WORKER
            _RELEASE_LOCK_ON_LAST_WORKER = False
        return lock_path


def release_process_lock() -> None:
    """Release the OS-level process lock held by this process, if any."""
    global _PROCESS_LOCK_HANDLE, _PROCESS_LOCK_ROOT
    _SHUTDOWN_EVENT.set()
    with _PROCESS_LOCK_GUARD:
        fh = _PROCESS_LOCK_HANDLE
        _PROCESS_LOCK_HANDLE = None
        _PROCESS_LOCK_ROOT = None
        if fh is None:
            return
        try:
            fh.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except Exception:
                pass


atexit.register(release_process_lock)


def enforce_single_process(storage_root: Optional[Path] = None) -> None:
    """Fail fast if multi-worker ASGI execution is configured or another process holds the storage lock."""
    for env_var in ("WEB_CONCURRENCY", "UVICORN_WORKERS"):
        raw = os.environ.get(env_var, "").strip()
        if raw:
            try:
                workers = int(raw)
            except ValueError:
                continue
            if workers > 1:
                raise RuntimeError(
                    f"Single-process execution required in Phase 1 ({env_var}={workers} is unsupported). "
                    "Run with 1 worker; cross-process DB leases are planned for Phase 2."
                )
    acquire_process_lock(storage_root)


def _get_lock(uid: str, scope: str) -> threading.Lock:
    """Return the per-user, per-scope lock so independent users never block each other."""
    key = (uid, scope)
    with _REGISTRY_LOCK:
        lock = _USER_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _USER_LOCKS[key] = lock
        return lock


def is_user_execution_active(uid: str, scope: str = "apply_pipeline") -> bool:
    """Return True if the given user currently holds the execution lock."""
    return _get_lock(uid, scope).locked()


@contextmanager
def try_user_execution(uid: str, scope: str = "apply_pipeline") -> Iterator[bool]:
    """Non-blocking per-user execution guard. Yields True if acquired, False if busy.

    Always releases the lock on normal return, exception, or asyncio cancellation.
    """
    lock = _get_lock(uid, scope)
    acquired = lock.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            lock.release()
