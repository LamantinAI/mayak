# FILE: tests/application/test_logging_api.py
# SUMMARY: Unit tests for the semantic logging helper API surface.

import asyncio
import contextlib
import logging
from pathlib import Path

import pytest

from project.core.logging import SemanticLogger, get_logger
from project.core.logging.logger_types import LogValue
from project.core.logging.enums import EventType
from project.domain.exceptions import ConflictError


def _scoped_logger(
    caplog: pytest.LogCaptureFixture, suffix: str, level: int = logging.INFO
) -> SemanticLogger:
    name = f"tests.application.test_logging_api.{suffix}"
    caplog.set_level(level, logger=name)
    return get_logger(name)


def _events(log_capture: list[dict], event_id: str) -> list[dict]:
    return [event for event in log_capture if event["kwargs"].get("event_id") == event_id]


class TestLoggingApi:
    @pytest.mark.unit
    def test_production_code_does_not_use_removed_message_text_keyword(self) -> None:
        root_dir = Path(__file__).resolve().parents[2]
        violations = []
        for path in sorted((root_dir / "project").rglob("*.py")):
            content = path.read_text(encoding="utf-8")
            if "message_text=" in content:
                violations.append(path)

        assert violations == []


# Verify a child span skips the work behind its own DEBUG events, without losing the
# things the root span's summary reads: the child count, the error count and the error event.
# This guard is what makes it affordable to wrap every repository method in a span. Measured
# on this machine: a child span cost 12821 ns with debug on and 2784 ns with it off, because both
# lifecycle events were assembled in full and then dropped by `logging`, and the stack walk that
# fed them ran too. Three spans per request is 0.8 % of one core at 1000 rps.
class TestChildSpanCostsNothingWhenFiltered:
    @pytest.mark.unit
    def test_child_span_emits_nothing_when_debug_is_off(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = _scoped_logger(caplog, "filtered")
        with logger.span("http_request", root=True):
            log_capture.clear()
            with logger.span("db.reference_task.get", task_id="x"):
                pass
            assert [event["kwargs"].get("event_id") for event in log_capture] == []

    @pytest.mark.unit
    def test_child_span_emits_both_events_when_debug_is_on(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = _scoped_logger(caplog, "verbose", logging.DEBUG)
        with logger.span("http_request", root=True):
            log_capture.clear()
            with logger.span("db.reference_task.get", task_id="x"):
                pass
            assert [event["kwargs"].get("event_id") for event in log_capture] == [
                "span.start",
                "span.finish",
            ]

    @pytest.mark.unit
    def test_a_filtered_child_span_still_reports_its_error(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = _scoped_logger(caplog, "failing")
        with logger.span("http_request", root=True):
            log_capture.clear()
            with pytest.raises(ValueError), logger.span("db.reference_task.get", task_id="x"):
                raise ValueError("query blew up")
        errors = _events(log_capture, "span.error")
        assert len(errors) == 1
        caller = errors[0]["kwargs"]["_caller"]
        assert caller is not None and Path(caller[0]).name == "test_logging_api.py"

    @pytest.mark.unit
    def test_a_filtered_child_span_is_counted_apart_from_the_ones_a_reader_can_find(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = _scoped_logger(caplog, "counted")
        with logger.span("http_request", root=True):
            for _ in range(3):
                with logger.span("db.reference_task.get", task_id="x"):
                    pass
            with logger.span("db.reference_task.add", task_id="x", level=logging.INFO):
                pass
        summaries = _events(log_capture, "request.summary")
        assert len(summaries) == 1
        data = summaries[0]["kwargs"]["data"]
        assert data["child_span_count"] == 1 and data["filtered_child_span_count"] == 3

    @pytest.mark.unit
    @pytest.mark.parametrize("interruption", [ValueError("boom"), asyncio.CancelledError()])
    def test_a_filtered_span_that_fails_is_counted_once_where_it_can_be_read(
        self,
        log_capture: list[dict],
        caplog: pytest.LogCaptureFixture,
        interruption: BaseException,
    ) -> None:
        logger = _scoped_logger(caplog, "failing")
        with (
            contextlib.suppress(BaseException),
            logger.span("http_request", root=True),
            logger.span("db.reference_task.get", task_id="x"),
        ):
            raise interruption
        summaries = _events(log_capture, "request.summary")
        assert len(summaries) == 1
        data = summaries[0]["kwargs"]["data"]
        assert data["child_span_count"] == 1 and data.get("filtered_child_span_count", 0) == 0


# Verify a span cut short by cancellation writes its error and summary and re-raises as-is.
# `except Exception` does not see asyncio.CancelledError, KeyboardInterrupt or SystemExit.
# A request cancelled by uvicorn's graceful-shutdown timeout therefore emitted span.start and
# nothing else, and the trace tree — built from span.finish and span.error — had no node for it.
# Measured: ['span.start'] against ['span.start', 'span.error', 'request.summary'] for a
# RuntimeError in the same harness.
class TestAnInterruptedSpanStillReportsItself:
    @pytest.mark.unit
    @pytest.mark.parametrize(
        "interruption", [asyncio.CancelledError, KeyboardInterrupt, SystemExit]
    )
    def test_an_interrupted_root_span_leaves_an_error_and_a_summary(
        self,
        log_capture: list[dict],
        caplog: pytest.LogCaptureFixture,
        interruption: type[BaseException],
    ) -> None:
        logger = _scoped_logger(caplog, "interrupted")
        raised = interruption()
        with pytest.raises(interruption) as excinfo, logger.span("http_request", root=True):
            raise raised
        assert excinfo.value is raised
        assert [event["kwargs"].get("event_id") for event in log_capture] == [
            "span.start",
            "span.error",
            "request.summary",
        ]
        error, summary = log_capture[1], log_capture[2]
        assert error["kwargs"]["exception_type"] == interruption.__name__
        assert error["kwargs"]["level"] == logging.WARNING
        assert error["event_type"] is EventType.ISSUE_WARNING
        assert summary["kwargs"]["data"]["outcome"] == "cancelled"
        assert summary["kwargs"]["level"] == logging.WARNING

    @pytest.mark.unit
    def test_an_interrupted_child_span_is_reported_under_its_root(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = _scoped_logger(caplog, "interrupted_child")
        with pytest.raises(asyncio.CancelledError), logger.span("http_request", root=True):
            log_capture.clear()
            with logger.span("db.reference_task.get", task_id="x"):
                raise asyncio.CancelledError()
        assert [event["kwargs"].get("event_id") for event in log_capture] == [
            "span.error",
            "span.error",
            "request.summary",
        ]
        assert log_capture[0]["kwargs"]["name"] == "db.reference_task.get"
        assert log_capture[0]["kwargs"]["parent_span_id"] is not None
        assert log_capture[1]["kwargs"]["name"] == "http_request"

    @pytest.mark.unit
    def test_a_failing_log_cannot_replace_the_cancellation(
        self, log_capture: list[dict], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        logger = get_logger("tests.application.test_logging_api.interrupted_logging")

        def handler_already_closed(**_: object) -> None:
            raise RuntimeError("handler closed during shutdown")

        monkeypatch.setattr(logger, "_emit_interrupted_span", handler_already_closed)
        raised = asyncio.CancelledError()
        with (
            pytest.raises(asyncio.CancelledError) as excinfo,
            logger.span("http_request", root=True),
        ):
            raise raised
        assert excinfo.value is raised


class TestASpanThatRejectsIsNotReportedAsAFailure:
    @pytest.mark.unit
    def test_a_conflict_error_is_warning_with_no_traceback_and_is_marked_a_rejection(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = _scoped_logger(caplog, "rejecting")
        with logger.span("http_request", root=True):
            log_capture.clear()
            with pytest.raises(ConflictError), logger.span("db.probe.add"):
                raise ConflictError("duplicate name")
        errors = _events(log_capture, "span.error")
        assert len(errors) == 1
        record = errors[0]["kwargs"]
        assert record["level"] == logging.WARNING and record["exc_info"] is False
        assert (
            record["client_rejection"] is True
            and errors[0]["event_type"] is EventType.ISSUE_WARNING
        )

    @pytest.mark.unit
    def test_an_unrelated_exception_is_still_an_error_with_a_traceback(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = _scoped_logger(caplog, "still_failing")
        with logger.span("http_request", root=True):
            log_capture.clear()
            with pytest.raises(ValueError), logger.span("db.probe.add"):
                raise ValueError("query blew up")
        record = _events(log_capture, "span.error")[0]["kwargs"]
        assert record["level"] == logging.ERROR and record["exc_info"] is True
        assert record["client_rejection"] is False


# log_llm_call escalates a `length` finish_reason to WARNING even though success=True.
# Complements tests/application/test_llm_service_retry.py, which pins that
# llm_service_live.py READS finish_reason off response_metadata and passes it through; this class
# pins what log_llm_call DOES with it once it arrives — the escalation llm_service_live.py itself
# has no part in and should not have to know about.
class TestATruncatedLLMCallIsAWarning:
    @pytest.mark.unit
    @pytest.mark.parametrize("finish_reason", ["stop", "tool_calls", None])
    def test_a_normal_completion_stays_info(
        self, log_capture: list[dict], finish_reason: str | None
    ) -> None:
        logger = get_logger("tests.application.test_logging_api.llm_ok")

        logger.log_llm_call("gpt-test", duration_ms=12.0, success=True, finish_reason=finish_reason)

        record = log_capture[-1]["kwargs"]
        assert record["level"] == logging.INFO
        assert record["data"]["finish_reason"] == finish_reason

    # Verify an unhashable value where a stop reason belongs is ignored, not fatal.
    # `extra` is typed LogValue, which admits a list and a dict, so a provider answering with
    # a malformed `response_metadata` reaches the membership test below, which raises TypeError:
    # unhashable type unless guarded — the logging call would crash the request it was describing,
    # which is the one thing a logger must never do. Found by an independent review of this branch.
    @pytest.mark.unit
    @pytest.mark.parametrize("finish_reason", [[], {"stop": True}, 7])
    def test_a_malformed_finish_reason_does_not_take_the_logging_call_down(
        self, log_capture: list[dict], finish_reason: LogValue
    ) -> None:
        logger = get_logger("tests.application.test_logging_api.llm_malformed")

        logger.log_llm_call("gpt-test", duration_ms=12.0, success=True, finish_reason=finish_reason)

        record = log_capture[-1]["kwargs"]
        assert record["level"] == logging.INFO
        assert record["data"]["finish_reason"] == finish_reason

    @pytest.mark.unit
    def test_a_length_truncated_completion_is_a_warning(self, log_capture: list[dict]) -> None:
        logger = get_logger("tests.application.test_logging_api.llm_truncated")

        logger.log_llm_call("gpt-test", duration_ms=12.0, success=True, finish_reason="length")

        entry = log_capture[-1]
        record = entry["kwargs"]
        assert record["level"] == logging.WARNING
        assert record["data"]["finish_reason"] == "length"
        assert record["data"]["success"] is True
        # Visible without opening the structured payload — an operator scanning
        # the raw message text sees why this one is a WARNING and not just that it is one. `msg`
        # is log_event's second positional argument, so log_capture holds it at the top level of
        # the entry, not inside `kwargs` alongside `level` and `data`.
        assert "truncated" in entry["msg"]

    @pytest.mark.unit
    def test_a_failed_call_stays_a_warning_regardless_of_finish_reason(
        self, log_capture: list[dict]
    ) -> None:
        logger = get_logger("tests.application.test_logging_api.llm_failed")

        logger.log_llm_call("gpt-test", duration_ms=12.0, success=False, error="timed out")

        record = log_capture[-1]["kwargs"]
        assert record["level"] == logging.WARNING


def _ctx_snapshot() -> tuple[object, object, object, object]:
    from project.core.logging.context import (
        get_current_context,
        get_current_error_id,
        get_current_span,
        get_span_stats,
    )

    return (get_current_context(), get_current_span(), get_span_stats(), get_current_error_id())


class TestExceptionPreservationAndContextIsolation:
    @pytest.mark.unit
    async def test_concurrent_cancelled_and_rejected_requests_stay_isolated(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = get_logger("tests.application.test_logging_api.concurrent")
        caplog.set_level(logging.INFO, logger="tests.application.test_logging_api.concurrent")
        gate = asyncio.Event()

        async def cancelled_req() -> None:
            with logger.context(req="cancel"), logger.span("http_request", root=True) as root:
                gate.set()
                with logger.span("child.wait"):
                    await asyncio.sleep(10)
                root.output["status_code"] = 200

        async def rejected_req() -> None:
            await gate.wait()
            with logger.context(req="reject"), logger.span("http_request", root=True) as root:
                with pytest.raises(ConflictError), logger.span("db.item.add"):
                    raise ConflictError("dup")
                root.output["status_code"] = 409

        t1, t2 = asyncio.create_task(cancelled_req()), asyncio.create_task(rejected_req())
        await gate.wait()
        await t2
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        assert _ctx_snapshot() == ({}, (None, None), None, None)
        by_outcome = {
            e["kwargs"]["data"]["outcome"]: e["kwargs"]["data"]
            for e in log_capture
            if e["kwargs"].get("event_id") == "request.summary"
        }
        assert set(by_outcome) == {"cancelled", "client_error"}
        assert by_outcome["client_error"]["error_count"] == 0
        assert by_outcome["client_error"]["child_span_count"] == 1
        assert by_outcome["cancelled"]["child_span_count"] == 1
        assert by_outcome["client_error"]["root_span_id"] != by_outcome["cancelled"]["root_span_id"]

    @pytest.mark.unit
    def test_broken_span_error_handler_preserves_original_exception_and_resets_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dataclasses import dataclass
        from project.core.logging.context import get_current_span

        @dataclass(frozen=True)
        class _FrozenErr(Exception):
            code: str

        logger = get_logger("tests.application.test_logging_api.broken_handler")
        orig = logger.log_event

        def fail_on_error(*args: object, **kwargs: object) -> None:
            if kwargs.get("event_id") == "span.error":
                raise RuntimeError("broken log handler")
            orig(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(logger, "log_event", fail_on_error)
        err = _FrozenErr("E1")
        with pytest.raises(_FrozenErr) as caught:
            with logger.context(k="v"), logger.span("outer", root=True), logger.span("inner"):
                raise err
        assert caught.value is err
        assert _ctx_snapshot() == ({}, (None, None), None, None)

        monkeypatch.setattr(logger, "log_event", orig)
        with logger.span("outer_root", root=True) as outer:
            with logger.span("nested_root", root=True):
                pass
            assert get_current_span()[0] == outer.span_id

    @pytest.mark.unit
    @pytest.mark.parametrize("inherit", [False, True])
    async def test_background_task_releases_closed_root_exceptions(
        self, monkeypatch: pytest.MonkeyPatch, inherit: bool
    ) -> None:
        import contextvars
        import gc
        import weakref

        raw = logging.getLogger("tests.application.test_logging_api.bg_lifetime")
        monkeypatch.setattr(raw, "propagate", False)
        monkeypatch.setattr(raw, "handlers", [logging.NullHandler()])
        logger = get_logger("tests.application.test_logging_api.bg_lifetime")

        class _TrackedError(Exception):
            pass

        gate, late, done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        late_refs: list[weakref.ReferenceType[_TrackedError]] = []

        def log_late() -> None:
            try:
                with logger.span("late"):
                    err = _TrackedError("late")
                    late_refs.append(weakref.ref(err))
                    raise err
            except _TrackedError:
                pass

        async def child() -> None:
            await gate.wait()
            log_late()
            late.set()
            await done.wait()

        def spawn() -> tuple[weakref.ReferenceType[_TrackedError], asyncio.Task[None]]:
            with logger.span("root", root=True):
                task = asyncio.create_task(
                    child(), context=None if inherit else contextvars.Context()
                )
                try:
                    with logger.span("child"):
                        err = _TrackedError("initial")
                        ref = weakref.ref(err)
                        raise err
                except _TrackedError:
                    pass
                return ref, task

        ref, task = spawn()
        await asyncio.sleep(0)
        gc.collect()
        first_alive = ref() is not None
        gate.set()
        await asyncio.wait_for(late.wait(), timeout=3)
        gc.collect()
        late_alive = late_refs[0]() is not None
        done.set()
        await task
        assert (first_alive, late_alive) == (False, False)
