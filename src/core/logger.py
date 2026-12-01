"""Tenant logs use the calling context; the shared log is never exposed by API."""
import sys
from loguru import logger
from src.core.user_context import current_settings
logger.remove()
logger.add(sys.stderr, level="INFO")
def tenant_sink(message):
    value = current_settings.get()
    if value is not None:
        path = value.LOGS_DIR / "orchestrator.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream: stream.write(str(message))
logger.add(tenant_sink, level="INFO", enqueue=False)
