# FILE: project/core/logging/trace_formatter.py
# SUMMARY: NDJSON-to-text tree transformer for LLM-friendly trace visualization.
# Re-export the parser names so older imports still work.

from __future__ import annotations

import io
import os
import stat
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any, Iterable

from project.core.logging.enums import RequestOutcome
from project.core.logging.trace_tree import (
    LeafEvent,
    SpanNode,
    _build_trace_forest,
    _build_tree as _build_tree,
    _parse_events,
    _trace_events,
    _trace_meta,
    _TOOL_SPAN_PREFIX,
)

# Routine outcomes include 4xx; reserve the failed marker for server-side faults.
_ROUTINE_STATUSES = frozenset(
    {RequestOutcome.OK.value.upper(), "UNKNOWN", RequestOutcome.CLIENT_ERROR.value.upper()}
)


# ==================== RENDERING ====================


_MAX_ARG_CHARS = 80


# Escape line breaks before clipping so a model argument cannot look like a second tree node.
def _clipped(value: str) -> str:
    flattened = value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
    if len(flattened) <= _MAX_ARG_CHARS:
        return flattened
    return f"{flattened[:_MAX_ARG_CHARS]}… (+{len(flattened) - _MAX_ARG_CHARS} chars)"


def _error_suffix(node: SpanNode) -> str:
    mark = "⊘" if node.interrupted else ("⚠" if node.client_rejection else "✗")
    return f" {mark} {node.error}" + (f" at {node.error_site}" if node.error_site else "")


def _render_span_line(node: SpanNode) -> str:
    sid = f"[{node.span_id[:8]}] " if node.span_id else ""
    dur = f"({node.duration_ms}ms)" if node.duration_ms is not None else ""
    if node.error:
        suffix = _error_suffix(node)
    else:
        out_parts = [
            f"{k}={v}" if isinstance(v, (int, float, bool)) else f'{k}="{v}"'
            for k, v in node.output.items()
            if isinstance(v, (int, float, bool, str))
        ]
        suffix = f" → {', '.join(out_parts)}" if out_parts else ""

    args_suffix = ""
    if node.name.startswith(_TOOL_SPAN_PREFIX) and node.input_params:
        arg_parts = [
            f"{k}={v}" if isinstance(v, (int, float, bool)) else f'{k}="{_clipped(v)}"'
            for k, v in node.input_params.items()
            if isinstance(v, (int, float, bool, str))
        ]
        if arg_parts:
            args_suffix = f" ({', '.join(arg_parts)})"

    return f"{sid}{node.name}{args_suffix} {dur}{suffix}".strip()


def _render_tree(
    node: SpanNode | LeafEvent,
    prefix: str = "",
    is_last: bool = True,
) -> list[str]:
    connector = "└── " if is_last else "├── "

    if isinstance(node, LeafEvent):
        return [f"{prefix}{connector}{node.summary}"]

    line = _render_span_line(node)
    result = [f"{prefix}{connector}{line}"]

    child_prefix = prefix + ("    " if is_last else "│   ")
    for i, child in enumerate(node.children):
        child_is_last = i == len(node.children) - 1
        result.extend(_render_tree(child, child_prefix, child_is_last))

    return result


# ==================== PUBLIC API ====================


# Render the outcome of a request.summary payload, understanding both the current and the pre-2026-08-05 shape.
# Logs written before `outcome` existed carry a boolean `success`. Defaulting a missing
# `outcome` to OK made every archived failure render as OK — the exact lie the outcome field was
# introduced to remove, reappearing in the reader instead of the writer. Old files are the ones an
# agent opens when investigating something that already went wrong, so they matter most.
def _summary_status(sdata: dict[str, Any]) -> str:
    outcome = sdata.get("outcome")
    if isinstance(outcome, str):
        return outcome.upper()
    legacy_success = sdata.get("success")
    if isinstance(legacy_success, bool):
        return RequestOutcome.OK.value.upper() if legacy_success else "FAILED (legacy)"
    return "UNKNOWN"


