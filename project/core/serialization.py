# FILE: project/core/serialization.py
# SUMMARY: High-performance serialization utilities using meteorjson for structured data handling.

import dataclasses
from datetime import date, time
from uuid import UUID
from collections.abc import Callable
from enum import Enum
from typing import Any, Optional, Set


# ==================== CONFIGURATION ====================

REDACT_KEYS = {
    "password",
    "token",
    "secret",
    "authorization",
    "api_key",
    "private_key",
    "credentials",
    "jwt",
    "bearer",
    "cookie",
}

# Exact field names that would otherwise match REDACT_KEYS by substring
# but are non-sensitive metadata (e.g. LLM token counters, not auth tokens).
# These must never be redacted so observability / cost analysis keeps numbers.
REDACT_EXEMPT_KEYS = {
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "prompt_tokens",
    "completion_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "reasoning_tokens",
    "tokens_per_second",
    # The two names below are the span-level accumulators written by
    # logger._emit_request_summary — a different naming scheme from the per-call names emitted
    # by llm.call, so leaving them out of this set reports "total_input_tokens":
    # "***REDACTED***" next to a plain integer "input_tokens" from the same run. Guarded by
    # tests/application/test_serialization.py.
    "total_input_tokens",
    "total_output_tokens",
}

# Performance optimization constants
MAX_COLLECTION_SIZE = 100
MAX_DEPTH = 5
MAX_STRING_LENGTH = 2000

# ==================== UTILITIES ====================


def _redact_key(k: str) -> bool:
    # Normalize key format for consistent checking.
    lk = k.lower().replace("-", "_")
    # Allow explicit exempt names through even if they substring-match
    #                 a sensitive keyword (e.g. `input_tokens` contains `token`).
    if lk in REDACT_EXEMPT_KEYS:
        return False
    # Check if key contains any sensitive keywords.
    return any(s in lk for s in REDACT_KEYS)


def safe_serialize(
    obj: Any,
    _depth: int = 0,
    _seen: Optional[Set[int]] = None,
    scrub: Callable[[str], str] | None = None,
) -> Any:
    if _seen is None:
        _seen = set()

    # Prevent infinite recursion and limit depth
    if _depth > MAX_DEPTH or id(obj) in _seen:
        return "[unavailable]"

    _seen.add(id(obj))

    try:
        # Apply the same redaction to nested dataclass fields.
        if dataclasses.is_dataclass(obj):
            return safe_serialize(
                {f.name: getattr(obj, f.name) for f in dataclasses.fields(obj)},
                _depth + 1,
                _seen,
                scrub,
            )

        # Handle dictionary serialization with redaction and size limits.
        if isinstance(obj, dict):
            out = {}
            items = list(obj.items())[:MAX_COLLECTION_SIZE]  # Limit collection size
            for k, v in items:
                if isinstance(k, str) and _redact_key(k):
                    out[k] = "***REDACTED***"
                else:
                    out[k] = safe_serialize(v, _depth + 1, _seen, scrub)
            return out

        # Handle iterable serialization with size limits.
        if isinstance(obj, (list, tuple, set)):
            limited_obj = list(obj)[:MAX_COLLECTION_SIZE]  # Limit collection size
            return [safe_serialize(x, _depth + 1, _seen, scrub) for x in limited_obj]

        # Handle enum serialization.
        if isinstance(obj, Enum):
            return safe_serialize(obj.value, _depth + 1, _seen, scrub)

        # Handle string truncation for large payloads.
        if isinstance(obj, str):
            if scrub:
                obj = scrub(obj)
            if len(obj) > MAX_STRING_LENGTH:
                return obj[:MAX_STRING_LENGTH] + "... [TRUNCATED]"
            return obj

        # Handle primitive types that meteorjson can serialize directly.
        if obj is None or isinstance(obj, (bool, int, float, date, time, UUID)):
            return obj

        return "[unavailable]"
    except (TypeError, ValueError, RecursionError):
        return "[unavailable]"
    finally:
        _seen.discard(id(obj))
