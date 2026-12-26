# FILE: project/core/logging/config.py
# SUMMARY: Logging configuration compatible with Uvicorn and standard logging dictConfig.

from contextlib import suppress
import logging
import logging.config
import os
import sys
from typing import Any


# ==================== CONFIGURATION ====================


# logging.Handler.handleError prints the original message and args, bypassing our formatter.
class _SafeSink:
    def handleError(self, record: logging.LogRecord) -> None:
        with suppress(OSError, ValueError):
            sys.stderr.write(f"[logging] failed to write {record.levelname} record\n")


class Console(_SafeSink, logging.StreamHandler):
    pass


class TraceFile(_SafeSink, logging.FileHandler):
    pass


def get_logging_config(
    level: str = "INFO",
    log_file_path: str | None = None,
) -> dict[str, Any]:
    # NDJSON is not a mode this template can be asked to leave. Everything that
    # reads these logs — the trace formatter, `make logs`, the agent's own log queries — parses
    # one JSON object per line, so a plain-text branch would produce output nothing here can read.
    formatter_cls = "project.core.logging.formatters.NDJSONFormatter"

    # Build handler list — always console, optionally file.
    handlers: dict[str, Any] = {
        "console": {
            "formatter": "default",
            "class": "project.core.logging.config.Console",
            "stream": "ext://sys.stdout",
            "filters": ["caller_override"],
        },
    }
    active_handlers = ["console"]

    if log_file_path:
        handlers["file"] = {
            "formatter": "trace",
            "class": "project.core.logging.config.TraceFile",
            "filename": log_file_path,
            "encoding": "utf-8",
            "filters": ["caller_override"],
        }
        active_handlers.append("file")

    return {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {
            "caller_override": {
                "()": "project.core.logging.logger_types.CallerOverrideFilter",
            },
        },
        "formatters": {
            "default": {"()": formatter_cls},
            "trace": {"()": formatter_cls, "include_content": True},
        },
        "handlers": handlers,
        # The semantic summary replaces uvicorn's access log.
        "loggers": {
            name: {"handlers": active_handlers, "level": threshold, "propagate": False}
            for name, threshold in (
                ("project", level),
                ("uvicorn", "INFO"),
                ("uvicorn.error", "INFO"),
                ("uvicorn.access", "ERROR"),
            )
        },
        "root": {
            "handlers": active_handlers,
            "level": level,
        },
    }


# level: Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL).
# Returns the logging configuration dict (useful for passing to uvicorn).
def setup_logging(
    *,
    level: str | None = None,
    force: bool = False,
    log_file_path: str | None = None,
) -> dict:
    # Determine log level from parameter or environment.
    level_name: str = level or os.getenv("LOG_LEVEL", "DEBUG") or "DEBUG"
    # Get logging configuration dict.
    log_config = get_logging_config(level=level_name, log_file_path=log_file_path)

    # Apply configuration using dictConfig.
    if force:
        # Clear existing handlers before applying new config
        root_logger = logging.getLogger()
        root_logger.handlers.clear()

    logging.config.dictConfig(log_config)

    # Enable warning capture.
    logging.captureWarnings(True)

    # Filter noisy libraries.
    for name in ("httpcore", "httpx", "openai", "grpc._cython.cygrpc", "filelock"):
        logging.getLogger(name).setLevel(logging.WARNING)

    # Log configuration event.
    try:
        from project.core.logging.logger import get_logger

        logger = get_logger(__name__)
        logger.log_system_event(
            event_name="logging_configured",
            category="configuration",
            new_value={
                "mode": "ndjson",
                "level": level_name.upper(),
            },
        )
    except Exception as error:
        # A logging failure must not stop startup, but it must not be invisible
        # either — this is the one place where the semantic logger itself may be unusable, so the
        # note goes straight to stderr.
        with suppress(OSError, ValueError):
            sys.stderr.write(f"[logging] configuration notice suppressed: {type(error).__name__}\n")

    return log_config