# trace_id: Auto-detects if None.
def format_trace_for_llm(
    lines: Iterable[str],
    *,
    trace_id: str | None = None,
) -> str:
    events, meta = _parse_events(lines, trace_id)
    if not events:
        return f"({meta.get('selection_error', 'no events found')})"
    return _format_events(events, meta)


def _subtree_has_failure(node: SpanNode) -> bool:
    if node.error and not node.interrupted and not node.client_rejection:
        return True
    return any(
        child.is_failure if isinstance(child, LeafEvent) else _subtree_has_failure(child)
        for child in node.children
    )


def _format_summary_lines(summary: dict[str, Any]) -> list[str]:
    sdata = summary.get("data", {}) if isinstance(summary.get("data"), dict) else {}
    spans = sdata.get("child_span_count", 0)
    filtered = sdata.get("filtered_child_span_count", 0)
    hidden = (
        f" (+{filtered} below the log level, not written)"
        if isinstance(filtered, int) and filtered > 0
        else ""
    )
    status = _summary_status(sdata)
    status_code = sdata.get("status_code")
    if status_code is not None:
        status = f"{status} {status_code}"
    lines = [
        f"request.summary: {spans} spans{hidden}, {sdata.get('llm_calls', 0)} llm_calls, "
        f"{sdata.get('error_count', 0)} errors → {status}"
    ]
    if hidden:
        lines.append("  Use level=logging.INFO for an important span you need in this trace.")
    return lines


def _server_error(name: str, output: Any) -> int | None:
    code = (
        output.get("status_code") if name == "http_request" and isinstance(output, dict) else None
    )
    return code if isinstance(code, int) and 500 <= code < 600 else None


def _render_root_block(root: SpanNode, cancelled_status: str) -> list[str]:
    summary_data = (
        root.summary.get("data", {})
        if root.summary and isinstance(root.summary.get("data"), dict)
        else {}
    )
    summary_status = _summary_status(summary_data) if root.summary else None
    failure_code = _server_error(root.name, root.output) if root.summary is None else None
    root_failed = _subtree_has_failure(root) or (
        summary_status is not None and summary_status not in _ROUTINE_STATUSES | {cancelled_status}
    )
    root_cancelled = not root_failed and summary_status == cancelled_status

    incomplete = not root.completed and root.summary is None
    sid = f"[{root.span_id[:8]}] " if root.span_id else ""
    dur = f"({root.duration_ms}ms)" if root.duration_ms is not None else ""
    if root.error:
        mark = _error_suffix(root)
    elif failure_code is not None:
        mark = f" ✗ HTTP {failure_code} (span.finish)"
    elif root_failed:
        mark = " ✗ INCOMPLETE" if incomplete else " ✗"
    elif root_cancelled:
        mark = " ⊘"
    elif incomplete:
        mark = " INCOMPLETE"
    else:
        mark = " ✓"

    lines = [f"{sid}{root.name} {dur}{mark}".strip()]
    for i, child in enumerate(root.children):
        lines.extend(_render_tree(child, "", i == len(root.children) - 1))
    if root.summary:
        lines.extend(_format_summary_lines(root.summary))
    return lines


