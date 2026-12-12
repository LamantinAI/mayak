# FILE: project/core/logging/context.py
# SUMMARY: Context management for semantic logging using ContextVars.

import contextvars
from typing import Any, Optional

# ==================== CONTEXT VARS ====================

# Mutable statistics payload collected for the currently active root span.
SpanStats = dict[str, int]

# Flat metadata dictionary propagated through nested logging scopes.
ContextData = dict[str, Any]

_current_ctx: contextvars.ContextVar[ContextData] = contextvars.ContextVar(
    "ai_logger_ctx", default={}
)
_current_span: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "ai_span_id", default=None
)
_current_span_name: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "ai_span_name", default=None
)
_trace_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "ai_trace_id", default=None
)
_current_error_id: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "ai_error_id", default=None
)
_span_stats: contextvars.ContextVar[Optional[SpanStats]] = contextvars.ContextVar(
    "ai_span_stats", default=None
)


# Root-scoped exception identity tracking so tracebacks are deduplicated without mutating exceptions.
# Closing drops references and prevents background tasks inheriting this ContextVar from retaining
# earlier exceptions or accumulating new ones after the root span exits.
class LoggedExceptionsState:
    __slots__ = ("_seen",)

    def __init__(self) -> None:
        self._seen: Optional[list[BaseException]] = []

    def contains(self, exc: BaseException) -> bool:
        return self._seen is not None and any(item is exc for item in self._seen)

    def add(self, exc: BaseException) -> None:
        if self._seen is not None and not any(item is exc for item in self._seen):
            self._seen.append(exc)

    def close(self) -> None:
        self._seen = None


_logged_exceptions: contextvars.ContextVar[Optional[LoggedExceptionsState]] = (
    contextvars.ContextVar("ai_logged_exceptions", default=None)
)

# ==================== CONTEXT MANAGEMENT ====================


def get_current_context() -> ContextData:
    # Retrieve current context from ContextVar.
    return _current_ctx.get() or {}


def get_current_span() -> tuple[Optional[str], Optional[str]]:
    # Retrieve current span ID and name from ContextVars.
    return _current_span.get(), _current_span_name.get()


def set_context(**kv: Any) -> contextvars.Token[ContextData]:
    # Merge current context with new metadata and set token.
    token = _current_ctx.set({**(get_current_context()), **kv})
    return token


def set_span(
    span_id: str, span_name: str
) -> tuple[contextvars.Token[Optional[str]], contextvars.Token[Optional[str]]]:
    # Set span ID and name context variables.
    span_token = _current_span.set(span_id)
    name_token = _current_span_name.set(span_name)
    return span_token, name_token


def reset_context(token: contextvars.Token[ContextData]) -> None:
    # Reset context to previous state.
    _current_ctx.reset(token)


def reset_span(
    span_token: contextvars.Token[Optional[str]],
    name_token: contextvars.Token[Optional[str]],
) -> None:
    # Reset span context variables to previous state.
    _current_span.reset(span_token)
    _current_span_name.reset(name_token)


# ==================== TRACE ID ====================


def get_trace_id() -> Optional[str]:
    # Retrieve current trace ID from ContextVar.
    return _trace_id.get()


def set_trace_id(trace_id: str) -> contextvars.Token[Optional[str]]:
    # Set trace ID context variable and return reset token.
    return _trace_id.set(trace_id)


def reset_trace_id(token: contextvars.Token[Optional[str]]) -> None:
    # Reset trace ID to previous state.
    _trace_id.reset(token)


# ==================== ERROR ID ====================


def get_current_error_id() -> Optional[str]:
    # Retrieve current error ID from ContextVar.
    return _current_error_id.get()


# For causal linking between span errors and log_error calls.
def set_current_error_id(error_id: str) -> contextvars.Token[Optional[str]]:
    # Set error ID context variable and return reset token.
    return _current_error_id.set(error_id)


def reset_current_error_id(token: contextvars.Token[Optional[str]]) -> None:
    # Reset error ID to previous state.
    _current_error_id.reset(token)


# ==================== SPAN STATS ====================


# None if not in a root span.
def get_span_stats() -> Optional[SpanStats]:
    # Retrieve current span stats from ContextVar.
    return _span_stats.get()


def init_span_stats() -> contextvars.Token[Optional[SpanStats]]:
    # Create new stats dict with zeroed counters and set ContextVar.
    return _span_stats.set(
        {
            "child_span_count": 0,
            "error_count": 0,
            "llm_calls": 0,
            "total_input_tokens": 0,
            "total_output_tokens": 0,
        }
    )


def increment_span_stat(key: str, value: int = 1) -> None:
    # Get current stats and increment specified key if stats exist.
    stats = _span_stats.get()
    if stats is not None:
        stats[key] = stats.get(key, 0) + value


def reset_span_stats(token: contextvars.Token[Optional[SpanStats]]) -> None:
    # Reset span stats to previous state.
    _span_stats.reset(token)


# Root-scoped exception identity tracking so tracebacks are deduplicated without mutating exceptions.
def init_logged_exceptions() -> tuple[
    contextvars.Token[Optional[LoggedExceptionsState]], LoggedExceptionsState
]:
    state = LoggedExceptionsState()
    return _logged_exceptions.set(state), state


def is_exception_logged(exc: BaseException) -> bool:
    state = _logged_exceptions.get()
    return state is not None and state.contains(exc)


def mark_exception_logged(exc: BaseException) -> None:
    state = _logged_exceptions.get()
    if state is not None:
        state.add(exc)


def reset_logged_exceptions(
    token: contextvars.Token[Optional[LoggedExceptionsState]],
    state: Optional[LoggedExceptionsState] = None,
) -> None:
    if state is not None:
        state.close()
    _logged_exceptions.reset(token)
