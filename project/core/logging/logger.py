# FILE: project/core/logging/logger.py
# SUMMARY: Core semantic logging adapter implementing caller resolution, context propagation, and span lifecycle management.

import contextlib
import contextvars
import functools
import logging
import os
import sys
import time
import uuid
from collections.abc import MutableMapping
from types import FrameType, TracebackType
from typing import Any, Literal, Optional, cast

from project.domain.exceptions import describe_rejection, is_client_rejection
from project.core.logging.context import (
    ContextData,
    SpanStats,
    get_current_context,
    get_current_span,
    get_span_stats,
    increment_span_stat,
    init_logged_exceptions,
    init_span_stats,
    is_exception_logged,
    mark_exception_logged,
    reset_context,
    reset_current_error_id,
    reset_logged_exceptions,
    reset_span,
    reset_span_stats,
    set_context,
    set_current_error_id,
    set_span,
)
from project.core.logging.enums import EventType, RequestOutcome
from project.core.logging.logger_events import SemanticLoggerEventsMixin
from project.core.logging.logger_types import (
    CallerInfo,
    LogPayload,
    LogValue,
    SpanContext,
)

# Used by _resolve_caller to skip internal frames.
_LOGGING_DIR = os.path.normpath(os.path.dirname(os.path.abspath(__file__)))

# Skipped by _resolve_caller since @contextmanager adds an extra frame.
_CONTEXTLIB_FILE = os.path.normpath(os.path.abspath(contextlib.__file__))


def _extract_status_code(output: LogPayload) -> Optional[int]:
    raw = output.get("status_code")
    return raw if isinstance(raw, int) else None


# Starlette handles exceptions below the logging middleware. Classify HTTP outcomes by
# status because handled 4xx and 502 never escape the span. Non-HTTP spans have no status.
def classify_request_outcome(status_code: Optional[int]) -> RequestOutcome:
    # Treat a missing status as a non-HTTP span, which never fails on its own.
    if status_code is None or status_code < 400:
        return RequestOutcome.OK
    if status_code < 500:
        return RequestOutcome.CLIENT_ERROR
    return RequestOutcome.SERVER_ERROR


_OUTCOME_WORDS: dict[RequestOutcome, str] = {
    RequestOutcome.OK: "completed",
    RequestOutcome.CLIENT_ERROR: "rejected",
    RequestOutcome.SERVER_ERROR: "failed",
    RequestOutcome.CANCELLED: "cancelled",
}


# Class-based context managers avoid @contextmanager's gen.throw(), which assigns __traceback__
# on Python 3.13 and replaces frozen dataclass exceptions with FrozenInstanceError.
class _ContextScope:
    def __init__(self, kv: dict[str, Any]) -> None:
        self._kv = kv
        self._token: Optional[contextvars.Token[ContextData]] = None

    def __enter__(self) -> None:
        self._token = set_context(**self._kv)

    def __exit__(self, *_: object) -> Literal[False]:
        if self._token is not None:
            reset_context(self._token)
        return False


