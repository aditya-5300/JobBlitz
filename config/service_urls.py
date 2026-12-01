"""Public vendor endpoint defaults; authenticated users can override keys."""
import json
from pathlib import Path
from src.core.user_context import current_settings
DEFAULT_URLS=json.loads(Path(__file__).with_suffix(".json").read_text(encoding="utf-8"))
def service_url(key):
    value=current_settings.get()
    return value.SERVICE_URLS.get(key,DEFAULT_URLS[key]) if value else DEFAULT_URLS[key]
def resolve_url(value):
    if isinstance(value,str):
        key=next((k for k,v in DEFAULT_URLS.items() if v==value),None)
        return service_url(key) if key else value
    if isinstance(value,dict):return {k:resolve_url(v) for k,v in value.items()}
    if isinstance(value,list):return [resolve_url(v) for v in value]
    return value
