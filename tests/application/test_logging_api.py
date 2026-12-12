# FILE: tests/application/test_logging_api.py
# SUMMARY: Unit tests for the semantic logging helper API surface.

import asyncio
import contextlib
import logging
from pathlib import Path

import pytest

from project.core.logging import get_logger
from project.core.logging.logger_types import LogValue
from project.core.logging.enums import EventType
from project.domain.exceptions import ConflictError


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
        logger = get_logger("tests.application.test_logging_api.filtered")
        caplog.set_level(logging.INFO, logger="tests.application.test_logging_api.filtered")

        # Asserted inside the root span. Outside it, the root's own finish and
        # summary land in the capture too and could be misread as the child's.
        with logger.span("http_request", root=True):
            log_capture.clear()
            with logger.span("db.reference_task.get", task_id="x"):
                pass

            assert [event["kwargs"].get("event_id") for event in log_capture] == []

    # Verify turning DEBUG on restores the full trace — the guard is a filter, not a delete.
    @pytest.mark.unit
    def test_child_span_emits_both_events_when_debug_is_on(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = get_logger("tests.application.test_logging_api.verbose")
        caplog.set_level(logging.DEBUG, logger="tests.application.test_logging_api.verbose")

        with logger.span("http_request", root=True):
            log_capture.clear()
            with logger.span("db.reference_task.get", task_id="x"):
                pass

            assert [event["kwargs"].get("event_id") for event in log_capture] == [
                "span.start",
                "span.finish",
            ]

    # Verify the error branch survives the guard, resolving the caller it never resolved.
    @pytest.mark.unit
    def test_a_filtered_child_span_still_reports_its_error(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = get_logger("tests.application.test_logging_api.failing")
        caplog.set_level(logging.INFO, logger="tests.application.test_logging_api.failing")

        with logger.span("http_request", root=True):
            log_capture.clear()
            with pytest.raises(ValueError):
                with logger.span("db.reference_task.get", task_id="x"):
                    raise ValueError("query blew up")

        errors = [event for event in log_capture if event["kwargs"].get("event_id") == "span.error"]
        assert len(errors) == 1
        # The caller is resolved lazily inside the except branch, and it must still
        # name the frame that opened the span — not a frame inside logger.py or contextlib.
        caller = errors[0]["kwargs"]["_caller"]
        assert caller is not None
        assert Path(caller[0]).name == "test_logging_api.py"

    @pytest.mark.unit
    def test_a_filtered_child_span_is_counted_apart_from_the_ones_a_reader_can_find(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = get_logger("tests.application.test_logging_api.counted")
        caplog.set_level(logging.INFO, logger="tests.application.test_logging_api.counted")

        with logger.span("http_request", root=True):
            for _ in range(3):
                with logger.span("db.reference_task.get", task_id="x"):
                    pass
            with logger.span("db.reference_task.add", task_id="x", level=logging.INFO):
                pass

        summaries = [
            event for event in log_capture if event["kwargs"].get("event_id") == "request.summary"
        ]
        assert len(summaries) == 1
        data = summaries[0]["kwargs"]["data"]
        # `spans=` counts what the trace tree can show, because the tree is built
        # from span.finish and span.error and the filtered three wrote neither. Counting them here
        # anyway would make a summary read `spans=3` over a tree with no children in it, and a
        # reader could not tell a suppressed span from a miscount. What the filter swallowed is
        # reported beside it rather than folded in: "nothing happened" and "something happened
        # below the level you are reading" are different answers.
        assert data["child_span_count"] == 1
        assert data["filtered_child_span_count"] == 3

    # Verify a filtered child that raises or is cancelled lands in one counter, not both.
    @pytest.mark.unit
    @pytest.mark.parametrize("interruption", [ValueError("boom"), asyncio.CancelledError()])
    def test_a_filtered_span_that_fails_is_counted_once_where_it_can_be_read(
        self,
        log_capture: list[dict],
        caplog: pytest.LogCaptureFixture,
        interruption: BaseException,
    ) -> None:
        # span.error is written whatever the span's own level, so a filtered child
        # that fails is in the tree — it belongs in `spans=` and nowhere else. Counting the filter
        # at span open could not know that yet, so the same span was counted twice and one failed
        # query read as two spans, one of them invisible.
        logger = get_logger("tests.application.test_logging_api.failing")
        caplog.set_level(logging.INFO, logger="tests.application.test_logging_api.failing")

        with contextlib.suppress(BaseException):
            with logger.span("http_request", root=True):
                with logger.span("db.reference_task.get", task_id="x"):
                    raise interruption

        summaries = [
            event for event in log_capture if event["kwargs"].get("event_id") == "request.summary"
        ]
        assert len(summaries) == 1
        data = summaries[0]["kwargs"]["data"]
        assert data["child_span_count"] == 1
        assert data.get("filtered_child_span_count", 0) == 0


# Verify a span cut short by cancellation writes its error and summary and re-raises as-is.
# `except Exception` does not see asyncio.CancelledError, KeyboardInterrupt or SystemExit.
# A request cancelled by uvicorn's graceful-shutdown timeout therefore emitted span.start and
# nothing else, and the trace tree — built from span.finish and span.error — had no node for it.
# Measured: ['span.start'] against ['span.start', 'span.error', 'request.summary'] for a
# RuntimeError in the same harness.
class TestAnInterruptedSpanStillReportsItself:
    # Verify the three events appear, at WARNING, and the same object comes back out.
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
        logger = get_logger("tests.application.test_logging_api.interrupted")
        caplog.set_level(logging.INFO, logger="tests.application.test_logging_api.interrupted")
        raised = interruption()

        with pytest.raises(interruption) as excinfo:
            with logger.span("http_request", root=True):
                raise raised

        # Identity, not type. asyncio tells its own cancellation apart by the
        # object it threw; a re-raise that wrapped or re-created it would make the task look
        # like it failed with an unrelated error.
        assert excinfo.value is raised
        assert [event["kwargs"].get("event_id") for event in log_capture] == [
            "span.start",
            "span.error",
            "request.summary",
        ]
        error, summary = log_capture[1], log_capture[2]
        assert error["kwargs"]["exception_type"] == interruption.__name__
        assert error["kwargs"]["level"] == logging.WARNING
        # event_type is what the NDJSON carries and what a reader filters on;
        # the numeric level alone would let issue.error ship under a WARNING and mark every
        # cancelled request as an application failure.
        assert error["event_type"] is EventType.ISSUE_WARNING
        assert summary["kwargs"]["data"]["outcome"] == "cancelled"
        assert summary["kwargs"]["level"] == logging.WARNING

    @pytest.mark.unit
    def test_an_interrupted_child_span_is_reported_under_its_root(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = get_logger("tests.application.test_logging_api.interrupted_child")
        caplog.set_level(
            logging.INFO, logger="tests.application.test_logging_api.interrupted_child"
        )

        with pytest.raises(asyncio.CancelledError):
            with logger.span("http_request", root=True):
                log_capture.clear()
                with logger.span("db.reference_task.get", task_id="x"):
                    raise asyncio.CancelledError()

        # The child's own start was filtered at INFO, as for any child span; its
        # error is not, because a WARNING passes the same filter the ERROR branch relies on.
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

        # Had the RuntimeError escaped, it would carry the CancelledError only as
        # __context__ and uvicorn would record a task that failed rather than one it cancelled.
        with pytest.raises(asyncio.CancelledError) as excinfo:
            with logger.span("http_request", root=True):
                raise raised

        assert excinfo.value is raised


# A ConflictError/NotFoundError/etc. raised inside a span is the application working, not
# failing — the same fact exception_handlers.py already acts on, applied here to the span itself.
# Without this distinction span() judges every exception the same way: ERROR, full
# traceback. A nested span that raises a domain rejection — a repository call translating a
# duplicate name, an application-layer span checking a precondition — would write a record
# indistinguishable from a real crash, moments before exception_handlers.py writes the correct
# one for the very same exception.
# The integration-level version of this guard is
# tests/application/test_client_errors_are_not_service_errors.py's
# TestARejectionInsideANestedSpanIsNotAFailure, which drives a real request end to end; this class
# is the unit-level one, isolating span() the way TestAnInterruptedSpanStillReportsItself above
# isolates the interruption branch.
class TestASpanThatRejectsIsNotReportedAsAFailure:
    @pytest.mark.unit
    def test_a_conflict_error_is_warning_with_no_traceback_and_is_marked_a_rejection(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = get_logger("tests.application.test_logging_api.rejecting")
        caplog.set_level(logging.INFO, logger="tests.application.test_logging_api.rejecting")

        # pytest.raises wraps only the nested span, not the root — exactly the
        # shape production has, where exception_handlers.py (standing in for pytest.raises here)
        # stops the exception before it ever reaches the root http_request span. Wrapping the root
        # too would make the SAME exception object cross two spans, and root's own except branch
        # would write a second span.error alongside the one this test means to isolate.
        with logger.span("http_request", root=True):
            log_capture.clear()
            with pytest.raises(ConflictError):
                with logger.span("db.probe.add"):
                    raise ConflictError("duplicate name")

        errors = [event for event in log_capture if event["kwargs"].get("event_id") == "span.error"]
        assert len(errors) == 1
        record = errors[0]["kwargs"]
        assert record["level"] == logging.WARNING
        assert record["exc_info"] is False
        assert record["client_rejection"] is True
        assert errors[0]["event_type"] is EventType.ISSUE_WARNING

    # Verify the new branch did not quieten the failures that ARE the application's own.
    @pytest.mark.unit
    def test_an_unrelated_exception_is_still_an_error_with_a_traceback(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        logger = get_logger("tests.application.test_logging_api.still_failing")
        caplog.set_level(logging.INFO, logger="tests.application.test_logging_api.still_failing")

        with logger.span("http_request", root=True):
            log_capture.clear()
            with pytest.raises(ValueError):
                with logger.span("db.probe.add"):
                    raise ValueError("query blew up")

        errors = [event for event in log_capture if event["kwargs"].get("event_id") == "span.error"]
        record = errors[0]["kwargs"]
        assert record["level"] == logging.ERROR
        assert record["exc_info"] is True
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


class TestExceptionPreservationAndContextIsolation:
    @pytest.mark.unit
    async def test_concurrent_cancelled_and_rejected_requests_stay_isolated(
        self, log_capture: list[dict], caplog: pytest.LogCaptureFixture
    ) -> None:
        from project.core.logging.context import (
            get_current_context,
            get_current_error_id,
            get_current_span,
            get_span_stats,
        )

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
                with pytest.raises(ConflictError):
                    with logger.span("db.item.add"):
                        raise ConflictError("dup")
                root.output["status_code"] = 409

        t1 = asyncio.create_task(cancelled_req())
        t2 = asyncio.create_task(rejected_req())
        await gate.wait()
        await t2
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1

        assert (
            get_current_context(),
            get_current_span(),
            get_span_stats(),
            get_current_error_id(),
        ) == ({}, (None, None), None, None)
        summaries = [
            e["kwargs"]["data"]
            for e in log_capture
            if e["kwargs"].get("event_id") == "request.summary"
        ]
        by_outcome = {s["outcome"]: s for s in summaries}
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
        from project.core.logging.context import (
            get_current_context,
            get_current_error_id,
            get_current_span,
            get_span_stats,
        )

        @dataclass(frozen=True)
        class _FrozenErr(Exception):
            code: str

        logger = get_logger("tests.application.test_logging_api.broken_handler")
        orig_log_event = logger.log_event

        def fail_on_span_error(*args: object, **kwargs: object) -> None:
            if kwargs.get("event_id") == "span.error":
                raise RuntimeError("broken log handler")
            orig_log_event(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(logger, "log_event", fail_on_span_error)
        err = _FrozenErr("E1")
        with pytest.raises(_FrozenErr) as caught:
            with logger.context(k="v"), logger.span("outer", root=True), logger.span("inner"):
                raise err
        assert caught.value is err
        assert (
            get_current_context(),
            get_current_span(),
            get_span_stats(),
            get_current_error_id(),
        ) == ({}, (None, None), None, None)

        # Next request starts with clean context and restores outer root on nested root=True.
        monkeypatch.setattr(logger, "log_event", orig_log_event)
        with logger.span("outer_root", root=True) as outer:
            with logger.span("nested_root", root=True):
                pass
            assert get_current_span()[0] == outer.span_id