# The text of one trace from its already parsed events and their _trace_meta.
def _format_events(events: list[dict[str, Any]], meta: dict[str, Any]) -> str:
    roots, unbound_summaries, unbound_leaves = _build_trace_forest(events)
    if not roots:
        return "(no spans found)"

    cancelled_status = RequestOutcome.CANCELLED.value.upper()
    parts: list[str] = []
    tid = meta.get("trace_id", "")[:8]
    header_parts = [f"[Trace: {tid}]"]
    if meta.get("session_id"):
        header_parts.append(f"[Session: {meta['session_id']}]")
    if meta.get("user_id"):
        header_parts.append(f"[User: {meta['user_id']}]")
    parts.append(" ".join(header_parts))

    if len(roots) == 1:
        root = roots[0]
        method = root.meta.get("method") or meta.get("method", "")
        path = root.meta.get("path") or meta.get("path", "")
        if method:
            parts.append(f"{method} {path}")
        parts.append("")
        parts.extend(_render_root_block(root, cancelled_status))
    else:
        for root in roots:
            parts.append("")
            method = root.meta.get("method", "")
            tags = [
                f"[{label}: {root.meta[key]}]"
                for key, label in (("session_id", "Session"), ("user_id", "User"))
                if root.meta.get(key) and root.meta.get(key) != meta.get(key)
            ]
            heading = f"{method} {root.meta.get('path', '')}".strip()
            if tags:
                heading = f"{heading} {' '.join(tags)}".strip()
            if heading:
                parts.append(heading)
            parts.extend(_render_root_block(root, cancelled_status))

    if unbound_leaves or unbound_summaries:
        parts.extend(["", "[Unbound events]"])
        for leaf in unbound_leaves:
            parts.append(f"  {leaf.summary}")
        for summary in unbound_summaries:
            parts.extend(_format_summary_lines(summary))

    return "\n".join(parts)


# Every line parsed once and grouped by trace. Each trace used to re-parse the whole file — lines ×
# (traces + 1) json.loads calls, 18.6 s for 800 traces — which the shutdown summary
# (ENABLE_FULL_TRACE) has to finish inside the container's 45 s stop grace.
def format_all_traces_for_llm(lines: Iterable[str]) -> str:
    by_trace: dict[str, list[dict[str, Any]]] = {}
    http_trace_ids: dict[str, None] = {}
    for ev in _trace_events(lines):
        tid = ev["trace_id"]
        by_trace.setdefault(tid, []).append(ev)
        if ev.get("event_id") == "span.start" and ev.get("span_name") == "http_request":
            http_trace_ids.setdefault(tid)

    if not http_trace_ids:
        return "(no HTTP traces found)"

    sections: list[str] = []
    for tid in http_trace_ids:
        tree = _format_events(by_trace[tid], _trace_meta(tid, by_trace[tid]))
        if tree and not tree.startswith("(no"):
            sections.append(tree)

    return "\n\n---\n\n".join(sections) if sections else "(no traces rendered)"


# Returns ordered HTTP trace ids, the subset that carries
# a failure, and the subset that was cancelled without failing.
def trace_inventory(lines: Iterable[str]) -> tuple[list[str], set[str], set[str]]:
    trace_ids: list[str] = []
    seen: set[str] = set()
    failed: set[str] = set()
    cancelled: set[str] = set()
    cancelled_status = RequestOutcome.CANCELLED.value.upper()

    for ev in _trace_events(lines):
        tid = ev["trace_id"]
        eid = ev.get("event_id", "")
        if eid == "span.start" and ev.get("span_name") == "http_request" and tid not in seen:
            trace_ids.append(tid)
            seen.add(tid)

        # Rejection and interruption share WARNING. A recorded failure takes precedence.
        if eid == "span.error":
            error_data = ev.get("data", {}) if isinstance(ev.get("data"), dict) else {}
            if ev.get("level") == "WARNING":
                if not error_data.get("client_rejection"):
                    cancelled.add(tid)
            else:
                failed.add(tid)
        elif eid == "span.finish":
            data = ev.get("data")
            if isinstance(data, dict) and _server_error(
                ev.get("span_name", ""), data.get("output")
            ):
                failed.add(tid)
        elif eid.startswith(("critical.", "error.")):
            failed.add(tid)
        elif eid == "request.summary":
            data = ev.get("data", {}) if isinstance(ev.get("data"), dict) else {}
            status = _summary_status(data)
            if status == cancelled_status:
                cancelled.add(tid)
            elif status not in _ROUTINE_STATUSES:
                failed.add(tid)

    return trace_ids, failed, cancelled - failed