class _SpanScope:
    def __init__(
        self,
        logger: "SemanticLogger",
        name: str,
        *,
        input_params: Optional[dict[str, Any]],
        level: Optional[int],
        root: bool,
        metadata: dict[str, LogValue],
    ) -> None:
        self._logger = logger
        self._name = name
        self._input_params = input_params
        self._level = level
        self._root = root
        self._metadata = metadata
        self._parent_span_id: Optional[str] = None
        self._is_root_span = False
        self._span_level = logging.INFO
        self._emit_lifecycle = False
        self._caller: Optional[CallerInfo] = None
        self._start_ns = 0
        self._span_id = ""
        self._ctx: Optional[SpanContext] = None
        self._stats_token: Optional[contextvars.Token[Optional[SpanStats]]] = None
        self._logged_token: Optional[contextvars.Token[Optional[list[BaseException]]]] = None
        self._span_tokens: Optional[
            tuple[contextvars.Token[Optional[str]], contextvars.Token[Optional[str]]]
        ] = None

    def _reset_tokens(
        self, error_id_token: Optional[contextvars.Token[Optional[str]]] = None
    ) -> None:
        if error_id_token is not None:
            reset_current_error_id(error_id_token)
        if self._logged_token is not None:
            reset_logged_exceptions(self._logged_token)
            self._logged_token = None
        if self._stats_token is not None:
            reset_span_stats(self._stats_token)
            self._stats_token = None
        if self._span_tokens is not None:
            reset_span(*self._span_tokens)
            self._span_tokens = None

    def __enter__(self) -> SpanContext:
        parent_span_id, _ = get_current_span()
        # Request tasks inherit the launcher's lifecycle span. An explicit root gives each request
        # INFO lifecycle events, a summary and its own counters across ASGI servers and tests.
        self._parent_span_id = None if self._root else parent_span_id
        self._is_root_span = self._parent_span_id is None
        self._span_level = (
            self._level
            if self._level is not None
            else (logging.INFO if self._is_root_span else logging.DEBUG)
        )
        # Avoid building a filtered DEBUG start/finish pair. Keep context, timing and errors because
        # a root's summary still counts visible spans, filtered spans and errors separately.
        self._emit_lifecycle = self._logger.isEnabledFor(self._span_level)
        self._caller = self._logger._resolve_caller() if self._emit_lifecycle else None
        self._start_ns = time.perf_counter_ns()
        self._span_id = uuid.uuid4().hex
        self._ctx = SpanContext(self._span_id)

        if self._is_root_span:
            self._stats_token = init_span_stats()
            self._logged_token = init_logged_exceptions()
        self._span_tokens = set_span(self._span_id, self._name)

        if self._emit_lifecycle:
            start_data: LogPayload = {**self._metadata}
            if self._input_params is not None:
                start_data["input_params"] = self._input_params
            try:
                self._logger.log_event(
                    EventType.FLOW_START,
                    f"Span started: {self._name}",
                    level=self._span_level,
                    event_id="span.start",
                    _caller=self._caller,
                    data=start_data,
                    span_id=self._span_id,
                    parent_span_id=self._parent_span_id,
                    name=self._name,
                )
            except BaseException:
                self._reset_tokens()
                raise
        return self._ctx

    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> Literal[False]:
        duration_ms = (time.perf_counter_ns() - self._start_ns) / 1e6
        ctx = self._ctx
        error_id_token: Optional[contextvars.Token[Optional[str]]] = None
        try:
            if exc_val is None:
                self._finish_ok(ctx, duration_ms)
            elif isinstance(exc_val, Exception):
                # A logging failure while handling an exception must never mask the original error.
                with contextlib.suppress(Exception):
                    error_id = uuid.uuid4().hex
                    if ctx is not None:
                        ctx.error_id = error_id
                    error_id_token = set_current_error_id(error_id)
                    self._finish_exception(ctx, exc_val, error_id, duration_ms)
            else:
                with contextlib.suppress(Exception):
                    self._logger._emit_interrupted_span(
                        name=self._name,
                        span_id=self._span_id,
                        parent_span_id=self._parent_span_id,
                        metadata=self._metadata,
                        duration_ms=duration_ms,
                        is_root_span=self._is_root_span,
                        interruption=exc_val,
                        _caller=self._caller,
                    )
        finally:
            self._reset_tokens(error_id_token)
        return False

    def _finish_ok(self, ctx: Optional[SpanContext], duration_ms: float) -> None:
        if self._emit_lifecycle:
            finish_data: LogPayload = {**self._metadata}
            if ctx is not None and ctx.output:
                finish_data["output"] = ctx.output
            self._logger.log_event(
                EventType.FLOW_END,
                f"Span finished: {self._name} ({round(duration_ms, 1)}ms)",
                level=self._span_level,
                event_id="span.finish",
                _caller=self._caller,
                data=finish_data,
                span_id=self._span_id,
                parent_span_id=self._parent_span_id,
                duration_ms=round(duration_ms, 3),
                name=self._name,
            )
            if not self._is_root_span:
                increment_span_stat("child_span_count")
        elif not self._is_root_span:
            increment_span_stat("filtered_child_span_count")

        if self._is_root_span:
            status_code = _extract_status_code(ctx.output if ctx is not None else {})
            self._logger._emit_request_summary(
                name=self._name,
                root_span_id=self._span_id,
                duration_ms=duration_ms,
                outcome=classify_request_outcome(status_code),
                status_code=status_code,
                _caller=self._caller,
            )

    def _finish_exception(
        self, ctx: Optional[SpanContext], exc_val: Exception, error_id: str, duration_ms: float
    ) -> None:
        rejection = is_client_rejection(exc_val)
        if not rejection:
            increment_span_stat("error_count")
        if not self._is_root_span:
            increment_span_stat("child_span_count")
        caller = self._caller or self._logger._resolve_caller()
        write_traceback = not rejection and not is_exception_logged(exc_val)
        self._logger.log_event(
            EventType.ISSUE_WARNING if rejection else EventType.ISSUE_ERROR,
            f"Span {'rejected' if rejection else 'failed'}: {self._name} ({type(exc_val).__name__})",
            level=logging.WARNING if rejection else logging.ERROR,
            exc_info=write_traceback,
            event_id="span.error",
            _caller=caller,
            data=self._metadata,
            span_id=self._span_id,
            parent_span_id=self._parent_span_id,
            error_id=error_id,
            duration_ms=round(duration_ms, 3),
            name=self._name,
            error_message=describe_rejection(exc_val) if rejection else str(exc_val),
            exception_type=type(exc_val).__name__,
            client_rejection=rejection,
        )
        if write_traceback:
            mark_exception_logged(exc_val)
        if self._is_root_span:
            self._logger._emit_request_summary(
                name=self._name,
                root_span_id=self._span_id,
                duration_ms=duration_ms,
                outcome=RequestOutcome.SERVER_ERROR,
                status_code=_extract_status_code(ctx.output if ctx is not None else {}),
                _caller=caller,
            )


