"""Structured, secret-safe application logging and lightweight operational metrics."""
from __future__ import annotations

import json
import logging
import re
import sys
import time
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")
job_id_var: ContextVar[str] = ContextVar("job_id", default="-")

_SECRET_PATTERNS = (
    re.compile(r"(?i)(authorization\\s*[:=]\\s*bearer\\s+)[^\\s,;]+"),
    re.compile(
        r"(?i)([\\"']?(?:access[_-]?token|refresh[_-]?token|client[_-]?secret|"
        r"api[_-]?key|password|passwd|cookie|session(?:_?id)?)[\\"']?\\s*[:=]\\s*)"
        r"([\\"']?)[^\\s,;\\"']+"
    ),
    re.compile(r"(?i)([?&](?:access_token|refresh_token|token|code)=)[^&#\\s]+"),
)


def redact_secrets(value: str) -> str:
    """Redact common credential forms before text reaches a log sink."""
    redacted = value
    for pattern in _SECRET_PATTERNS:
        if pattern.groups == 2:
            redacted = pattern.sub(r"\\1\\2[REDACTED]", redacted)
        else:
            redacted = pattern.sub(r"\\1[REDACTED]", redacted)
    return redacted


class SecretRedactionFilter(logging.Filter):
    """Sanitize rendered log messages and exception text."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = redact_secrets(record.getMessage())
            record.args = ()
            if record.exc_text:
                record.exc_text = redact_secrets(record.exc_text)
        except Exception:
            record.msg = "[log message redaction failed]"
            record.args = ()
        return True


class JsonLogFormatter(logging.Formatter):
    """Emit compact JSON with request/job correlation fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_secrets(record.getMessage()),
            "request_id": request_id_var.get(),
            "job_id": job_id_var.get(),
        }
        if record.exc_info:
            payload["exception"] = redact_secrets(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def configure_logging(level: str = "INFO") -> None:
    """Configure one stdout JSON handler; safe to call from API and worker startup."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    if getattr(root, "_social_mcp_json_configured", False):
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(SecretRedactionFilter())
    handler.setFormatter(JsonLogFormatter())
    root.handlers.clear()
    root.addHandler(handler)
    root._social_mcp_json_configured = True


def new_request_id(candidate: str | None = None) -> str:
    """Accept only short log-safe IDs; otherwise generate a UUID."""
    if candidate and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", candidate):
        return candidate
    return str(uuid.uuid4())


class RequestTimer:
    """Small monotonic timer helper for request/worker duration measurements."""

    def __init__(self) -> None:
        self.started = time.perf_counter()

    def elapsed_ms(self) -> float:
        return round((time.perf_counter() - self.started) * 1000, 2)
