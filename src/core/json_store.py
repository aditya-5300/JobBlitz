"""Thread-safe, atomic JSON file persistence helpers.

Prevents partial/corrupted JSON writes and lost updates within a single process
by combining a per-path RLock with tempfile + os.replace().
"""
import copy
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, TypeVar

T = TypeVar("T")

_PATH_REGISTRY_LOCK = threading.Lock()
_PATH_LOCKS: Dict[Path, threading.RLock] = {}


def get_path_lock(path: Path) -> threading.RLock:
    """Return a reentrant lock keyed by resolved file path.

    RLock allows update_json_atomic() to hold the lock across read -> mutate -> write
    while calling read_json() and write_json_atomic() internally without deadlocking.
    """
    resolved = Path(path).resolve()
    with _PATH_REGISTRY_LOCK:
        lock = _PATH_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _PATH_LOCKS[resolved] = lock
        return lock


def read_json(path: Path, default: Any = None) -> Any:
    """Thread-safe JSON read returning a deep copy of default on missing/corrupt file."""
    target = Path(path)
    with get_path_lock(target):
        if not target.exists():
            return copy.deepcopy(default) if default is not None else {}
        try:
            return json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            return copy.deepcopy(default) if default is not None else {}


def write_json_atomic(path: Path, data: Any, indent: int = 2) -> None:
    """Thread-safe atomic JSON write via tempfile + os.replace()."""
    target = Path(path)
    with get_path_lock(target):
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=indent)
            # Windows antivirus/indexers can transiently lock the target during rapid os.replace() calls
            for attempt in range(5):
                try:
                    os.replace(temp_path, target)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.01 * (attempt + 1))
        except Exception:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
            raise


def update_json_atomic(
    path: Path,
    mutator: Callable[[Dict[str, Any]], Dict[str, Any]],
    default: Any = None,
    indent: int = 2,
) -> Dict[str, Any]:
    """Hold per-path lock across read -> mutate -> atomic write to prevent lost updates."""
    target = Path(path)
    with get_path_lock(target):
        current = read_json(target, default={} if default is None else default)
        if not isinstance(current, dict):
            current = {}
        updated = mutator(current)
        if updated is None:
            updated = current
        write_json_atomic(target, updated, indent=indent)
        return updated
