"""Persist settings only in the authenticated user's private directory."""
import json
import os
import tempfile
from config.settings import settings, USER_SETTING_FIELDS, Settings
from src.core.user_context import STORAGE_ROOT, user_id

def update_env_file(updates):
    path = STORAGE_ROOT / "users" / user_id() / "settings.json"
    saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for key, value in updates.items():
        if key not in USER_SETTING_FIELDS:
            raise ValueError("Unsupported setting")
        if value is not None:
            from pydantic import TypeAdapter
            value = TypeAdapter(Settings.model_fields[key].annotation).validate_python(value)
            saved[key] = value
            setattr(settings, key, value)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(fd, "w", encoding="utf-8") as stream: json.dump(saved, stream)
    os.replace(temp, path)
