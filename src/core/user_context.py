"""Request and background-task identity. Missing identity fails closed."""
from contextvars import ContextVar
from pathlib import Path
import os
current_user = ContextVar("current_user", default=None)
current_settings = ContextVar("current_settings", default=None)
STORAGE_ROOT = Path(os.environ.get("JOB_HUNT_STORAGE_ROOT", Path(__file__).resolve().parents[2] / "private"))
def user_id():
    value = current_user.get()
    if not value:
        raise RuntimeError("Sign in before accessing user data")
    return value
class UserPath:
    """Resolve class-level paths at access time, never at module import."""
    def __init__(self, field, name): self.field, self.name = field, name
    def __get__(self, instance, owner):
        from config.settings import settings
        return getattr(settings, self.field) / self.name
