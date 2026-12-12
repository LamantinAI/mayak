# FILE: tests/application/test_trace_formatter_failure_visibility.py
# SUMMARY: Regression guards proving failed, cancelled, rejected, and multi-root traces render accurately.

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from project.core.logging.trace_formatter import (
    format_all_traces_for_llm,
    format_trace_for_llm,
    prepend_trace_summary,
    render_inventory_note,
    trace_inventory,
)

_FAILED_TRACE = "aaaaaaaa1111"
_OK_TRACE = "bbbbbbbb2222"
_CANCELLED_TRACE = "cccccccc3333"
_REJECTED_TRACE = "dddddddd4444"


def _line(**event: Any) -> str:
    return json.dumps(event)


def _req(
    tid: str,
    sid: str,
    method: str,
    path: str,
    status: int | None = 200,
    outcome: str = "ok",
    extra: list[str] | None = None,
    *,
    errors: int = 0,
    root_key: bool = True,
    seq: int = 1,
    finish: bool = True,
) -> list[str]:
    base = {"trace_id": tid, "span_id": sid, "span_name": "http_request", "parent_span_id": None}
    out = [_line(seq=seq, event_id="span.start", data={"method": method, "path": path}, **base)]
    if extra:
        out.extend(extra)
    if finish:
        data = {"output": {"status_code": status}} if status is not None else {}
        out.append(_line(seq=seq + 2, event_id="span.finish", duration_ms=5.0, data=data, **base))
        sdata: dict[str, Any] = {"child_span_count": 0, "error_count": errors, "outcome": outcome}
        if status is not None:
            sdata["status_code"] = status
        if root_key:
            sdata["root_span_id"] = sid
        out.append(_line(seq=seq + 3, trace_id=tid, event_id="request.summary", data=sdata))
    return out


def _ok_tail() -> list[str]:
    return _req(_OK_TRACE, "s2", "GET", "/health", seq=5, root_key=False)


def _cancel_events(tid: str, sid: str, *, root_key: bool = False) -> list[str]:
    sdata: dict[str, Any] = {"child_span_count": 0, "error_count": 0, "outcome": "cancelled"}
    if root_key:
        sdata["root_span_id"] = sid
    return [
        _line(
            seq=2,
            trace_id=tid,
            level="WARNING",
            event_id="span.error",
            span_id=sid,
            span_name="http_request",
            parent_span_id=None,
            duration_ms=30000.0,
            data={"exception_type": "CancelledError", "error_message": ""},
        ),
        _line(seq=3, trace_id=tid, level="WARNING", event_id="request.summary", data=sdata),
    ]


def _log_with_failed_then_ok() -> list[str]:
    crit = _line(
        seq=3,
        trace_id=_FAILED_TRACE,
        event_id="critical.unexpected_server_error",
        data={
            "failure_type": "unexpected_server_error",
            "exception_type": "KeyError",
            "exception_message": "'customer_id'",
        },
    )
    return (
        _req(
            _FAILED_TRACE, "s1", "POST", "/orders", 500, "failed", [crit], errors=1, root_key=False
        )
        + _ok_tail()
    )


def _log_with_cancelled_then_ok() -> list[str]:
    return (
        _req(
            _CANCELLED_TRACE,
            "s3",
            "POST",
            "/slow",
            extra=_cancel_events(_CANCELLED_TRACE, "s3"),
            finish=False,
        )
        + _ok_tail()
    )


def _log_with_rejected_then_ok() -> list[str]:
    rej = _line(
        seq=2,
        trace_id=_REJECTED_TRACE,
        level="WARNING",
        event_id="client_error.validation_error",
        span_id="s4",
        data={
            "error_type": "validation_error",
            "exception_type": "ValidationError",
            "message": "title must not be empty",
        },
    )
    return (
        _req(
            _REJECTED_TRACE,
            "s4",
            "POST",
            "/reference-tasks",
            422,
            "client_error",
            [rej],
            root_key=False,
        )
        + _ok_tail()
    )


