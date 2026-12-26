# FILE: tests/application/test_trace_formatter_summary.py
# SUMMARY: The trace renderer must tell the truth about logs written before the outcome field existed.
#
# When request.summary switched from a boolean `success` to `outcome`, the renderer defaulted a
# missing `outcome` to OK. Every archived failure then rendered as OK — the same lie the new field
# was introduced to remove, moved from the writer into the reader. Archived logs are precisely what
# an agent opens when investigating something that already went wrong.

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from project.core.logging.trace_formatter import format_trace_for_llm, prepend_trace_summary


def _trace(summary: dict[str, object]) -> list[str]:
    def event(event_id: str, **extra: object) -> str:
        payload: dict[str, object] = {
            "seq": 1,
            "ts": "2026-08-01T00:00:00+00:00",
            "level": "INFO",
            "logger": "test",
            "msg": "m",
            "trace_id": "t1",
            "event_id": event_id,
            "span_id": "s1",
            "name": "http_request",
            "span_name": "http_request",
        }
        payload.update(extra)
        return json.dumps(payload) + "\n"

    return [
        event("span.start", parent_span_id=None),
        event("span.finish", parent_span_id=None, duration_ms=5.0),
        event("request.summary", data=summary),
    ]


def _summary_line(summary: dict[str, object]) -> str:
    rendered = format_trace_for_llm(_trace(summary))
    lines = [line for line in rendered.splitlines() if "request.summary" in line]
    assert lines, f"no summary line rendered from {summary}"
    return lines[-1]


# The regression this file exists for.
@pytest.mark.unit
def test_legacy_failure_is_not_rendered_as_ok() -> None:
    line = _summary_line({"success": False, "error_count": 1, "child_span_count": 2})

    assert "OK" not in line
    assert "FAILED" in line


# The other half of the old format must keep its meaning.
@pytest.mark.unit
def test_legacy_success_still_reads_as_ok() -> None:
    assert "OK" in _summary_line({"success": True, "error_count": 0, "child_span_count": 2})


@pytest.mark.unit
def test_current_outcome_is_rendered_with_its_status() -> None:
    line = _summary_line(
        {"outcome": "server_error", "status_code": 502, "error_count": 0, "child_span_count": 1}
    )

    assert "SERVER_ERROR 502" in line


@pytest.mark.unit
def test_payload_with_neither_field_is_unknown_not_ok() -> None:
    line = _summary_line({"error_count": 0, "child_span_count": 0})

    assert "UNKNOWN" in line
    assert "OK" not in line


