#!/usr/bin/env python3
# FILE: run_mutations.py
# Break the reference vertical one defect at a time and record which test suite, and which test, notices.
# This is the template's measuring stick for its own tests, not a gate. A catalogue in
# docs/mutations/ names each defect as an exact text replacement in the code plus the test expected
# to catch it; this script applies one, runs every tier, restores the file, and moves on. The
# numbers that matter are per defect — caught by the fast tier, caught only by the Docker tier, or
# missed — because a change to the tests is judged by what it gains and loses against the recorded
# baseline, not by a total. The catalogue belongs to the reference vertical: a project that removes
# the vertical removes the catalogue with it.
#
#   uv run python scripts/run_mutations.py                 # all defects, all tiers, compare to baseline
#   uv run python scripts/run_mutations.py --only ID ...   # a subset
#   uv run python scripts/run_mutations.py --record        # also write the result as the new baseline
#
# A full run of the reference catalogue took 25-30 minutes on a laptop (about 50 s per defect: the
# fast tier ~22 s, the Docker tier ~26 s with a warm image cache). Reports land in logs/mutations/.

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

# Repository root, derived from this file's location in scripts/.
ROOT_DIR = Path(__file__).resolve().parent.parent

# The reference vertical's defect catalogue.
DEFAULT_CATALOGUE = ROOT_DIR / "docs" / "mutations" / "reference_task.json"

# Where each run's full report is written; logs/ is ignored by git.
REPORT_DIR = ROOT_DIR / "logs" / "mutations"

# Suffix of the copy a mutated file is restored from if the run dies before its `finally`.
BACKUP_SUFFIX = ".mutation-backup"

# Sidecar metadata proving ownership, expected hashes, mode, and Git state before any restore.
META_SUFFIX = ".mutation-backup.meta.json"
_CHECK_PREFIX = ".mutation-check-"
_RESTORE_PREFIX = ".mutation-restore-"
_META_VERSION = 1

# Ceiling for one tier on one defect; a hang proves nothing either way, so it is inconclusive.
TIER_TIMEOUT_SECONDS = 900

# A pytest summary line naming a failed or errored test. FAILED is a test body that failed —
# the one outcome that is a catch. ERROR is a fixture, a teardown or a module that would not
# import, which a Docker daemon that is down produces as readily as a defect does.
# The Docker tier prints through Compose, which prefixes each line with `tests-1  | ` and
# colours it, so the prefix and the escape codes are both allowed before FAILED/ERROR.
_FAILED_LINE = re.compile(r"^(?:\S+\s+\|\s+)?(FAILED|ERROR) (\S+?)(?: - (.*))?$", re.M)

# Terminal colour sequences Compose adds to its output.
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# Every tier runs without tests/template. The extraction tests there hold the vertical's files to
# the digests the template ships, and every defect changes a file, so each would count as caught by
# a checksum instead of by a test of what the code does: on 2026-09-24 the manifest test turned up
# in every catch of a run. The template's own tests measure its tools, not the vertical.
# `--deselect`, not `--ignore`: it drops the collected tests by node id whether a tier collects
# from pytest.ini's testpaths, as run_all_tests.py does, or is handed the path itself.
_WITHOUT_TEMPLATE_TESTS = "--deselect=tests/template/"


class MutationConflictError(RuntimeError):
    """Raised when restoring or mutating a target file could overwrite developer edits."""


# What one tier did with one version of the code.
@dataclass
class TierResult:
    # "green"; "red" when test bodies failed and nothing errored; "inconclusive" when anything
    # errored or nothing was named; "timeout".
    state: str

    # Wall-clock duration of the tier.
    seconds: int

    # Test ids pytest reported as FAILED, in report order.
    failed: list[str] = field(default_factory=list)

    # The reason printed next to the first failed test, or the output tail when none was named.
    first_error: str = ""

    # Test ids pytest reported as ERROR, in report order.
    errored: list[str] = field(default_factory=list)