class TestFailureIsVisible:
    @pytest.mark.unit
    def test_critical_event_appears_in_rendered_trace(self) -> None:
        rendered = format_trace_for_llm(_log_with_failed_then_ok(), trace_id=_FAILED_TRACE)
        assert (
            "unexpected_server_error" in rendered
            and "KeyError" in rendered
            and "'customer_id'" in rendered
        )

    @pytest.mark.unit
    def test_root_span_is_marked_failed_even_without_span_error(self) -> None:
        rendered = format_trace_for_llm(_log_with_failed_then_ok(), trace_id=_FAILED_TRACE)
        root_line = next(line for line in rendered.splitlines() if "http_request" in line)
        assert "✗" in root_line and "✓" not in root_line

    @pytest.mark.unit
    def test_successful_trace_still_renders_as_success(self) -> None:
        rendered = format_trace_for_llm(_log_with_failed_then_ok(), trace_id=_OK_TRACE)
        root_line = next(line for line in rendered.splitlines() if "http_request" in line)
        assert "✓" in root_line


class TestHiddenTracesAreAnnounced:
    @pytest.mark.unit
    def test_inventory_lists_traces_and_marks_failures(self) -> None:
        assert trace_inventory(_log_with_failed_then_ok()) == (
            [_FAILED_TRACE, _OK_TRACE],
            {_FAILED_TRACE},
            set(),
        )

    @pytest.mark.unit
    def test_note_warns_about_hidden_failed_trace(self) -> None:
        trace_ids, failed, _ = trace_inventory(_log_with_failed_then_ok())
        note = render_inventory_note(trace_ids, failed, _OK_TRACE)
        assert "1 with errors" in note and _FAILED_TRACE[:8] in note and "--all" in note

    @pytest.mark.unit
    def test_note_is_empty_when_nothing_is_hidden(self) -> None:
        assert render_inventory_note([_OK_TRACE], set(), _OK_TRACE) == ""


class TestCancelledIsNotFailed:
    @pytest.mark.unit
    def test_root_span_is_marked_stopped_not_failed(self) -> None:
        rendered = format_trace_for_llm(_log_with_cancelled_then_ok(), trace_id=_CANCELLED_TRACE)
        root_line = next(line for line in rendered.splitlines() if "http_request" in line)
        assert "⊘ CancelledError" in root_line and "✗" not in root_line

    @pytest.mark.unit
    def test_inventory_names_the_cancelled_trace_separately(self) -> None:
        assert trace_inventory(_log_with_cancelled_then_ok()) == (
            [_CANCELLED_TRACE, _OK_TRACE],
            set(),
            {_CANCELLED_TRACE},
        )

    @pytest.mark.unit
    def test_note_says_cancelled_rather_than_with_errors(self) -> None:
        trace_ids, failed, cancelled = trace_inventory(_log_with_cancelled_then_ok())
        note = render_inventory_note(trace_ids, failed, _OK_TRACE, cancelled)
        assert "1 cancelled" in note and "with errors" not in note and "--all" in note

    @pytest.mark.unit
    def test_a_handled_interruption_in_a_child_does_not_fail_the_request(self) -> None:
        child = _line(
            seq=2,
            trace_id=_OK_TRACE,
            level="WARNING",
            event_id="span.error",
            span_id="s5",
            span_name="llm.call",
            parent_span_id="s2",
            duration_ms=1.0,
            data={"exception_type": "CancelledError"},
        )
        lines = _req(_OK_TRACE, "s2", "GET", "/health", extra=[child])
        root_line = next(
            line
            for line in format_trace_for_llm(lines, trace_id=_OK_TRACE).splitlines()
            if "http_request" in line
        )
        assert "✓" in root_line and "✗" not in root_line

    @pytest.mark.unit
    def test_a_trace_that_failed_before_it_was_cancelled_counts_as_failed(self) -> None:
        lines = _log_with_cancelled_then_ok()
        lines.insert(
            1,
            _line(
                seq=1,
                trace_id=_CANCELLED_TRACE,
                level="ERROR",
                event_id="span.error",
                span_id="s4",
                span_name="db.reference_task.get",
                parent_span_id="s3",
                duration_ms=1.0,
                data={"exception_type": "OperationalError"},
            ),
        )
        _, failed, cancelled = trace_inventory(lines)
        assert failed == {_CANCELLED_TRACE} and cancelled == set()

    @pytest.mark.unit
    def test_all_traces_view_contains_both_requests(self) -> None:
        rendered = format_all_traces_for_llm(_log_with_failed_then_ok())
        assert (
            "/orders" in rendered
            and "/health" in rendered
            and "unexpected_server_error" in rendered
        )


