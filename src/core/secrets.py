"""Fernet encryption, key management, and API masking for sensitive user settings."""
import getpass
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from cryptography.fernet import Fernet, InvalidToken

from src.core.user_context import STORAGE_ROOT

ENC_PREFIX = "enc:v1:"
MASK_SENTINEL = "••••••••"

# All secret setting keys stored in per-user settings.json
SECRET_SETTING_FIELDS = frozenset({
    "GROQ_API_KEY",
    "GEMINI_API_KEY",
    "APOLLO_API_KEY",
    "HUNTER_API_KEY",
    "GMAIL_APP_PASSWORD",
    "NAUKRI_PASSWORD",
    "BAYT_PASSWORD",
    "HIRIST_PASSWORD",
    "INDEED_PASSWORD",
    "CUTSHORT_PASSWORD",
    "WELLFOUND_PASSWORD",
    "FALLBACK_WEBHOOK_URL",
})

_KEY_LOCK = threading.Lock()


def _restrict_key_permissions(key_path: Path) -> None:
    """Restrict secret key file permissions to the current user (NTFS ACL on Windows, 0600 on POSIX).

    Fails closed with RuntimeError if permissions cannot be enforced so an unprotected
    key file is never silently left on disk.
    """
    if os.name == "nt":
        user = os.environ.get("USERNAME") or getpass.getuser()
        domain = os.environ.get("USERDOMAIN", "")
        principal = f"{domain}\\{user}" if domain else user
        try:
            proc = subprocess.run(
                ["icacls", str(key_path), "/inheritance:r", "/grant:r", f"{principal}:(R,W)"],
                capture_output=True,
                check=False,
                timeout=5,
            )
        except Exception as exc:
            raise RuntimeError(
                f"Failed to enforce NTFS permissions on encryption key file ({key_path}). "
                "Configure JOBBLITZ_MASTER_KEY in the environment instead."
            ) from exc
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to enforce NTFS permissions on encryption key file ({key_path}): "
                f"icacls exited with code {proc.returncode}. Configure JOBBLITZ_MASTER_KEY in the environment instead."
            )
    else:
        try:
            os.chmod(key_path, 0o600)
        except OSError as exc:
            raise RuntimeError(
                f"Failed to enforce 0600 permissions on encryption key file ({key_path}). "
                "Configure JOBBLITZ_MASTER_KEY in the environment instead."
            ) from exc


def has_encryption_key() -> bool:
    """Return True if JOBBLITZ_MASTER_KEY is configured or the key file exists."""
    if os.environ.get("JOBBLITZ_MASTER_KEY", "").strip():
        return True
    return _key_file_path().exists()


def _key_file_path() -> Path:
    return Path(os.environ.get("JOB_HUNT_STORAGE_ROOT", str(STORAGE_ROOT))) / ".secret.key"


def get_fernet() -> Fernet:
    """Load or initialize the Fernet cipher key, failing closed on invalid keys.

    Checks JOBBLITZ_MASTER_KEY first, then falls back to an ACL-restricted .secret.key
    file in STORAGE_ROOT so credentials are encrypted at rest without manual setup.
    """
    env_key = os.environ.get("JOBBLITZ_MASTER_KEY", "").strip()
    if env_key:
        try:
            return Fernet(env_key.encode("utf-8"))
        except Exception as exc:
            raise RuntimeError("Invalid JOBBLITZ_MASTER_KEY encryption key.") from exc

    key_path = _key_file_path()
    with _KEY_LOCK:
        if key_path.exists():
            raw = key_path.read_text(encoding="utf-8").strip()
            if not raw:
                raise RuntimeError(f"Encryption key file is empty: {key_path}")
            try:
                return Fernet(raw.encode("utf-8"))
            except Exception as exc:
                raise RuntimeError(f"Invalid encryption key in {key_path}") from exc

        key_path.parent.mkdir(parents=True, exist_ok=True)
        new_key = Fernet.generate_key().decode("utf-8")
        fd, temp_path = tempfile.mkstemp(dir=key_path.parent, suffix=".keytmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(new_key)
            _restrict_key_permissions(Path(temp_path))
            os.replace(temp_path, key_path)
        except Exception:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
            raise
        return Fernet(new_key.encode("utf-8"))


def is_encrypted(value: Optional[str]) -> bool:
    """Return True if a stored value carries the Fernet ciphertext prefix."""
    return isinstance(value, str) and value.startswith(ENC_PREFIX)


def is_masked_secret(value: Optional[str]) -> bool:
    """Return True if a submitted API value is the UI mask sentinel (preserve existing secret)."""
    return isinstance(value, str) and value.strip() == MASK_SENTINEL


def mask_secret(value: Optional[str]) -> str:
    """Return masked sentinel when a secret is set, or empty string when unset."""
    if not value:
        return ""
    return MASK_SENTINEL


def encrypt_secret(value: Optional[str]) -> str:
    """Encrypt a plaintext secret with Fernet. Idempotent for empty or already-encrypted values."""
    if not value:
        return ""
    if is_encrypted(value):
        return value
    token = get_fernet().encrypt(value.encode("utf-8")).decode("utf-8")
    return f"{ENC_PREFIX}{token}"


def decrypt_secret(value: Optional[str]) -> str:
    """Decrypt an 'enc:v1:' secret. Returns plaintext legacy values unchanged; fails closed on bad key."""
    if not value:
        return ""
    if not is_encrypted(value):
        return value
    token = value[len(ENC_PREFIX):].encode("utf-8")
    try:
        return get_fernet().decrypt(token).decode("utf-8")
    except InvalidToken as exc:
        raise RuntimeError("Unable to decrypt stored credential: invalid or mismatched encryption key.") from exc


def migrate_plaintext_secrets(raw_settings: Dict[str, Any]) -> tuple[Dict[str, Any], bool]:
    """Encrypt any non-empty plaintext secret fields in a settings dict. Returns (updated, changed)."""
    updated = dict(raw_settings)
    changed = False
    for key in SECRET_SETTING_FIELDS:
        val = updated.get(key)
        if isinstance(val, str) and val and not is_encrypted(val):
            updated[key] = encrypt_secret(val)
            changed = True
    return updated, changed