# Pull the failed and errored test ids and the first reason out of a tier's output.
# output: Combined stdout and stderr of the tier.
# Returns: Unique FAILED ids and unique ERROR ids, each in report order, and the first reason.
def parse_failed_tests(output: str) -> tuple[list[str], list[str], str]:
    clean = _ANSI.sub("", output)
    failed: list[str] = []
    errored: list[str] = []
    first_error = ""
    for match in _FAILED_LINE.finditer(clean):
        named = failed if match.group(1) == "FAILED" else errored
        if match.group(2) not in named:
            named.append(match.group(2))
        if not first_error and match.group(3):
            first_error = match.group(3).strip()[:240]
    return failed, errored, first_error


# Run one tier's command from the repository root and classify the outcome.
# command: The tier's argv, e.g. ["make", "test"].
# Returns: Its state, duration and the tests it named.
# A tier that fails with no FAILED test is inconclusive, with the output tail as the reason. That
# is how a coverage floor, a collection error, a database that never started or a Docker daemon
# that is down shows up; counting it red credited the defect with a catch no test made. So is one
# where anything ERRORed beside a FAILED: a database gone mid-run fails a body and errors a
# fixture at once (GPT-6 Sol, 2026-09-28). No catch of the catalogue's 2026-09-28 run had an ERROR.
def run_tier(command: Sequence[str]) -> TierResult:
    started = time.monotonic()
    try:
        # A wide terminal, because pytest drops the failure reason from a summary
        # line that does not fit its width, and a test id alone cannot tell a catch for the
        # right reason from a crash elsewhere.
        done = subprocess.run(
            list(command),
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            timeout=TIER_TIMEOUT_SECONDS,
            env=os.environ
            | {
                "COLUMNS": "300",
                "PYTEST_ADDOPTS": f"{os.environ.get('PYTEST_ADDOPTS', '')} "
                f"{_WITHOUT_TEMPLATE_TESTS}".strip(),
            },
        )
    except subprocess.TimeoutExpired:
        return TierResult("timeout", TIER_TIMEOUT_SECONDS)
    except OSError as exc:
        return TierResult("inconclusive", int(time.monotonic() - started), first_error=str(exc))
    seconds = int(time.monotonic() - started)
    output = done.stdout + done.stderr
    if done.returncode == 0:
        return TierResult("green", seconds)
    failed, errored, first_error = parse_failed_tests(output)
    if not first_error:
        first_error = " ".join(_ANSI.sub("", output)[-400:].split())
    state = "red" if failed and not errored else "inconclusive"
    return TierResult(state, seconds, failed, first_error, errored)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_hex64(value: object) -> bool:
    return (
        isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    )


