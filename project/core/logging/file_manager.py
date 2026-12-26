# FILE: project/core/logging/file_manager.py
# SUMMARY: File-based log management for local development: per-run log paths and retention rotation.

import os
import re
import tempfile
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def create_run_log_path(log_dir: str) -> Path:
    """Create a unique NDJSON log file path for the current application run.

    Format: ``<log_dir>/<ISO-timestamp>_pid<PID>.ndjson``

    The timestamp uses a filesystem-safe format (hyphens instead of colons).
    Sorting files by name yields chronological order.
    """
    dir_path = Path(log_dir)
    dir_path.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    pid = os.getpid()
    filename = f"{timestamp}_{datetime.now(timezone.utc):%f}_pid{pid}_{secrets.token_hex(6)}.ndjson"

    return dir_path / filename


@contextmanager
def own_log(path: Path, max_files: int) -> Iterator[None]:
    # Acquire the lease before the name becomes visible. Hold it across dictConfig,
    # worker restarts and the final atomic summary replacement.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as owner:
        try:
            if os.name == "posix":
                import fcntl

                fcntl.flock(owner, fcntl.LOCK_SH)
            os.link(owner.name, path)
        finally:
            Path(owner.name).unlink(missing_ok=True)
        rotate_log_files(str(path.parent), max_files)
        yield
    rotate_log_files(str(path.parent), max_files)


def rotate_log_files(log_dir: str, max_files: int) -> int:
    """Keep the newest closed Mayak files. Without advisory locks, retain rather than guess."""
    if max_files <= 0 or os.name != "posix":
        return 0
    import fcntl

    managed = re.compile(
        r"\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d(?:_\d{6})?_pid\d+(?:_[a-f0-9]{12})?\.ndjson"
    )
    closed = deleted = 0
    for path in sorted(Path(log_dir).glob("*.ndjson"), reverse=True):
        if not managed.fullmatch(path.name) or path.is_symlink():
            continue
        try:
            with path.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                closed += 1
                if closed > max_files:
                    path.unlink()
                    deleted += 1
        except OSError:
            continue
    return deleted
