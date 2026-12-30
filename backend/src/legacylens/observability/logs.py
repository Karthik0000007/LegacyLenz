"""One JSON object per log line, limited to known fields."""

import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime

request_id: ContextVar[str | None] = ContextVar("request_id", default=None)

# Anything not listed here is dropped, so a careless log call cannot leak content.
ALLOWED_FIELDS = (
    "job_id", "job_type", "project_id", "attempt", "error_code",
    "method", "route", "status", "duration_ms", "engine", "container", "expired",
)  # fmt: skip


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        if (current := request_id.get()) is not None:
            entry["request_id"] = current
        entry.update(
            {name: getattr(record, name) for name in ALLOWED_FIELDS if hasattr(record, name)}
        )
        if record.exc_info and record.exc_info[0]:
            # The type is enough to find the problem. Messages can quote source text.
            entry["exception"] = record.exc_info[0].__name__
        return json.dumps(entry, ensure_ascii=False)


def configure_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=level, handlers=[handler], force=True)
    for name in ("httpx", "httpcore", "sqlalchemy.engine", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.WARNING)