class TestARejectionIsShownAndIsNotAFailure:
    @pytest.mark.unit
    def test_the_rejection_reason_appears_in_the_tree(self) -> None:
        rendered = format_trace_for_llm(_log_with_rejected_then_ok(), trace_id=_REJECTED_TRACE)
        assert "validation_error" in rendered and "title must not be empty" in rendered

    @pytest.mark.unit
    def test_the_root_line_is_not_marked_failed(self) -> None:
        rendered = format_trace_for_llm(_log_with_rejected_then_ok(), trace_id=_REJECTED_TRACE)
        root_line = next(line for line in rendered.splitlines() if "http_request" in line)
        assert "✗" not in root_line

    @pytest.mark.unit
    def test_the_inventory_does_not_count_a_rejection_among_the_failures(self) -> None:
        assert trace_inventory(_log_with_rejected_then_ok()) == (
            [_REJECTED_TRACE, _OK_TRACE],
            set(),
            set(),
        )


def _uniform_log(traces: int) -> list[str]:
    lines: list[str] = []
    for n in range(traces):
        tid, root, tool = f"{n:08x}-uniform", f"r{n}", f"t{n}"
        common: dict[str, Any] = {"trace_id": tid, "parent_span_id": None}
        lines += [
            _line(**common, event_id="span.start", span_id=root, span_name="http_request"),
            _line(
                **{**common, "parent_span_id": root},
                event_id="span.start",
                span_id=tool,
                span_name="agent.tool.lookup",
                data={"input_params": {"query": f"q{n}"}},
            ),
            _line(
                **{**common, "parent_span_id": root},
                event_id="span.finish",
                span_id=tool,
                span_name="agent.tool.lookup",
                duration_ms=1.0,
            ),
            _line(
                **common,
                event_id="span.finish",
                span_id=root,
                span_name="http_request",
                duration_ms=2.0,
            ),
            _line(
                **common,
                event_id="request.summary",
                data={
                    "child_span_count": 1,
                    "filtered_child_span_count": 1,
                    "outcome": "ok",
                    "status_code": 200,
                },
            ),
        ]
    return lines


def _count_json_loads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls = [0]
    real = json.loads

    def counting(*args: Any, **kwargs: Any) -> Any:
        calls[0] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(json, "loads", counting)
    return calls


@pytest.mark.unit
@pytest.mark.parametrize("traces", [40, 80])
def test_all_traces_parse_each_line_once(monkeypatch: pytest.MonkeyPatch, traces: int) -> None:
    lines = _uniform_log(traces)
    calls = _count_json_loads(monkeypatch)
    rendered = format_all_traces_for_llm(lines)
    assert calls[0] <= len(lines) and rendered.count("\n\n---\n\n") == traces - 1


@pytest.mark.unit
def test_all_traces_is_the_single_view_of_each_joined() -> None:
    rejected, cancelled = _log_with_rejected_then_ok()[:4], _log_with_cancelled_then_ok()[:3]
    legacy = [
        line.replace(_FAILED_TRACE, "eeeeeeee5555").replace(
            '"outcome": "failed"', '"success": false'
        )
        for line in _log_with_failed_then_ok()[:4]
    ]
    interleaved = [line for pair in zip(rejected, cancelled) for line in pair] + rejected[3:]
    noise = ["", "{broken", _line(seq=0, event_id="startup", msg="no trace"), "   "]
    lines = noise + interleaved + legacy + _uniform_log(2) + _log_with_failed_then_ok()
    singles = [format_trace_for_llm(lines, trace_id=tid) for tid in trace_inventory(lines)[0]]
    assert len(singles) == 7 and "FAILED (legacy)" in singles[2]
    assert format_all_traces_for_llm(lines) == "\n\n---\n\n".join(singles)


