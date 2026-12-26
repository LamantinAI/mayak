# FILE: tests/application/test_logging_redaction.py
# SUMMARY: Unit tests for safe logging summary helpers.

from pathlib import Path
import pytest

from project.core.logging.redaction import (
    redact_traceback,
    summarize_chat_messages,
    summarize_mapping,
    summarize_payload,
    summarize_text,
)


class TestLoggingRedaction:
    @pytest.mark.unit
    def test_summarize_text_uses_structure_only(self) -> None:
        value = "  hello\nworld  "

        summary = summarize_text(value)

        assert summary["length"] == len(value)
        assert summary["line_count"] == 2
        assert summary["has_leading_whitespace"] is True
        assert summary["has_trailing_whitespace"] is True
        assert "hello" not in str(summary)

    @pytest.mark.unit
    def test_summarize_mapping_hides_values(self) -> None:
        summary = summarize_mapping({"token": "secret", "region": "eu"})

        assert summary == {"key_count": 2, "keys": ["region", "token"]}

    @pytest.mark.unit
    def test_summarize_chat_messages_hides_content(self) -> None:
        summary = summarize_chat_messages(
            [
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "world!"},
            ]
        )

        assert summary["message_count"] == 2
        assert summary["roles"] == ["user", "assistant"]
        assert summary["content_lengths"] == [5, 6]
        assert "hello" not in str(summary)
        assert "world!" not in str(summary)

    @pytest.mark.unit
    def test_summarize_payload_hides_nested_tool_values(self) -> None:
        summary = summarize_payload({"query": "show me users", "limit": 10})

        assert summary == {
            "value_type": "mapping",
            "key_count": 2,
            "keys": ["limit", "query"],
        }


class TestRedactTraceback:
    @pytest.mark.unit
    def test_scrubs_connection_string(self) -> None:
        tb = 'File "db.py", line 5\n  url = "postgresql://user:s3cret@db.host:5432/mydb"\n'  # allow-secret: fixture for the scrubber
        result = redact_traceback(tb)
        assert "s3cret" not in result
        assert "***REDACTED***" in result

    @pytest.mark.unit
    def test_scrubs_bearer_token(self) -> None:
        tb = 'headers = {"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.test"}\n'
        result = redact_traceback(tb)
        assert "eyJhbGciOi" not in result

    @pytest.mark.unit
    def test_scrubs_openai_api_key(self) -> None:
        tb = '  api_key = "sk-1234567890abcdefghijklmnop"\n'  # allow-secret: fixture for the scrubber
        result = redact_traceback(tb)
        assert "sk-1234567890" not in result

    @pytest.mark.unit
    def test_scrubs_key_value_assignment(self) -> None:
        tb = '  password = "hunter2"\n'
        result = redact_traceback(tb)
        assert "hunter2" not in result

    @pytest.mark.unit
    def test_preserves_normal_traceback(self) -> None:
        tb = 'File "app.py", line 10, in process\n    return data["key"]\nKeyError: "key"\n'
        result = redact_traceback(tb)
        assert result == tb


def test_handler_outputs_and_failed_write_keep_secrets_private(tmp_path: Path) -> None:
    import subprocess
    import sys

    log = tmp_path / "out.ndjson"
    script = """
import logging,sys
from unittest.mock import patch
from project.core.logging import setup_logging,get_logger
setup_logging(log_file_path=sys.argv[1])
logger=get_logger("project.probe")
from project.core.logging.context import set_trace_id
set_trace_id("probe-0123456789")
cycle={"password":"MARKER"}
cycle["recursive"]=cycle
try:
    with logger.span("probe"):
        raise ValueError("password=MARKER")
except ValueError:
    pass
logger.log_llm_call("test",duration_ms=1,success=False,error="Bearer MARKER012345678901234567890",nested=cycle)
handler=next(h for h in logging.root.handlers if isinstance(h,logging.FileHandler))
with patch.object(handler.stream,"write",side_effect=OSError("disk")):
    logging.warning("password=%s","MARKER")
logger.log_llm_call("test",duration_ms=2,user_message="PRIVATE"+"x"*2600+"TAIL")
"""
    run = subprocess.run(
        [sys.executable, "-c", script, str(log)], capture_output=True, check=True, text=True
    )
    file = log.read_text()
    assert "MARKER" not in file + run.stdout + run.stderr
    assert "ValueError" in file and "trace_id" in run.stdout and "llm.call" in run.stdout
    assert "PRIVATE" not in run.stdout and "TAIL" in file
    assert run.stderr.strip()


def test_error_enum_and_broken_diagnostic_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    import logging
    from enum import Enum
    from io import StringIO
    from uuid import uuid4

    from project.core.logging.config import Console
    from project.core.logging.redaction import redact_secrets
    from project.core.serialization import safe_serialize

    class Reason(Enum):
        INVALID = "password=MARKER"

    key = uuid4()
    data = safe_serialize({"id": key, "reason": Reason.INVALID}, scrub=redact_secrets)
    assert data["id"] == key and "MARKER" not in data["reason"]
    broken = StringIO()
    broken.close()
    monkeypatch.setattr("sys.stderr", broken)
    Console(broken).emit(logging.makeLogRecord({"msg": "failure"}))


def test_last_resort_diagnostics_omit_exception_payload(capsys: pytest.CaptureFixture[str]) -> None:
    from unittest.mock import Mock, patch
    from project.core.lifecycle import _safe_lifecycle_event
    from project.launcher import main as launcher

    failing = Mock()
    failing.log_system_event.side_effect = RuntimeError("password=MARKER")
    _safe_lifecycle_event(failing, "shutdown", "lifecycle")
    with (
        patch.object(launcher, "main", side_effect=ValueError("password=MARKER")),
        patch.object(launcher, "get_logger", side_effect=RuntimeError("logging failed")),
        pytest.raises(SystemExit) as stopped,
    ):
        launcher.run_application()
    err = capsys.readouterr().err
    assert stopped.value.code == 1
    assert "shutdown" in err and "Application Error" in err
    assert "MARKER" not in err
