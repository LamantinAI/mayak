# FILE: project/core/logging/trace_tree.py
# SUMMARY: Parses NDJSON trace events into the SpanNode/LeafEvent tree trace_formatter.py renders.
#
# trace_formatter re-exports its former parser symbols for existing callers.

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator


# ==================== DATA STRUCTURES ====================


@dataclass
class SpanNode:
    span_id: str
    name: str
    duration_ms: float | None = None
    parent_span_id: str | None = None
    output: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    error_site: str | None = None
    # The span.error arrived at WARNING because something not an Exception cut it short —
    # a cancellation — never because it was a routine domain rejection. See client_rejection.
    interrupted: bool = False
    # WARNING also represents interruption. Old logs have no explicit rejection marker.
    client_rejection: bool = False
    # The span's own `span.start.data.input_params`, captured only for spans named
    # `agent.tool.<name>` — see _TOOL_SPAN_PREFIX below. Empty for every other span; nothing else
    # in this renderer reads it.
    input_params: dict[str, Any] = field(default_factory=dict)
    seq: int = 0
    order: int = 0
    completed: bool = False
    meta: dict[str, str] = field(default_factory=dict)
    summary: dict[str, Any] | None = None
    children: list[SpanNode | LeafEvent] = field(default_factory=list)


# A non-span event (llm.call, metric, api.call) attached to a parent span.
@dataclass
class LeafEvent:
    span_id: str
    summary: str
    seq: int = 0
    order: int = 0
    is_failure: bool = False


_VENDOR_MARKERS = ("site-packages", "/.venv/", "<frozen ")

# Only tool spans expose selected inputs in the compact tree. DB spans show an outcome;
# HTTP and DB inputs can contain large query mappings or parameter lists.
_TOOL_SPAN_PREFIX = "agent.tool."

_LEAF_MARKS = {"critical.": "✗✗", "client_error.": "⚠", "error.": "✗"}


# traceback_text: Value of the span.error event's exc_traceback field.
# Returns "path/to/file.py:LINE in func", or None when there is no own frame.
def _last_own_frame(traceback_text: str | None) -> str | None:
    # A trace points to the deepest frame in the service to keep the location actionable.
    if not traceback_text:
        return None

    site: str | None = None
    for raw in traceback_text.splitlines():
        line = raw.strip()
        if not line.startswith('File "'):
            continue
        if any(marker in line for marker in _VENDOR_MARKERS):
            continue
        try:
            path = line.split('"')[1]
            rest = line.split(", line ", 1)[1]
            number, _, func = rest.partition(", in ")
        except IndexError:
            continue
        # Absolute paths make the line unusable as a grep target on another
        # machine; keep the repository-relative tail.
        if "/project/" in path:
            path = "project/" + path.split("/project/", 1)[1]
        site = f"{path}:{number.strip()}" + (f" in {func.strip()}" if func else "")
    return site


# ==================== PARSING ====================


