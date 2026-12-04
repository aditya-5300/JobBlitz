"""Persist settings only in the authenticated user's private directory with secret encryption."""
from pydantic import TypeAdapter

from config.settings import settings, USER_SETTING_FIELDS, Settings
from src.core.json_store import get_path_lock, read_json, write_json_atomic
from src.core.secrets import (
    SECRET_SETTING_FIELDS,
    encrypt_secret,
    is_masked_secret,
    migrate_plaintext_secrets,
)
from src.core.user_context import STORAGE_ROOT, user_id


def update_env_file(updates):
    """Atomically update per-user settings.json, encrypting secrets and preserving masked values."""
    path = STORAGE_ROOT / "users" / user_id() / "settings.json"
    with get_path_lock(path):
        saved = read_json(path, default={})
        if not isinstance(saved, dict):
            saved = {}
        saved, _ = migrate_plaintext_secrets(saved)

        for key, value in updates.items():
            if key not in USER_SETTING_FIELDS:
                raise ValueError("Unsupported setting")
            if value is None:
                continue
            if key in SECRET_SETTING_FIELDS:
                if is_masked_secret(str(value)):
                    # Masked sentinel submitted by UI unchanged: preserve existing stored secret
                    continue
                validated = TypeAdapter(Settings.model_fields[key].annotation).validate_python(value)
                cleaned = validated.strip() if isinstance(validated, str) else validated
                saved[key] = encrypt_secret(cleaned) if cleaned else ""
                setattr(settings, key, cleaned or "")
            else:
                validated = TypeAdapter(Settings.model_fields[key].annotation).validate_python(value)
                saved[key] = validated
                setattr(settings, key, validated)

        write_json_atomic(path, saved, indent=2)