def _is_regular_file(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _artifact_paths(target: Path) -> tuple[Path, Path]:
    return (
        target.with_name(target.name + BACKUP_SUFFIX),
        target.with_name(target.name + META_SUFFIX),
    )


def _temp_path(target: Path, prefix: str) -> Path:
    return target.with_name(f"{target.name}{prefix}{os.getpid()}-{uuid.uuid4().hex[:8]}")


def _stray_temp_files(target: Path) -> list[Path]:
    if not target.parent.is_dir():
        return []
    prefixes = (target.name + _CHECK_PREFIX, target.name + _RESTORE_PREFIX)
    return sorted(p for p in target.parent.iterdir() if p.name.startswith(prefixes))


def _write_exclusive(path: Path, data: bytes, mode: int) -> None:
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
    except Exception:
        with contextlib.suppress(OSError):
            path.unlink()
        raise
    os.chmod(path, mode)


def _git_output(args: Sequence[str]) -> str | None:
    done = subprocess.run(
        ["git", *args],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def _git_head() -> str | None:
    return _git_output(["rev-parse", "HEAD"])


def _git_index_blob(relative: str) -> str | None:
    return _git_output(["rev-parse", f":{relative}"])


def _read_metadata(meta_path: Path, relative: str) -> tuple[dict[str, Any] | None, str | None]:
    if not _is_regular_file(meta_path):
        return None, "mutation metadata is missing or not a regular file"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"mutation metadata is unreadable ({exc})"
    if not isinstance(meta, dict):
        return None, "mutation metadata must be a JSON object"
    if type(meta.get("version")) is not int or meta["version"] != _META_VERSION:
        return None, f"unsupported mutation metadata version: {meta.get('version')!r}"
    if meta.get("relative_path") != relative:
        return None, "mutation metadata relative_path does not match target"
    if not isinstance(meta.get("mutation_id"), str) or not meta["mutation_id"]:
        return None, "mutation metadata missing mutation_id"
    if not isinstance(meta.get("base_head"), str) or not meta["base_head"]:
        return None, "mutation metadata missing base_head"
    if not isinstance(meta.get("index_blob"), str) or not meta["index_blob"]:
        return None, "mutation metadata missing index_blob"
    if not _is_hex64(meta.get("original_sha256")) or not _is_hex64(meta.get("mutated_sha256")):
        return None, "mutation metadata has invalid SHA-256 digests"
    mode = meta.get("original_mode")
    if type(mode) is not int or not (0 <= mode <= 0o7777):
        return None, "mutation metadata has invalid original_mode"
    return meta, None


def _validate_recovery_state(
    target: Path, backup: Path, meta_path: Path
) -> tuple[dict[str, Any] | None, bytes | None, str | None]:
    relative = target.relative_to(ROOT_DIR).as_posix()
    if _stray_temp_files(target):
        return None, None, f"{relative}: incomplete temporary mutation files present"
    if not _is_regular_file(backup):
        return None, None, f"{relative}: backup file is missing or not a regular file"
    meta, reason = _read_metadata(meta_path, relative)
    if meta is None:
        return None, None, f"{relative}: {reason}"
    try:
        backup_bytes = backup.read_bytes()
    except OSError as exc:
        return None, None, f"{relative}: cannot read backup ({exc})"
    if _sha256(backup_bytes) != meta["original_sha256"]:
        return None, None, f"{relative}: backup bytes do not match recorded original_sha256"
    if _git_head() != meta["base_head"]:
        return None, None, f"{relative}: Git HEAD changed since mutation started"
    if _git_index_blob(relative) != meta["index_blob"]:
        return None, None, f"{relative}: Git index changed since mutation started"
    if not _is_regular_file(target):
        return None, None, f"{relative}: target file is missing or not a regular file"
    return meta, backup_bytes, None


def _cleanup_artifacts(backup: Path, meta_path: Path) -> None:
    meta_path.unlink()
    backup.unlink()


# Atomically verify ownership of target and restore original bytes without overwriting concurrent edits.
def _safe_restore_target(
    target: Path, backup: Path, meta_path: Path, *, announce: bool = False
) -> str | None:
    relative = target.relative_to(ROOT_DIR).as_posix()
    meta, backup_bytes, error = _validate_recovery_state(target, backup, meta_path)
    if error is not None or meta is None or backup_bytes is None:
        return error or f"{relative}: invalid recovery state"

    staged = _temp_path(target, _CHECK_PREFIX)
    try:
        os.rename(target, staged)
    except OSError as exc:
        return f"{relative}: unable to isolate current target for check ({exc})"

    try:
        staged_bytes = staged.read_bytes()
    except OSError as exc:
        return f"{relative}: unable to read isolated target {staged.name} ({exc})"
    staged_sha = _sha256(staged_bytes)
    original_mode: int = meta["original_mode"]

    if staged_sha == meta["original_sha256"]:
        try:
            os.link(staged, target)
        except FileExistsError:
            staged.unlink()
            return (
                f"{relative}: concurrent write appeared during cleanup; "
                "kept current file, backup, and metadata"
            )
        staged.unlink()
        if stat.S_IMODE(target.lstat().st_mode) != original_mode:
            os.chmod(target, original_mode)
        if _sha256(target.read_bytes()) != meta["original_sha256"]:
            return f"{relative}: post-check hash mismatch; kept backup and metadata"
        _cleanup_artifacts(backup, meta_path)
        return None

    if staged_sha == meta["mutated_sha256"]:
        restored_tmp = _temp_path(target, _RESTORE_PREFIX)
        try:
            _write_exclusive(restored_tmp, backup_bytes, original_mode)
        except OSError as exc:
            with contextlib.suppress(OSError):
                os.link(staged, target)
                staged.unlink()
            return f"{relative}: failed to prepare restored file ({exc})"
        try:
            os.link(restored_tmp, target)
        except FileExistsError:
            restored_tmp.unlink()
            staged.unlink()
            return (
                f"{relative}: concurrent write appeared during restore; "
                "kept current file, backup, and metadata"
            )
        restored_tmp.unlink()
        staged.unlink()
        if (
            not _is_regular_file(target)
            or _sha256(target.read_bytes()) != meta["original_sha256"]
            or stat.S_IMODE(target.lstat().st_mode) != original_mode
        ):
            return f"{relative}: restored file verification failed; kept backup and metadata"
        _cleanup_artifacts(backup, meta_path)
        if announce:
            print(f"restored {relative} from a previous interrupted run")
        return None

    # Target carries developer edits: return staged copy to target without losing either version.
    try:
        os.link(staged, target)
    except FileExistsError:
        return (
            f"{relative}: target modified and another concurrent write appeared; "
            f"kept current file, {staged.name}, backup, and metadata"
        )
    staged.unlink()
    return f"{relative}: current file was modified; kept current file, backup, and metadata"


# Verify and safely recover any leftover mutation artifacts for the selected files.
# Returns: Conflicts found (empty when every selected file is clean or safely recovered).
def restore_leftover_backups(files: set[Path]) -> list[str]:
    conflicts: list[str] = []
    recoverable: list[tuple[Path, Path, Path]] = []
    for target in sorted(files):
        relative = target.relative_to(ROOT_DIR).as_posix()
        backup, meta_path = _artifact_paths(target)
        has_backup = backup.exists() or backup.is_symlink()
        has_meta = meta_path.exists() or meta_path.is_symlink()
        has_stray = bool(_stray_temp_files(target))
        if not has_backup and not has_meta and not has_stray:
            continue
        if has_stray:
            conflicts.append(f"{relative}: leftover temporary mutation files present")
            continue
        if has_backup and not has_meta:
            conflicts.append(
                f"{relative}: legacy or unowned {BACKUP_SUFFIX} without metadata; "
                "refusing to overwrite current file"
            )
            continue
        if has_meta and not has_backup:
            conflicts.append(f"{relative}: mutation metadata present without {BACKUP_SUFFIX}")
            continue
        meta, _, error = _validate_recovery_state(target, backup, meta_path)
        if error is not None or meta is None:
            conflicts.append(error or f"{relative}: invalid recovery state")
            continue
        current_sha = _sha256(target.read_bytes())
        if current_sha not in {meta["original_sha256"], meta["mutated_sha256"]}:
            conflicts.append(
                f"{relative}: current file was modified; kept current file, backup, and metadata"
            )
            continue
        recoverable.append((target, backup, meta_path))

    # Do not modify any file when another selected file is already in conflict.
    if conflicts:
        return conflicts

    for target, backup, meta_path in recoverable:
        conflict = _safe_restore_target(target, backup, meta_path, announce=True)
        if conflict is not None:
            conflicts.append(conflict)
    return conflicts


# Refuse to measure when any target file has local edits or any anchor no longer matches once.
# mutations: Catalogue entries selected for this run.
# Returns: Problems found; empty when the run may start.
def check_catalogue(mutations: list[dict[str, Any]]) -> list[str]:
    problems: list[str] = []
    if _git_head() is None:
        return ["Git HEAD cannot be resolved; commit your work before measuring"]
    for relative in sorted({entry["file"] for entry in mutations}):
        target = ROOT_DIR / relative
        if not _is_regular_file(target):
            problems.append(f"{relative} is missing or not a regular file")
            continue
        backup, meta_path = _artifact_paths(target)
        if backup.exists() or backup.is_symlink() or meta_path.exists() or meta_path.is_symlink():
            problems.append(f"{relative} has leftover mutation backup or metadata")
            continue
        if _stray_temp_files(target):
            problems.append(f"{relative} has leftover temporary mutation files")
            continue
        if _git_index_blob(relative) is None:
            problems.append(f"{relative} is not tracked in the Git index")
            continue
        dirty_wt = subprocess.run(
            ["git", "diff", "--quiet", "HEAD", "--", relative], cwd=ROOT_DIR
        ).returncode
        dirty_index = subprocess.run(
            ["git", "diff", "--cached", "--quiet", "HEAD", "--", relative], cwd=ROOT_DIR
        ).returncode
        dirty_wt_index = subprocess.run(
            ["git", "diff", "--quiet", "--", relative], cwd=ROOT_DIR
        ).returncode
        if dirty_wt or dirty_index or dirty_wt_index:
            problems.append(f"{relative} differs from HEAD or has staged changes; commit or revert")
    for entry in mutations:
        target = ROOT_DIR / entry["file"]
        if not _is_regular_file(target):
            continue
        text = target.read_bytes().decode("utf-8")
        count = text.count(entry["find"])
        if count != 1:
            problems.append(f"{entry['id']}: anchor found {count} times in {entry['file']}")
        if entry["find"] == entry["replace"]:
            problems.append(f"{entry['id']}: the replacement changes nothing")
    return problems


def _create_backup_and_meta(
    target: Path,
    relative: str,
    mutation_id: str,
    original_bytes: bytes,
    mutated_bytes: bytes,
    original_mode: int,
    base_head: str,
    index_blob: str,
) -> tuple[Path, Path]:
    backup, meta_path = _artifact_paths(target)
    if _stray_temp_files(target):
        raise MutationConflictError(f"{relative}: leftover temporary mutation files present")
    try:
        _write_exclusive(backup, original_bytes, original_mode)
    except FileExistsError as exc:
        raise MutationConflictError(
            f"{relative}: refusing to overwrite existing {BACKUP_SUFFIX}"
        ) from exc
    meta = {
        "version": _META_VERSION,
        "relative_path": relative,
        "mutation_id": mutation_id,
        "base_head": base_head,
        "index_blob": index_blob,
        "original_sha256": _sha256(original_bytes),
        "mutated_sha256": _sha256(mutated_bytes),
        "original_mode": original_mode,
    }
    meta_bytes = (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        _write_exclusive(meta_path, meta_bytes, 0o600)
    except FileExistsError as exc:
        raise MutationConflictError(
            f"{relative}: refusing to overwrite existing {META_SUFFIX}"
        ) from exc
    return backup, meta_path


def _apply_mutation(
    target: Path,
    relative: str,
    original_sha: str,
    mutated_bytes: bytes,
    original_mode: int,
    backup: Path,
    meta_path: Path,
) -> None:
    staged = _temp_path(target, _CHECK_PREFIX)
    try:
        os.rename(target, staged)
    except OSError as exc:
        raise MutationConflictError(
            f"{relative}: target unavailable before applying mutation ({exc})"
        ) from exc
    if _sha256(staged.read_bytes()) != original_sha:
        try:
            os.link(staged, target)
            staged.unlink()
        except FileExistsError:
            pass
        raise MutationConflictError(
            f"{relative}: target changed before applying mutation; kept current file and backup"
        )
    mutated_tmp = _temp_path(target, _RESTORE_PREFIX)
    try:
        _write_exclusive(mutated_tmp, mutated_bytes, original_mode)
        os.link(mutated_tmp, target)
    except FileExistsError as exc:
        with contextlib.suppress(OSError):
            mutated_tmp.unlink()
        staged.unlink()
        raise MutationConflictError(
            f"{relative}: concurrent write appeared while applying mutation; kept both versions"
        ) from exc
    mutated_tmp.unlink()
    staged.unlink()


# Apply one defect, run every tier against it, and restore the file safely whatever happens.
# entry: Catalogue entry with file, find and replace.
# tiers: Tier name to command.
# Returns: Result per tier.
def measure_one(entry: dict[str, Any], tiers: dict[str, list[str]]) -> dict[str, TierResult]:
    relative: str = entry["file"]
    target = ROOT_DIR / relative
    if not _is_regular_file(target):
        raise MutationConflictError(f"{relative}: target file is missing or not a regular file")
    original_mode = stat.S_IMODE(target.lstat().st_mode)
    original_bytes = target.read_bytes()
    base_head = _git_head()
    index_blob = _git_index_blob(relative)
    if base_head is None or index_blob is None:
        raise MutationConflictError(f"{relative}: Git HEAD or index entry unavailable")
    original_text = original_bytes.decode("utf-8")
    if original_text.count(entry["find"]) != 1:
        raise MutationConflictError(f"{relative}: anchor no longer matches uniquely")
    mutated_bytes = original_text.replace(entry["find"], entry["replace"], 1).encode("utf-8")

    backup, meta_path = _create_backup_and_meta(
        target,
        relative,
        entry["id"],
        original_bytes,
        mutated_bytes,
        original_mode,
        base_head,
        index_blob,
    )
    try:
        _apply_mutation(
            target,
            relative,
            _sha256(original_bytes),
            mutated_bytes,
            original_mode,
            backup,
            meta_path,
        )
        return {name: run_tier(command) for name, command in tiers.items()}
    finally:
        active_exc = sys.exc_info()[0]
        conflict = _safe_restore_target(target, backup, meta_path)
        if conflict is not None:
            if active_exc is None:
                raise MutationConflictError(conflict)
            print(f"recovery conflict: {conflict}")


# Name the cheapest tier that caught the defect.
# results: Result per tier, in tier order.
# Returns: "caught:<tier>", "missed", or "inconclusive:<tier>" for the first tier that could not
# say — a timeout or a failure without a failed test. Past such a tier a later catch is no longer
# the cheapest one known, so it is not reported as one.
def verdict(results: dict[str, TierResult]) -> str:
    for name, result in results.items():
        if result.state == "red":
            return f"caught:{name}"
        if result.state != "green":
            return f"inconclusive:{name}"
    return "missed"


# Name the defects this run catches later, or not at all, compared with the baseline.
# baseline: Recorded results by defect id.
# observed: This run's results by defect id.
# tiers: Tier names, cheapest first.
# Returns: Defect id to (baseline verdict, this run's verdict).
# Ranked by the cheapest tier that catches: a defect that moves from the fast tier to e2e is
# a loss even though it is still caught. An inconclusive defect is neither a loss nor a hold — the
# run names it separately. A defect without a baseline (newly added to the catalogue) cannot regress.
def regressions(
    baseline: dict[str, Any], observed: dict[str, dict[str, Any]], tiers: list[str]
) -> dict[str, tuple[str, str]]:
    rank = {f"caught:{name}": index for index, name in enumerate(tiers)}

    def _rank(outcome: str) -> int:
        return rank.get(outcome, len(tiers))

    worse: dict[str, tuple[str, str]] = {}
    for defect, item in observed.items():
        before = baseline.get(defect, {}).get("verdict")
        if item["verdict"].startswith("inconclusive"):
            continue
        if before is not None and _rank(item["verdict"]) > _rank(before):
            worse[defect] = (before, item["verdict"])
    return worse


# Reduce a pytest id to its test function name for the printed table.
# test_id: Full pytest id.
# Returns: The last `::` component without parametrisation.
def _short(test_id: str) -> str:
    return test_id.split("::")[-1].split("[")[0]


# Turn SIGTERM into KeyboardInterrupt so the `finally` that restores the file runs.
def _raise_interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


# Measure the selected defects and report each against the catalogue's baseline.
# argv: CLI arguments; None means none.
# Returns: 0 when measured with no lost catch, 1 when a defect is caught later or not at
# all compared with the baseline, 2 when the catalogue or the clean code is not fit to measure,
# or when any defect's result was inconclusive.
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalogue", type=Path, default=DEFAULT_CATALOGUE)
    parser.add_argument("--only", nargs="+", metavar="ID", help="measure only these defects")
    parser.add_argument(
        "--record", action="store_true", help="write the result into the catalogue as its baseline"
    )
    args = parser.parse_args([] if argv is None else argv)
    signal.signal(signal.SIGTERM, _raise_interrupt)

    catalogue = json.loads(args.catalogue.read_text(encoding="utf-8"))
    tiers: dict[str, list[str]] = catalogue["tiers"]
    selected = [
        entry for entry in catalogue["mutations"] if not args.only or entry["id"] in args.only
    ]
    unknown = set(args.only or ()) - {entry["id"] for entry in selected}
    if unknown:
        print(f"unknown defect ids: {', '.join(sorted(unknown))}")
        return 2

    recovery_conflicts = restore_leftover_backups({ROOT_DIR / entry["file"] for entry in selected})
    if recovery_conflicts:
        print("not measuring:\n  " + "\n  ".join(recovery_conflicts))
        return 2
    problems = check_catalogue(selected)
    if problems:
        print("not measuring:\n  " + "\n  ".join(problems))
        return 2

    # Every tier green on the clean code first. A tier that is already red would
    # credit every defect with a catch it did not make.
    control = {name: run_tier(command) for name, command in tiers.items()}
    for name, result in control.items():
        print(f"control {name}: {result.state} in {result.seconds} s")
    if any(result.state != "green" for result in control.values()):
        return 2

    baseline: dict[str, Any] = catalogue.get("baseline", {}).get("results", {})
    observed: dict[str, dict[str, Any]] = {}
    try:
        for entry in selected:
            results = measure_one(entry, tiers)
            outcome = verdict(results)
            observed[entry["id"]] = {
                "verdict": outcome,
                "tiers": {
                    name: {
                        "state": result.state,
                        "seconds": result.seconds,
                        "failed": result.failed,
                        "errored": result.errored,
                        "first_error": result.first_error,
                    }
                    for name, result in results.items()
                },
            }
            before = baseline.get(entry["id"], {}).get("verdict", "-")
            change = "" if before in ("-", outcome) else f"   (baseline: {before})"
            names = [_short(test) for result in results.values() for test in result.failed]
            print(
                f"{entry['id']:38s} {outcome:15s} {', '.join(dict.fromkeys(names))[:110]}{change}"
            )
    except MutationConflictError as exc:
        print(f"mutation conflict: {exc}")
        return 2
    except KeyboardInterrupt:
        print("interrupted during mutation run")
        return 2

    # The clean code once more after the last restore — proof that the run left
    # the tree as it found it and that no tier went red for a reason of its own midway.
    after = {name: run_tier(command) for name, command in tiers.items()}
    for name, result in after.items():
        print(f"control after {name}: {result.state} in {result.seconds} s")

    commit = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT_DIR, capture_output=True, text=True
    ).stdout.strip()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report = REPORT_DIR / f"{catalogue['subject']}-{stamp}.json"
    report.write_text(
        json.dumps({"commit": commit, "results": observed}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    counts = {"caught:" + name: 0 for name in tiers} | {"missed": 0}
    for item in observed.values():
        counts[item["verdict"]] = counts.get(item["verdict"], 0) + 1
    print("total: " + ", ".join(f"{key} {value}" for key, value in counts.items()))
    print(f"report: {report.relative_to(ROOT_DIR)}")

    # A change to the tests is judged defect by defect, so a run that loses a catch
    # must say so in its exit code — a total that stays the same can hide one defect moving from
    # the fast tier to e2e while another moves the other way. It also refuses to record: writing a
    # worse result as the new baseline would erase the evidence of the loss.
    worse = regressions(baseline, observed, list(tiers))
    for defect, (before, now) in worse.items():
        print(f"REGRESSION {defect}: {before} -> {now}")
    inconclusive = [
        defect for defect, item in observed.items() if item["verdict"].startswith("inconclusive:")
    ]
    for defect in inconclusive:
        print(f"INCONCLUSIVE {defect}: {observed[defect]['verdict']}")
    # A baseline is what the next run is judged against, so it is written only from a run that
    # measured everything: no loss, no defect it could not judge, and the clean code green again
    # at the end — before 2026-09-28 it was written first and the final control read after.
    unfit = [name for name, result in after.items() if result.state != "green"]
    if args.record and not worse and not inconclusive and not unfit:
        # The baseline keeps what a later run is compared on — the verdict and the
        # tests each tier named. Durations and error text stay in the report file: they change
        # from run to run and would turn every re-record into noise in the diff.
        compact = {
            defect: {
                "verdict": item["verdict"],
                "caught_by": {
                    name: sorted({_short(test) for test in tier["failed"]})
                    for name, tier in item["tiers"].items()
                    if tier["state"] == "red"
                },
            }
            for defect, item in observed.items()
        }
        merged = dict(baseline) | compact
        catalogue["baseline"] = {"commit": commit, "results": merged}
        args.catalogue.write_text(
            json.dumps(catalogue, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )
        print(f"baseline written to {args.catalogue.relative_to(ROOT_DIR)}")
    elif args.record:
        why = [
            "the run lost catches the baseline has" if worse else "",
            f"{len(inconclusive)} defect(s) inconclusive" if inconclusive else "",
            f"the clean code is no longer green: {', '.join(unfit)}" if unfit else "",
        ]
        print("baseline NOT written: " + "; ".join(reason for reason in why if reason))
    if inconclusive or unfit:
        return 2
    return 1 if worse else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