class SemanticLogger(SemanticLoggerEventsMixin, logging.LoggerAdapter):
    def __init__(
        self, logger: logging.Logger, extra: Optional[MutableMapping[str, Any]] = None
    ) -> None:
        # Initialize LoggerAdapter with logger and extra context.
        super().__init__(logger, extra or {})

    def _resolve_caller(self) -> CallerInfo:
        # Start from the current frame and walk up, skipping logging internals and contextlib frames.
        frame: FrameType | None = sys._getframe(0)
        while frame is not None:
            filename = os.path.normpath(os.path.abspath(frame.f_code.co_filename))
            if not filename.startswith(_LOGGING_DIR) and filename != _CONTEXTLIB_FILE:
                return filename, frame.f_lineno, frame.f_code.co_name
            frame = frame.f_back
        return "<unknown>", 0, "<unknown>"

    def process(
        self, msg: str, kwargs: MutableMapping[str, Any]
    ) -> tuple[str, MutableMapping[str, Any]]:
        # Get current context and active span information.
        ctx = get_current_context()
        span_id, span_name = get_current_span()

        # Ensure an extra dictionary exists for structured payload data.
        extra = cast(MutableMapping[str, Any], kwargs.get("extra", {}))
        if "extra" not in kwargs:
            kwargs["extra"] = extra

        # Merge current context into the payload so nested logs inherit bound metadata.
        if "payload" not in extra:
            extra["payload"] = {}
        merged = {**ctx, **extra["payload"]}
        extra["payload"] = merged

        # Add span information when a span is active.
        if span_id:
            extra["span"] = {"span_id": span_id}
            if span_name:
                extra["span"]["name"] = span_name

        return msg, kwargs

    def log_event(
        self,
        event_type: EventType,
        msg: str,
        *,
        level: int = logging.INFO,
        exc_info: bool = False,
        event_id: Optional[str] = None,
        _caller: Optional[CallerInfo] = None,
        data: Optional[LogPayload] = None,
        **kwargs: LogValue,
    ) -> None:
        # Resolve caller info once unless already captured by the calling method.
        _caller = _caller or self._resolve_caller()

        # Build the payload with event type, stable event_id, and structured data.
        payload: LogPayload = {"event_type": event_type.value}
        if event_id is not None:
            payload["event_id"] = event_id
        if data is not None:
            payload.update(data)
        payload.update(kwargs)

        # Delegate to the standard logger with caller override information.
        extra = {"payload": payload, "_caller_override": _caller}
        self.log(level, msg, extra=extra, exc_info=exc_info, stacklevel=1)

    def context(self, **kv: Any) -> _ContextScope:
        return _ContextScope(kv)

    # Span-naming conventions. `name` has no enforced grammar — anything is a valid span —
    # but two dotted prefixes carry meaning to the rest of this package and to
    # trace_formatter.py's compact renderer, so a vertical that wants the behavior below copies the
    # prefix, not just the idea:
    #   `db.<vertical>.<operation>` — one repository call, e.g. `db.reference_task.add`. Documented
    #   by example in project/infrastructure/persistence/reference_task_repository.py, which is the
    #   copyable original.
    #   `agent.tool.<tool_name>` — one tool call inside an agent loop, e.g.
    #   `agent.tool.search_docs`, opened by project/infrastructure/agents/tool_runner.py's
    #   `run_tool`. Two independent projects built on this template each wrapped their own tool
    #   calls by hand to see which tool ran and with what arguments, because the compact trace
    #   showed neither. The renderer shows this span's `input_params` inline: see
    #   trace_formatter.py's `_TOOL_SPAN_PREFIX` and the NOTE beside it.
    # Context manager for execution tracing with automatic timing, hierarchy, and request summary events.
    # Read one request with `make format-trace ARGS="<logfile> --trace <request-id>"`.
    # root: Start a new trace root, ignoring whatever span is ambient. See below.
    def span(
        self,
        name: str,
        *,
        input_params: Optional[dict[str, Any]] = None,
        level: Optional[int] = None,
        root: bool = False,
        **metadata: LogValue,
    ) -> _SpanScope:
        return _SpanScope(
            self,
            name,
            input_params=input_params,
            level=level,
            root=root,
            metadata=metadata,
        )

    # End interrupted spans with an error event and, for a root, its request summary.
    def _emit_interrupted_span(
        self,
        *,
        name: str,
        span_id: str,
        parent_span_id: Optional[str],
        metadata: dict[str, Any],
        duration_ms: float,
        is_root_span: bool,
        interruption: BaseException,
        _caller: Optional[CallerInfo],
    ) -> None:
        if _caller is None:
            _caller = self._resolve_caller()
        # Keep interrupted spans in the tree at WARNING. The traceback adds no useful failure site.
        self.log_event(
            EventType.ISSUE_WARNING,
            f"Span interrupted: {name} ({type(interruption).__name__})",
            level=logging.WARNING,
            event_id="span.error",
            _caller=_caller,
            data=metadata,
            span_id=span_id,
            parent_span_id=parent_span_id,
            duration_ms=round(duration_ms, 3),
            name=name,
            error_message=str(interruption),
            exception_type=type(interruption).__name__,
        )
        if not is_root_span:
            # Written at WARNING whatever the span's own level, so an interrupted
            # child is in the tree and belongs in the count like a failed one.
            increment_span_stat("child_span_count")
        if is_root_span:
            self._emit_request_summary(
                name=name,
                root_span_id=span_id,
                duration_ms=duration_ms,
                outcome=RequestOutcome.CANCELLED,
                status_code=None,
                _caller=_caller,
            )

    # outcome: SERVER_ERROR raises the event to ERROR level.
    # status_code: Omitted for non-HTTP spans.
    def _emit_request_summary(
        self,
        *,
        name: str,
        root_span_id: str,
        duration_ms: float,
        outcome: RequestOutcome,
        status_code: Optional[int],
        _caller: Optional[CallerInfo] = None,
    ) -> None:
        # Collect span stats and build summary payload.
        stats = get_span_stats() or {}
        child_span_count = stats.get("child_span_count", 0)
        # Count spans the reader can find separately from spans that were filtered.
        filtered_child_span_count = stats.get("filtered_child_span_count", 0)
        error_count = stats.get("error_count", 0)

        summary_parts = [f"spans={child_span_count}"]
        if filtered_child_span_count:
            summary_parts.append(f"filtered={filtered_child_span_count}")
        if error_count:
            summary_parts.append(f"errors={error_count}")

        llm_calls = stats.get("llm_calls", 0)
        if llm_calls:
            summary_parts.append(f"llm_calls={llm_calls}")

        status_word = _OUTCOME_WORDS[outcome]
        status_suffix = f" [{status_code}]" if status_code is not None else ""
        msg = (
            f"Request {status_word}: {name}{status_suffix} in {round(duration_ms, 1)}ms "
            f"({', '.join(summary_parts)})"
        )

        payload: LogPayload = {
            # A log contains request and lifecycle summaries. Name the span in machine-readable data.
            "span_name": name,
            "root_span_id": root_span_id,
            "duration_ms": round(duration_ms, 3),
            "outcome": outcome.value,
            "child_span_count": child_span_count,
            "error_count": error_count,
        }
        if filtered_child_span_count:
            payload["filtered_child_span_count"] = filtered_child_span_count
        if status_code is not None:
            payload["status_code"] = status_code
        if llm_calls:
            payload["llm_calls"] = llm_calls
            payload["total_input_tokens"] = stats.get("total_input_tokens", 0)
            payload["total_output_tokens"] = stats.get("total_output_tokens", 0)

        # Only a server-side outcome deserves ERROR; 4xx is routine traffic and would
        # drown the reader in noise at anything above INFO. An interrupted request sits between
        # the two: not the application's fault, but a request that never answered.
        level = logging.INFO
        if outcome is RequestOutcome.SERVER_ERROR:
            level = logging.ERROR
        elif outcome is RequestOutcome.CANCELLED:
            level = logging.WARNING

        self.log_event(
            EventType.REQUEST_SUMMARY,
            msg,
            level=level,
            event_id="request.summary",
            _caller=_caller,
            data=payload,
        )


@functools.lru_cache(maxsize=128)
def get_logger(name: str) -> SemanticLogger:
    # Get the standard Python logger and wrap it in SemanticLogger.
    logger = logging.getLogger(name)
    return SemanticLogger(logger)