# Each line parsed once, for every reader: an event is a JSON object with a non-empty string
# trace_id; blank, broken and trace-less lines are skipped.
def _trace_events(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if (
            isinstance(ev, dict)
            and isinstance(ev.get("trace_id"), str)
            and ev["trace_id"]
            and isinstance(ev.get("event_id", ""), str)
            and all(
                ev.get(key) is None or isinstance(ev[key], str)
                for key in ("span_id", "parent_span_id", "span_name")
            )
        ):
            yield ev


# Returns (filtered_events, trace_meta) where trace_meta has header info.
def _parse_events(
    lines: Iterable[str],
    trace_id: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    all_events: list[dict[str, Any]] = []
    auto_trace_id: str | None = trace_id

    for ev in _trace_events(lines):
        tid = ev["trace_id"]
        # Auto-detect: track the last trace that has an http_request span.start
        if trace_id is None:
            eid = ev.get("event_id", "")
            if eid == "span.start" and ev.get("span_name") == "http_request":
                auto_trace_id = tid

        all_events.append(ev)

    if auto_trace_id is None and all_events:
        # Fallback: use the last trace_id seen
        auto_trace_id = all_events[-1].get("trace_id")

    if trace_id is not None:
        trace_ids = list(dict.fromkeys(ev["trace_id"] for ev in all_events))
        if trace_id not in trace_ids:
            matches = [candidate for candidate in trace_ids if candidate.startswith(trace_id)]
            if len(matches) == 1:
                auto_trace_id = matches[0]
            elif matches:
                candidates = ", ".join(
                    candidate[: max(8, len(trace_id) + 1)] for candidate in matches
                )
                return [], {
                    "selection_error": f"{len(matches)} traces start with {trace_id}: "
                    f"{candidates} — give more characters"
                }
            else:
                return [], {
                    "selection_error": f"no trace {trace_id} in this log ({len(trace_ids)} traces)"
                }

    # Filter to target trace
    filtered = [ev for ev in all_events if ev.get("trace_id") == auto_trace_id]
    return filtered, _trace_meta(auto_trace_id or "", filtered)


def _extract_start_meta(ev: dict[str, Any]) -> dict[str, str]:
    data = ev.get("data", {}) if isinstance(ev.get("data"), dict) else {}
    params = data.get("input_params", {}) if isinstance(data.get("input_params"), dict) else {}
    return {
        "session_id": str(ev.get("session_id") or ""),
        "user_id": str(ev.get("user_id") or ""),
        "method": str(data.get("method") or params.get("method") or ""),
        "path": str(data.get("path") or params.get("path") or ""),
    }


# The header facts of one trace's events — one place for the single and the all-traces view.
def _trace_meta(trace_id: str, filtered: list[dict[str, Any]]) -> dict[str, Any]:
    # The first start event has the request metadata. Its lifecycle parent has no trace ID.
    meta: dict[str, Any] = {"trace_id": trace_id}
    for ev in filtered:
        if ev.get("event_id") == "span.start":
            meta.update(_extract_start_meta(ev))
            break
    return meta


# ==================== TREE BUILDING ====================


def _resolve_root_id(
    span_id: str,
    parent_of: dict[str, str | None],
    root_ids: set[str],
) -> str | None:
    curr: str | None = span_id
    visited: set[str] = set()
    while curr is not None and curr not in visited:
        if curr in root_ids:
            return curr
        visited.add(curr)
        if curr not in parent_of:
            return None
        curr = parent_of[curr]
    return None


def _match_summary_root(
    ev: dict[str, Any],
    root_by_id: dict[str, SpanNode],
    parent_of: dict[str, str | None],
    root_ids: set[str],
    roots: list[SpanNode],
) -> SpanNode | None:
    sdata = ev.get("data", {}) if isinstance(ev.get("data"), dict) else {}
    raw_root_id = sdata.get("root_span_id")
    raw_span_id = ev.get("span_id")
    has_span_id = raw_span_id is not None and raw_span_id != ""
    resolved_span_root = (
        _resolve_root_id(raw_span_id, parent_of, root_ids)
        if isinstance(raw_span_id, str) and raw_span_id
        else None
    )
    if raw_root_id is not None:
        if not isinstance(raw_root_id, str) or raw_root_id not in root_by_id:
            return None
        # Reject only a proven conflict where span_id belongs to another span tree; an unknown
        # child span_id (e.g. a filtered DEBUG span) does not contradict a recognized root.
        if resolved_span_root is not None and resolved_span_root != raw_root_id:
            return None
        return root_by_id[raw_root_id]
    if has_span_id:
        return root_by_id[resolved_span_root] if resolved_span_root is not None else None
    return roots[0] if len(roots) == 1 else None


def _build_trace_forest(
    events: list[dict[str, Any]],
) -> tuple[list[SpanNode], list[dict[str, Any]], list[LeafEvent]]:
    spans: dict[str, SpanNode] = {}
    parent_of: dict[str, str | None] = {}
    leaves: list[LeafEvent] = []
    summaries: list[dict[str, Any]] = []

    def _span(sid: str, name: str, order: int) -> SpanNode:
        node = spans.get(sid)
        if node is None:
            node = SpanNode(span_id=sid, name=name or "?", order=order)
            spans[sid] = node
        return node

    for idx, ev in enumerate(events):
        eid = ev.get("event_id", "")
        data = ev.get("data", {}) if isinstance(ev.get("data"), dict) else {}
        seq = ev.get("seq", 0)
        sid = ev.get("span_id", "")

        if eid in ("span.start", "span.finish", "span.error") and isinstance(sid, str) and sid:
            parent = ev.get("parent_span_id")
            if sid not in parent_of or isinstance(parent, str):
                parent_of[sid] = parent if isinstance(parent, str) else None

        if eid == "span.start":
            sname = ev.get("span_name", "")
            if sname == "http_request" or sname.startswith(_TOOL_SPAN_PREFIX):
                node = _span(sid, sname, idx)
                node.parent_span_id = ev.get("parent_span_id")
                node.seq = seq
                if sname.startswith(_TOOL_SPAN_PREFIX) and isinstance(
                    data.get("input_params"), dict
                ):
                    node.input_params = data["input_params"]
                if sname == "http_request":
                    node.meta = _extract_start_meta(ev)

        elif eid in ("span.finish", "span.error"):
            node = _span(sid, ev.get("span_name", "?"), idx)
            node.duration_ms = ev.get("duration_ms")
            node.parent_span_id = ev.get("parent_span_id")
            node.seq = seq
            node.completed = True
            if eid == "span.finish":
                node.output = data.get("output", {}) if isinstance(data.get("output"), dict) else {}
            else:
                node.client_rejection = bool(data.get("client_rejection", False))
                node.error = (
                    data.get("error_message") or data.get("exception_type", "error")
                    if node.client_rejection
                    else data.get("exception_type", data.get("error_message", "error"))
                )
                node.error_site = _last_own_frame(ev.get("exc_traceback"))
                node.interrupted = ev.get("level") == "WARNING" and not node.client_rejection

        elif eid == "request.summary":
            summaries.append(ev)

        elif eid == "llm.call":
            model = data.get("model", "?")
            dur = ev.get("duration_ms", data.get("duration_ms"))
            ok = data.get("success", True)
            truncated = bool(ok) and data.get("finish_reason") == "length"
            mark = "✗" if not ok else ("⚠" if truncated else "✓")
            dur_str = f"({dur}ms) " if dur is not None else ""
            reason_str = " finish_reason=length" if truncated else ""
            leaves.append(
                LeafEvent(
                    span_id=sid,
                    summary=f"llm.call {model} {dur_str}{mark}{reason_str}",
                    seq=seq,
                    order=idx,
                )
            )

        elif eid.startswith(("critical.", "error.", "client_error.")):
            failure = data.get("failure_type") or data.get("error_type") or eid
            exception_type = data.get("exception_type", "")
            detail = (
                data.get("exception_message") or data.get("rejection") or data.get("message") or ""
            )
            failed_fields = data.get("validation_errors")
            if isinstance(failed_fields, list) and failed_fields:
                named = ", ".join(
                    f"{item.get('field')} ({item.get('type')})"
                    for item in failed_fields
                    if isinstance(item, dict)
                )
                detail = f"{detail}: {named}" if detail else named
            mark = next(m for prefix, m in _LEAF_MARKS.items() if eid.startswith(prefix))
            head = f"{mark} {failure}" + (f" [{exception_type}]" if exception_type else "")
            leaves.append(
                LeafEvent(
                    span_id=sid,
                    summary=f"{head}: {detail}" if detail else head,
                    seq=seq,
                    order=idx,
                    is_failure=eid.startswith(("critical.", "error.")),
                )
            )

        elif eid.startswith("metric."):
            name = data.get("metric_name", eid)
            leaves.append(
                LeafEvent(
                    span_id=sid,
                    summary=f"metric {name}={data.get('value', '?')}{data.get('unit', '')}",
                    seq=seq,
                    order=idx,
                )
            )

        elif eid.startswith("api.call."):
            eid_tail = eid[len("api.call.") :]
            method = eid_tail.split(".")[0] if eid_tail else data.get("method", "?")
            endpoint = data.get("endpoint", "")
            service = endpoint.rsplit("/", 1)[-1] if "/" in endpoint else endpoint
            dur = ev.get("duration_ms", data.get("duration_ms"))
            dur_str = f"({dur}ms) " if dur is not None else ""
            leaves.append(
                LeafEvent(
                    span_id=sid,
                    summary=f"api.call {method} {service} {dur_str}→ {data.get('status_code', '?')}",
                    seq=seq,
                    order=idx,
                )
            )

    leaf_by_span: dict[str, list[LeafEvent]] = defaultdict(list)
    for leaf in leaves:
        leaf_by_span[leaf.span_id].append(leaf)

    roots: list[SpanNode] = []
    visible = set(spans)
    for node in spans.values():
        if node.span_id in leaf_by_span:
            node.children.extend(leaf_by_span[node.span_id])
        # A filtered or unfinished intermediate span can still establish ancestry.
        parent = parent_of.get(node.span_id)
        ancestor = _resolve_root_id(parent, parent_of, visible) if parent else None
        if ancestor is None or ancestor == node.span_id:
            roots.append(node)
        else:
            spans[ancestor].children.append(node)

    # Order HTTP/root spans by first appearance (span.start order) regardless of completion order.
    roots.sort(key=lambda n: n.order)

    orphans = [leaf for leaf in leaves if leaf.span_id not in spans]
    unbound_leaves: list[LeafEvent] = []
    if orphans:
        if len(roots) == 1:
            roots[0].children.extend(orphans)
        else:
            unbound_leaves = orphans

    for node in spans.values():
        node.children.sort(key=lambda c: (c.seq, c.order))

    # Attach each request.summary after verifying root/span consistency; keep first consistent one.
    root_by_id = {root.span_id: root for root in roots if root.span_id}
    root_ids = set(root_by_id)
    unbound_summaries: list[dict[str, Any]] = []
    for ev in summaries:
        target_root = _match_summary_root(ev, root_by_id, parent_of, root_ids, roots)
        if target_root is not None and target_root.summary is None:
            target_root.summary = ev
        else:
            unbound_summaries.append(ev)

    return roots, unbound_summaries, unbound_leaves


def _build_tree(
    events: list[dict[str, Any]],
) -> tuple[list[SpanNode], dict[str, Any] | None]:
    roots, unbound_summaries, _ = _build_trace_forest(events)
    summary = next((r.summary for r in roots if r.summary is not None), None)
    if summary is None and unbound_summaries:
        summary = unbound_summaries[-1]
    return roots, summary