@pytest.mark.unit
def test_all_traces_skips_events_that_are_not_trace_events() -> None:
    odd = [_line(trace_id=7, event_id="span.start", span_id="x", span_name="http_request"), "[1]"]
    rendered = format_all_traces_for_llm(odd + _log_with_failed_then_ok())
    assert rendered == format_all_traces_for_llm(_log_with_failed_then_ok())
    assert _FAILED_TRACE[:8] in rendered and _OK_TRACE[:8] in rendered


@pytest.mark.unit
def test_shutdown_summary_parses_once_and_keeps_the_raw_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = [line + "\n" for line in _uniform_log(400)]
    log = tmp_path / "app.ndjson"
    log.write_text("".join(lines), encoding="utf-8")
    expected = format_all_traces_for_llm(lines).split("\n")
    calls = _count_json_loads(monkeypatch)
    assert prepend_trace_summary(str(log)) is True
    assert calls[0] <= len(lines)
    written = log.read_text(encoding="utf-8").splitlines(keepends=True)
    header = [f"# {line}\n" for line in expected]
    assert written[2 : 2 + len(header)] == header and written[-len(lines) :] == lines


@pytest.mark.unit
def test_shared_trace_multi_root_edge_cases_cli_and_prepend(tmp_path: Path) -> None:
    shared_a = "12345678aaaa"
    shared_b = "12345678bbbb"
    late_orphan = _line(
        seq=9,
        trace_id=shared_a,
        event_id="critical.late_fault",
        data={"failure_type": "late_fault", "message": "after close"},
    )
    unbound_legacy_summary = _line(
        seq=10,
        trace_id=shared_a,
        event_id="request.summary",
        data={"outcome": "ok", "status_code": 200},
    )
    corpus = (
        _req(shared_a, "r1", "GET", "/rej", 409, "client_error")
        + _req(
            shared_a,
            "r2",
            "POST",
            "/cancel",
            extra=_cancel_events(shared_a, "r2", root_key=True),
            finish=False,
        )
        + [late_orphan, unbound_legacy_summary]
        + _req(shared_b, "r3", "GET", "/ok")
    )
    # Same first 8 chars stay distinct; ambiguous prefix reports diagnostic.
    assert trace_inventory(corpus) == ([shared_a, shared_b], {shared_a}, set())
    assert "2 traces start with 12345678" in format_trace_for_llm(corpus, trace_id="12345678")

    single_a = format_trace_for_llm(corpus, trace_id=shared_a)
    assert "GET /rej" in single_a and "POST /cancel" in single_a and "CLIENT_ERROR 409" in single_a
    assert "⊘ CancelledError" in single_a and "[Unbound events]" in single_a
    assert "late_fault" in single_a
    # Unbound fault must not stain the 409 root as a server failure.
    rej_block = single_a.split("POST /cancel")[0]
    assert "✗" not in rej_block

    # Default selection picks the last HTTP trace; CLI --trace returns all roots of shared_a.
    assert "GET /ok" in format_trace_for_llm(corpus) and "GET /rej" not in format_trace_for_llm(
        corpus
    )
    log_path = tmp_path / "corpus.ndjson"
    raw_lines = [line + "\n" for line in corpus]
    log_path.write_text("".join(raw_lines), encoding="utf-8")
    cli = subprocess.run(
        [
            sys.executable,
            "-m",
            "project.core.logging.trace_formatter",
            str(log_path),
            "--trace",
            shared_a,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert single_a in cli.stdout
    assert prepend_trace_summary(str(log_path)) is True
    written = log_path.read_text(encoding="utf-8").splitlines(keepends=True)
    assert written[-len(raw_lines) :] == raw_lines


@pytest.mark.unit
@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_and_duplicate_summaries_go_to_unbound_regardless_of_order(
    reverse: bool,
) -> None:
    def ev(eid: str, sid: str, **extra: Any) -> str:
        return _line(trace_id="tr", span_id=sid, event_id=eid, span_name="http_request", **extra)

    summaries = [
        ev(
            "request.summary",
            "a",
            data={"root_span_id": "a", "outcome": "server_error", "status_code": 503},
        ),
        ev("request.summary", "b", data={"root_span_id": "a", "outcome": "ok", "status_code": 200}),
        ev("request.summary", "a", data={"root_span_id": "a", "outcome": "ok", "status_code": 200}),
    ]
    if reverse:
        summaries = [summaries[1], summaries[0], summaries[2]]
    logs = [
        ev("span.start", "a", data={"method": "GET", "path": "/a"}),
        ev("span.start", "b", data={"method": "GET", "path": "/b"}),
        ev("span.finish", "a", data={"output": {"status_code": 503}}),
        ev("span.finish", "b", data={"output": {"status_code": 200}}),
        *summaries,
    ]
    body, sep, unbound = format_all_traces_for_llm(logs).partition("[Unbound events]")
    assert sep and "SERVER_ERROR 503" in body.split("GET /b")[0]
    assert unbound.count("OK 200") == 2


@pytest.mark.unit
def test_summary_ancestry_rotated_root_and_incomplete_with_error() -> None:
    def ev(eid: str, sid: str, **extra: Any) -> str:
        return _line(trace_id="tr", span_id=sid, event_id=eid, **extra)

    # Grandchild span_id resolves to root "a"; legacy unknown span_id stays unbound even for 1 root.
    chain_logs = [
        ev("span.start", "a", span_name="http_request", data={"method": "GET", "path": "/a"}),
        ev("span.finish", "ca", span_name="db.one", parent_span_id="a"),
        ev("span.finish", "gca", span_name="db.two", parent_span_id="ca"),
        ev("span.finish", "a", span_name="http_request", data={"output": {"status_code": 200}}),
        ev("request.summary", "gca", data={"outcome": "ok", "status_code": 200}),
        ev("request.summary", "missing", data={"outcome": "server_error", "status_code": 503}),
    ]
    body, sep, unbound = format_all_traces_for_llm(chain_logs).partition("[Unbound events]")
    assert sep and "OK 200" in body and "SERVER_ERROR 503" in unbound

    # Unfinished start with inner error shows both INCOMPLETE and the error reason, without ✓.
    incomplete_logs = [
        ev("span.start", "x", span_name="http_request", data={"method": "POST", "path": "/cut"}),
        ev("error.transient", "x", data={"message": "upstream reset"}),
    ]
    rendered = format_all_traces_for_llm(incomplete_logs)
    assert "INCOMPLETE" in rendered and "upstream reset" in rendered and "✓" not in rendered


@pytest.mark.unit
def test_missing_middle_finish_preserves_http_ancestry() -> None:
    rows = _req("t", "a", "GET", "/a", 503, "server_error")
    events = [
        _line(
            trace_id="t", event_id="span.start", span_name="db.one", span_id="p", parent_span_id="a"
        ),
        _line(
            trace_id="t",
            event_id="span.finish",
            span_name="db.two",
            span_id="c",
            parent_span_id="p",
        ),
    ]
    rows[-1] = _line(**json.loads(rows[-1]), span_id="c")
    rendered = format_all_traces_for_llm(rows[:1] + events + rows[1:] + _req("t", "b", "GET", "/b"))
    first, second = rendered.split("GET /b")
    assert "SERVER_ERROR 503" in first and "db.two" in first and "OK 200" in second
    assert "[Unbound events]" not in rendered


@pytest.mark.unit
@pytest.mark.parametrize("code", [503, 404, 200])
def test_http_finish_without_summary(code: int) -> None:
    rows = _req("t", "a", "GET", "/a", code)[:-1]
    rendered = format_all_traces_for_llm(rows)
    assert ("✗ HTTP 503 (span.finish)" in rendered) == (code == 503)
    assert trace_inventory(rows)[1] == ({"t"} if code == 503 else set())
