# FILE: project/core/logging/formatters.py
# SUMMARY: NDJSON formatter for structured logging with semantic event classification and LLM-friendly output.

import itertools
import logging
import os
import traceback
from datetime import datetime, timezone
from typing import Any

import meteorjson

from project.core.logging.context import get_trace_id
from project.core.logging.redaction import redact_secrets, redact_traceback
from project.core.serialization import safe_serialize

# Used to compute compact relative file paths in log payloads.
# Pre-compute project root for relative path calculation
_PROJECT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

# For guaranteed log ordering within a process.
_seq_counter = itertools.count(1)


# A record's text, with credential shapes removed from WARNING and above. The semantic logger
# redacts its own `message` field, but `msg` was written as it came: `log_warning` with a DSN in its
# message, or a library's own logging.warning(...), put the password there (independent check,
# 2026-09-25). INFO is left as it is on purpose — redact_secrets costs 8.8 µs a call against about
# 22 µs for a whole written span (docs/tracing.md), and INFO is most of the volume; a warning is rare.
def _message(record: logging.LogRecord) -> str:
    message = record.getMessage()
    return redact_secrets(message) if record.levelno >= logging.WARNING else message


# ==================== NDJSON FORMATTER ====================


class NDJSONFormatter(logging.Formatter):
    def __init__(self, *, include_content: bool = False) -> None:
        super().__init__()
        self.include_content = include_content

    def format(self, record: logging.LogRecord) -> str:
        # Build base record with sequence number, pid, timestamp, level, logger name.
        ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        entry: dict[str, Any] = {
            "seq": next(_seq_counter),
            "pid": os.getpid(),
            "ts": ts,
            "level": record.levelname,
            "logger": record.name,
            "msg": _message(record),
        }

        # Add trace_id from ContextVar if present.
        trace_id = get_trace_id()
        if trace_id:
            entry["trace_id"] = trace_id

        # Add span information if present.
        span = getattr(record, "span", None)
        if span and isinstance(span, dict):
            if "span_id" in span:
                entry["span_id"] = span["span_id"]
            if "name" in span:
                entry["span_name"] = span["name"]

        # Compute relative source location from record.
        try:
            rel_path = os.path.relpath(record.pathname, _PROJECT_ROOT)
        except ValueError:
            rel_path = record.pathname
        entry["file"] = rel_path
        entry["line"] = record.lineno
        entry["func"] = record.funcName

        # Namespace payload under "data" key to avoid key collisions.
        payload = getattr(record, "payload", None)
        if payload:
            data = safe_serialize(
                payload,
                scrub=redact_secrets
                if record.levelno >= logging.WARNING
                or any(
                    k in payload for k in ("error", "error_message", "exception_message", "message")
                )
                else None,
            )
            if isinstance(data, dict):
                # Promote event_id from data to top-level for fast filtering.
                if "event_id" in data:
                    entry["event_id"] = data.pop("event_id")
                # Promote business-context and tracing fields to top-level
                # for fast indexing in log aggregators (ELK, Loki, Datadog).
                for _ctx_key in (
                    "session_id",
                    "user_id",
                    "parent_span_id",
                    "duration_ms",
                ):
                    if _ctx_key in data:
                        entry[_ctx_key] = data.pop(_ctx_key)
                # Remove fields already promoted to top-level to avoid duplication.
                for _dup_key in ("span_id", "name", "event_type"):
                    data.pop(_dup_key, None)
                # Strip request-scoped routing fields from non-root events.
                # Root span events (parent_span_id=null) and request.summary keep them;
                # all other events within a trace rely on trace_id for correlation.
                if trace_id and isinstance(data, dict):
                    _is_root = "parent_span_id" in entry and entry["parent_span_id"] is None
                    _is_summary = entry.get("event_id") == "request.summary"
                    if not (_is_root or _is_summary):
                        for _req_key in ("request_id", "method", "path"):
                            data.pop(_req_key, None)
                if entry.get("event_id") == "llm.call":
                    for field in ("system_prompt", "user_message", "completion_text"):
                        data.pop(field, None)
                        if self.include_content and isinstance(payload.get(field), str):
                            data[field] = redact_secrets(payload[field])
                if isinstance(data.get("message"), str):
                    data["message"] = redact_traceback(data["message"])
            entry["data"] = data

        # Add exception traceback if present.
        if record.exc_info and record.exc_info[1] is not None:
            raw_tb = "".join(traceback.format_exception(*record.exc_info))
            entry["exc_traceback"] = redact_traceback(raw_tb)

        # Serialize to single-line JSON via meteorjson.
        return meteorjson.dumps(entry, option=meteorjson.OPT_NON_STR_KEYS).decode("utf-8")