def render_inventory_note(
    trace_ids: list[str],
    failed: set[str],
    shown_trace_id: str,
    cancelled: set[str] | None = None,
) -> str:
    # Explain which earlier traces the default selection hides.
    hidden = [tid for tid in trace_ids if tid != shown_trace_id]
    if not hidden:
        return ""
    hidden_failed = [tid for tid in hidden if tid in failed]
    hidden_cancelled = [tid for tid in hidden if tid in (cancelled or set())]
    note = f"({len(hidden)} more trace(s) in this log"
    if hidden_failed:
        preview = ", ".join(tid[:8] for tid in hidden_failed[:3])
        note = f"{note}, {len(hidden_failed)} with errors: {preview}{'…' if len(hidden_failed) > 3 else ''}"
    if hidden_cancelled:
        note = f"{note}, {len(hidden_cancelled)} cancelled"
    if hidden_failed or hidden_cancelled:
        return note + " — rerun with --all)"
    return note + " — rerun with --all to see them)"


# Atomically prepend an LLM-friendly summary to a closed NDJSON log file.
# Contract: callers must flush and close logging handlers first (project/launcher/main.py does
# this after uvicorn stops). Writes to a sibling temporary file and swaps with os.replace so any
# create/write/flush/replace error leaves the original file intact. Concurrent writers to an
# unclosed file and sudden power loss (no parent-dir fsync) are outside this guarantee.
def prepend_trace_summary(log_file_path: str) -> bool:
    path = Path(log_file_path)
    try:
        st = path.stat()
    except FileNotFoundError:
        return False
    if st.st_size == 0:
        return False

    original_bytes = path.read_bytes()
    # U+0085, U+2028 and U+2029 are legal JSON string data, not NDJSON delimiters.
    original_lines = io.StringIO(original_bytes.decode("utf-8"), newline=None).readlines()

    summary = format_all_traces_for_llm(original_lines)
    if summary.startswith("(no"):
        return False

    # Build header block as comment-style lines (non-JSON, prefixed with #)
    header_lines = [
        "# ==================== TRACE SUMMARY (LLM-friendly) ====================\n",
        "#\n",
        *(f"# {line}\n" for line in summary.split("\n")),
        "#\n",
        "# ==================== RAW NDJSON BELOW ====================\n",
    ]
    header_bytes = "".join(header_lines).encode("utf-8")

    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(tmp_fd, stat.S_IMODE(st.st_mode))
        with os.fdopen(tmp_fd, "wb") as tmp_file:
            tmp_fd = -1
            tmp_file.write(header_bytes)
            tmp_file.write(original_bytes)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_fd != -1:
            with suppress(OSError):
                os.close(tmp_fd)
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise

    return True


# ==================== CLI ====================


def _cli() -> None:
    """CLI entry point: python -m project.core.logging.trace_formatter [file] [--trace ID]."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Transform NDJSON logs into LLM-friendly text tree.",
    )
    parser.add_argument(
        "file",
        nargs="?",
        default=None,
        help="NDJSON log file path (reads stdin if omitted)",
    )
    parser.add_argument(
        "--trace",
        default=None,
        help="Filter by trace_id (auto-detects last HTTP trace if omitted)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Render every HTTP trace in the file instead of only the last one",
    )
    args = parser.parse_args()

    if args.file:
        with open(args.file) as f:
            lines = f.readlines()
    else:
        lines = sys.stdin.readlines()

    # Docker Compose prefixes can hide every JSON line. Explain the input issue explicitly.
    if lines and not any(line.lstrip().startswith("{") for line in lines):
        print(
            f"(no NDJSON found in {len(lines)} input line(s) — every line was skipped. "
            "If this came from `docker compose logs`, re-run it with --no-log-prefix.)"
        )
        return

    if args.all:
        print(format_all_traces_for_llm(lines))
        return

    _, meta = _parse_events(lines, args.trace)
    print(format_trace_for_llm(lines, trace_id=args.trace))

    # Earlier failures should remain discoverable from a green last trace.
    trace_ids, failed, cancelled = trace_inventory(lines)
    note = render_inventory_note(trace_ids, failed, meta.get("trace_id", ""), cancelled)
    if note:
        print()
        print(note)


if __name__ == "__main__":
    _cli()