def _raw_ndjson_with_unicode_and_crlf() -> bytes:
    lines = _trace({"outcome": "ok", "status_code": 200, "error_count": 0, "child_span_count": 0})
    # Include Unicode, CRLF, LF, and omit the final trailing newline.
    first = lines[0].replace('"m"', '"привет 🚀"').replace("\n", "\r\n")
    second = lines[1]
    third = lines[2].rstrip("\n")
    return (first + second + third).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestPrependTraceSummarySafety:
    @pytest.mark.unit
    @pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
    def test_unicode_in_message_preserves_failure_in_summary(
        self, tmp_path: Path, separator: str
    ) -> None:
        path = tmp_path / "failure.ndjson"
        rows = _trace({"outcome": "server_error", "status_code": 502})
        raw = "".join(rows).replace('"m"', f'"first{separator}last"').encode()
        path.write_bytes(raw)
        assert prepend_trace_summary(str(path))
        written = path.read_bytes()
        assert written.endswith(raw) and b"502" in written[: -len(raw)]

    @pytest.mark.unit
    def test_success_preserves_raw_suffix_bytes_and_permissions(self, tmp_path: Path) -> None:
        log_file = tmp_path / "run.ndjson"
        original = _raw_ndjson_with_unicode_and_crlf()
        log_file.write_bytes(original)
        log_file.chmod(0o600)

        assert prepend_trace_summary(str(log_file)) is True

        written = log_file.read_bytes()
        marker = b"# ==================== RAW NDJSON BELOW ====================\n"
        assert marker in written
        prefix, raw_suffix = written.split(marker, 1)
        assert b"TRACE SUMMARY" in prefix
        assert raw_suffix == original
        assert stat.S_IMODE(log_file.stat().st_mode) == 0o600
        assert [p.name for p in tmp_path.iterdir()] == ["run.ndjson"]

    @pytest.mark.unit
    @pytest.mark.parametrize("content", [None, b"", b'{"event_id":"system.boot"}\n'])
    def test_missing_empty_and_unformattable_logs_return_false(
        self, tmp_path: Path, content: bytes | None
    ) -> None:
        log_file = tmp_path / "run.ndjson"
        if content is not None:
            log_file.write_bytes(content)

        assert prepend_trace_summary(str(log_file)) is False
        if content is not None:
            assert log_file.read_bytes() == content

    @pytest.mark.unit
    def test_rlimit_fsize_partial_write_in_subprocess_keeps_original_intact(
        self, tmp_path: Path
    ) -> None:
        log_file = tmp_path / "run.ndjson"
        original = _raw_ndjson_with_unicode_and_crlf()
        log_file.write_bytes(original)
        before_hash = _sha256(original)

        script = (
            "import resource, signal, sys\n"
            "from project.core.logging.trace_formatter import prepend_trace_summary\n"
            "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
            "soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)\n"
            "resource.setrlimit(resource.RLIMIT_FSIZE, (16, hard))\n"
            "try:\n"
            "    prepend_trace_summary(sys.argv[1])\n"
            "except OSError as exc:\n"
            "    print(f'ERRNO={exc.errno}')\n"
            "    sys.exit(0)\n"
            "finally:\n"
            "    resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))\n"
            "sys.exit(1)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", script, str(log_file)],
            capture_output=True,
            text=True,
            check=False,
        )

        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "ERRNO=27" in proc.stdout
        after = log_file.read_bytes()
        assert len(after) == len(original)
        assert _sha256(after) == before_hash
        assert [p.name for p in tmp_path.iterdir()] == ["run.ndjson"]

        # Positive retry after failure succeeds cleanly.
        assert prepend_trace_summary(str(log_file)) is True
        assert log_file.read_bytes().endswith(original)

    @pytest.mark.unit
    def test_first_write_and_replace_failures_preserve_original_and_clean_temp(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import project.core.logging.trace_formatter as mod

        log_file = tmp_path / "run.ndjson"
        original = _raw_ndjson_with_unicode_and_crlf()
        log_file.write_bytes(original)
        before_hash = _sha256(original)

        # 1. Fail on first write via os.fdopen wrapper (or built-in open in legacy code).
        real_fdopen = os.fdopen

        class _FailingWriter:
            def __init__(self, wrapped: object) -> None:
                self._wrapped = wrapped

            def __enter__(self) -> "_FailingWriter":
                return self

            def __exit__(self, *args: object) -> None:
                getattr(self._wrapped, "close")()

            def write(self, _data: bytes) -> int:
                raise OSError(28, "No space left on device")

        monkeypatch.setattr(
            os,
            "fdopen",
            lambda fd, mode="r", *a, **kw: _FailingWriter(real_fdopen(fd, mode, *a, **kw)),
        )
        with pytest.raises(OSError, match="No space left on device"):
            prepend_trace_summary(str(log_file))
        monkeypatch.undo()

        assert _sha256(log_file.read_bytes()) == before_hash
        assert [p.name for p in tmp_path.iterdir()] == ["run.ndjson"]

        # 2. Fail on final atomic replace.
        def _fail_replace(_src: object, _dst: object) -> None:
            raise OSError(18, "Invalid cross-device link")

        monkeypatch.setattr(mod.os, "replace", _fail_replace)
        with pytest.raises(OSError, match="Invalid cross-device link"):
            prepend_trace_summary(str(log_file))
        monkeypatch.undo()

        assert _sha256(log_file.read_bytes()) == before_hash
        assert [p.name for p in tmp_path.iterdir()] == ["run.ndjson"]
        assert prepend_trace_summary(str(log_file)) is True


def test_bad_event_does_not_hide_good_trace(tmp_path: Path) -> None:
    path = tmp_path / "trace.ndjson"
    bad = '{"trace_id":"t1","event_id":null}\n'
    original = (bad + "".join(_trace({"outcome": "ok"})) + bad).encode()
    path.write_bytes(original)
    assert prepend_trace_summary(str(path))
    assert path.read_bytes().endswith(original)
