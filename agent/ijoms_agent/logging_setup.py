"""Structured JSON logs on stdout (Fly collects stdout).

Privacy rule (architecture section 9): logs hold counts, tool names, violations, latency and token
counts. NEVER message text, replies, names, phone numbers, addresses or IP addresses. Callers pass
only safe fields through ``log_event``; the session id is logged as a short one-way hash.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from datetime import datetime, timezone
from typing import Any

LOGGER_NAME = "ijoms_agent"
_HANDLER_TAG = "_ijoms_json_handler"


class JsonFormatter(logging.Formatter):
    """One JSON object per line. Only ``record.fields`` (a dict) is added beyond the basics."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            out.update(fields)
        if record.exc_info and record.exc_info[0] is not None:
            # Type only: exception text can contain customer words.
            out["exc_type"] = record.exc_info[0].__name__
        return json.dumps(out, default=str, ensure_ascii=False)


def setup_logging(level: str = "INFO") -> None:
    """Idempotent. Installs one JSON handler on the root logger and routes uvicorn's loggers
    through it. The uvicorn access log is silenced: it prints client IPs and raw paths (with
    session ids); the service writes its own redacted access line instead."""
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, _HANDLER_TAG, False):
            root.removeHandler(h)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    setattr(handler, _HANDLER_TAG, True)
    root.addHandler(handler)
    root.setLevel(level if level in logging._nameToLevel else "INFO")

    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False
    access.disabled = True


def get_logger(name: str = LOGGER_NAME) -> logging.Logger:
    return logging.getLogger(name)


def log_event(logger: logging.Logger, event: str, level: int = logging.INFO, **fields: Any) -> None:
    fields["event"] = event
    logger.log(level, event, extra={"fields": fields})


def session_ref(session_id: str) -> str:
    """Short, one-way reference so log lines of one session can be correlated."""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:12]
