#!/usr/bin/env python3
# FILE: run_mutations.py
# Break the reference vertical one defect at a time in an isolated local Git clone and record which
# test suite, and which test, notices. This is the template's measuring stick for its own tests,
# not a gate. A catalogue in docs/mutations/ names each defect as an exact text replacement plus
# the test expected to catch it. All source edits, restorations, and test runs happen inside one
# disposable local clone outside this checkout, leaving user files and the input catalogue
# untouched. Reports and --record baseline candidates land in logs/mutations/.
#
#   uv run python scripts/run_mutations.py                 # all defects, all tiers, compare to baseline
#   uv run python scripts/run_mutations.py --only ID ...   # a subset
#   uv run python scripts/run_mutations.py --record        # also write a complete candidate baseline to logs/mutations/*.candidate.json
#
# A full run of the reference catalogue takes 25-30 minutes on a laptop (about 50 s per defect:
# fast tier ~22 s, Docker tier ~26 s with a warm image cache).

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

# Repository root, derived from this file's location in scripts/.
ROOT_DIR = Path(__file__).resolve().parent.parent
# The clone runner and its fallback teardown must agree even after an interrupted tier.
_E2E_RUN_ID = uuid.uuid4().hex[:12]

# The reference vertical's defect catalogue.
DEFAULT_CATALOGUE = ROOT_DIR / "docs" / "mutations" / "reference_task.json"

# Where each run's report and --record candidate catalogue are written; logs/ is ignored by git.
REPORT_DIR = ROOT_DIR / "logs" / "mutations"

# Legacy in-place backup artifacts recognized on startup so prior interrupted runs are never lost.
BACKUP_SUFFIX = ".mutation-backup"
META_SUFFIX = ".mutation-backup.meta.json"
_CHECK_PREFIX = ".mutation-check-"
_RESTORE_PREFIX = ".mutation-restore-"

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

# Every tier runs without tests/template: the manifest test there holds vertical files to shipped
# digests and would credit every defect to a checksum rather than behavioural tests.
_WITHOUT_TEMPLATE_TESTS = "--deselect=tests/template/"


class MutationConflictError(RuntimeError):
    """Raised when source checkout or clone state changes unexpectedly during a mutation run."""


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


@dataclass(frozen=True)
class TargetSnapshot:
    relative: str
    sha256: str
    mode: int
    index_stage: str


@dataclass(frozen=True)
class OriginSnapshot:
    head: str
    catalogue_path: Path
    catalogue_sha256: str
    targets: dict[str, TargetSnapshot]


# Pull the failed and errored test ids and the first reason out of a tier's output.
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


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_regular_file(path: Path) -> bool:
    try:
        st = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _hermetic_git_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if extra:
        env.update(extra)
    return env


def _strip_path_entry(raw_path: str, excluded: Path) -> str:
    excluded_resolved = excluded.resolve()
    kept: list[str] = []
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        try:
            if Path(entry).resolve() == excluded_resolved:
                continue
        except OSError:
            pass
        kept.append(entry)
    return os.pathsep.join(kept)


# Build a clean environment for commands running inside the disposable clone, stripping ambient
# interpreter, Git, and external database overrides so the clone uses only its own resources.
def _clone_env(clone_dir: Path) -> dict[str, str]:
    drop_exact = {
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "UV_PROJECT_ENVIRONMENT",
        "TEST_DATABASE_URL",
        "DATABASE_URL",
    }
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in drop_exact and not k.startswith(("GIT_", "POSTGRES_"))
    }
    if "PATH" in env:
        env["PATH"] = _strip_path_entry(env["PATH"], ROOT_DIR / ".venv" / "bin")
    # Avoid timestamp-based .pyc reuse for same-size changes within one second.
    env["MAYAK_E2E_RUN_ID"] = _E2E_RUN_ID
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTHONPYCACHEPREFIX", None)
    env.pop("UV_COMPILE_BYTECODE", None)
    return env


def _git(repo: Path, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=_hermetic_git_env(),
    )


def _git_head(repo: Path) -> str | None:
    done = _git(repo, ["rev-parse", "HEAD"])
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def _git_index_stage(repo: Path, relative: str) -> str | None:
    done = _git(repo, ["ls-files", "--stage", "--", relative])
    if done.returncode != 0:
        return None
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    if len(lines) != 1:
        return "CONFLICT"
    header = lines[0].split("\t", 1)[0].split()
    if len(header) < 3 or header[2] != "0":
        return "CONFLICT"
    return lines[0]


def _legacy_artifacts(target: Path) -> list[Path]:
    found: list[Path] = []
    for suffix in (BACKUP_SUFFIX, META_SUFFIX):
        candidate = target.with_name(target.name + suffix)
        if candidate.exists() or candidate.is_symlink():
            found.append(candidate)
    if target.parent.is_dir():
        prefixes = (target.name + _CHECK_PREFIX, target.name + _RESTORE_PREFIX)
        found.extend(sorted(p for p in target.parent.iterdir() if p.name.startswith(prefixes)))
    return found


def _validate_relative_target(root: Path, relative: object) -> tuple[Path | None, str | None]:
    if not isinstance(relative, str) or not relative:
        return None, "target file must be a non-empty relative path"
    if "\\" in relative or relative.startswith("/"):
        return None, f"{relative}: target path must be a relative POSIX path inside the repository"
    rel_path = Path(relative)
    if (
        rel_path.is_absolute()
        or not rel_path.parts
        or any(p in ("..", ".") for p in rel_path.parts)
    ):
        return None, f"{relative}: target path escapes or is not normalized inside the repository"
    cur = root
    for part in rel_path.parts:
        cur = cur / part
        if cur.is_symlink():
            return None, f"{relative}: symlink component is not allowed ({cur.relative_to(root)})"
    if not _is_regular_file(cur):
        return None, f"{relative} is missing or not a regular file"
    try:
        if not cur.resolve().is_relative_to(root.resolve()):
            return None, f"{relative}: target resolves outside the repository"
    except OSError as exc:
        return None, f"{relative}: cannot resolve target path ({exc})"
    return cur, None


# Validate selected entries, detect leftover legacy artifacts, and snapshot clean origin state.
def capture_origin_snapshot(
    mutations: list[dict[str, Any]],
    catalogue_path: Path,
    catalogue_bytes: bytes,
) -> tuple[OriginSnapshot | None, list[str]]:
    problems: list[str] = []
    head = _git_head(ROOT_DIR)
    if head is None:
        return None, ["Git HEAD cannot be resolved; commit your work before measuring"]

    targets: dict[str, TargetSnapshot] = {}
    unique_files = sorted(
        {entry.get("file") for entry in mutations},
        key=lambda item: str(item),
    )
    for raw_relative in unique_files:
        target, path_error = _validate_relative_target(ROOT_DIR, raw_relative)
        if path_error is not None or target is None or not isinstance(raw_relative, str):
            problems.append(path_error or f"{raw_relative!r}: invalid target path")
            continue
        artifacts = _legacy_artifacts(target)
        if artifacts:
            listed = ", ".join(str(p) for p in artifacts)
            problems.append(
                f"{raw_relative}: leftover mutation artifacts present ({listed}); "
                "preserve and resolve them before measuring"
            )
            continue
        stage = _git_index_stage(ROOT_DIR, raw_relative)
        if stage is None:
            problems.append(f"{raw_relative} is not tracked in the Git index")
            continue
        if stage == "CONFLICT":
            problems.append(f"{raw_relative} has an unmerged conflict in the Git index")
            continue
        dirty_wt = _git(ROOT_DIR, ["diff", "--quiet", "HEAD", "--", raw_relative]).returncode
        dirty_index = _git(
            ROOT_DIR, ["diff", "--cached", "--quiet", "HEAD", "--", raw_relative]
        ).returncode
        dirty_wt_index = _git(ROOT_DIR, ["diff", "--quiet", "--", raw_relative]).returncode
        if dirty_wt or dirty_index or dirty_wt_index:
            problems.append(
                f"{raw_relative} differs from HEAD or has staged changes; commit or revert"
            )
            continue
        raw_bytes = target.read_bytes()
        targets[raw_relative] = TargetSnapshot(
            relative=raw_relative,
            sha256=_sha256(raw_bytes),
            mode=stat.S_IMODE(target.lstat().st_mode),
            index_stage=stage,
        )

    for entry in mutations:
        relative = entry.get("file")
        if not isinstance(relative, str) or relative not in targets:
            continue
        target = ROOT_DIR / relative
        try:
            text = target.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            problems.append(f"{entry['id']}: {relative} is not valid UTF-8 ({exc})")
            continue
        count = text.count(entry["find"])
        if count != 1:
            problems.append(f"{entry['id']}: anchor found {count} times in {relative}")
        if entry["find"] == entry["replace"]:
            problems.append(f"{entry['id']}: the replacement changes nothing")

    if problems:
        return None, problems
    return (
        OriginSnapshot(
            head=head,
            catalogue_path=catalogue_path,
            catalogue_sha256=_sha256(catalogue_bytes),
            targets=targets,
        ),
        [],
    )


def verify_origin_unchanged(snapshot: OriginSnapshot) -> None:
    if _git_head(ROOT_DIR) != snapshot.head:
        raise MutationConflictError("source Git HEAD changed during mutation run")
    if not _is_regular_file(snapshot.catalogue_path):
        raise MutationConflictError(
            f"catalogue {snapshot.catalogue_path} is missing or no longer a regular file"
        )
    try:
        cat_sha = _sha256(snapshot.catalogue_path.read_bytes())
    except OSError as exc:
        raise MutationConflictError(
            f"catalogue {snapshot.catalogue_path} cannot be read ({exc})"
        ) from exc
    if cat_sha != snapshot.catalogue_sha256:
        raise MutationConflictError(
            f"catalogue {snapshot.catalogue_path} changed during mutation run"
        )
    for relative, expected in snapshot.targets.items():
        target, path_error = _validate_relative_target(ROOT_DIR, relative)
        if path_error is not None or target is None:
            raise MutationConflictError(f"{relative}: source target changed ({path_error})")
        artifacts = _legacy_artifacts(target)
        if artifacts:
            listed = ", ".join(str(p) for p in artifacts)
            raise MutationConflictError(f"{relative}: mutation artifacts appeared ({listed})")
        if stat.S_IMODE(target.lstat().st_mode) != expected.mode:
            raise MutationConflictError(f"{relative}: source file mode changed during mutation run")
        if _sha256(target.read_bytes()) != expected.sha256:
            raise MutationConflictError(
                f"{relative}: source file content changed during mutation run"
            )
        if _git_index_stage(ROOT_DIR, relative) != expected.index_stage:
            raise MutationConflictError(f"{relative}: source Git index changed during mutation run")


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=5)


# Run one tier's command and classify the outcome without letting tests/template run.
def run_tier(
    command: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> TierResult:
    started = time.monotonic()
    work_dir = cwd if cwd is not None else ROOT_DIR
    base_env = dict(env) if env is not None else dict(os.environ)
    run_env = base_env | {
        "COLUMNS": "300",
        "PYTEST_ADDOPTS": f"{base_env.get('PYTEST_ADDOPTS', '')} {_WITHOUT_TEMPLATE_TESTS}".strip(),
    }
    try:
        proc = subprocess.Popen(
            list(command),
            cwd=work_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=run_env,
            start_new_session=True,
        )
    except OSError as exc:
        return TierResult("inconclusive", int(time.monotonic() - started), first_error=str(exc))

    try:
        output, _ = proc.communicate(timeout=TIER_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc)
        with contextlib.suppress(OSError, ValueError):
            if proc.stdout is not None:
                proc.stdout.close()
        return TierResult("timeout", TIER_TIMEOUT_SECONDS)
    except KeyboardInterrupt:
        _terminate_process_group(proc)
        with contextlib.suppress(OSError, ValueError):
            if proc.stdout is not None:
                proc.stdout.close()
        raise

    seconds = int(time.monotonic() - started)
    if proc.returncode == 0:
        return TierResult("green", seconds)
    failed, errored, first_error = parse_failed_tests(output)
    if not first_error:
        first_error = " ".join(_ANSI.sub("", output)[-400:].split())
    state = "red" if failed and not errored else "inconclusive"
    return TierResult(state, seconds, failed, first_error, errored)


def _create_isolated_clone(source: Path, head: str) -> tuple[Path, Path]:
    clone_root = Path(tempfile.mkdtemp(prefix="mayak-mutations-"))
    clone_dir = clone_root / "repo"
    clone_dir.mkdir()
    try:
        for args in (
            ["init", "-q"],
            ["config", "maintenance.auto", "false"],
            ["config", "gc.auto", "0"],
            [
                "-c",
                "protocol.file.allow=always",
                "fetch",
                # A shallow source can return success but reject HEAD in a new destination.
                "--update-shallow",
                "--no-tags",
                "--quiet",
                str(source),
                "HEAD",
            ],
            ["checkout", "--detach", "--quiet", "FETCH_HEAD"],
        ):
            done = _git(clone_dir, args)
            if done.returncode != 0:
                detail = (done.stderr or done.stdout).strip()
                raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
        clone_head = _git_head(clone_dir)
        if clone_head != head:
            raise RuntimeError(f"clone HEAD {clone_head!r} does not match source HEAD {head!r}")
    except BaseException:
        shutil.rmtree(clone_root, ignore_errors=True)
        raise
    return clone_root, clone_dir


def _module_names_to_verify(clone_dir: Path, targets: Sequence[str]) -> list[str]:
    names: list[str] = []
    if (clone_dir / "project" / "__init__.py").is_file():
        names.append("project")
    for rel in targets:
        if rel.startswith("project/") and rel.endswith(".py") and not rel.endswith("__init__.py"):
            names.append(rel[:-3].replace("/", "."))
    return list(dict.fromkeys(names))


def _prepare_clone_environment(
    clone_dir: Path,
    clone_env: Mapping[str, str],
    targets: Sequence[str],
) -> str | None:
    if not ((clone_dir / "pyproject.toml").is_file() and (clone_dir / "uv.lock").is_file()):
        return None
    uv_bin = shutil.which("uv", path=clone_env.get("PATH")) or "/opt/homebrew/bin/uv"
    sync = subprocess.run(
        [uv_bin, "sync", "--frozen", "--offline"],
        cwd=clone_dir,
        env=dict(clone_env),
        capture_output=True,
        text=True,
    )
    if sync.returncode != 0:
        tail = "\n".join((sync.stdout + sync.stderr).strip().splitlines()[-20:])
        return f"uv sync --frozen --offline failed in clone:\n{tail}"

    modules = _module_names_to_verify(clone_dir, targets)
    if not modules:
        return None
    clone_python = clone_dir / ".venv" / "bin" / "python"
    if not clone_python.is_file():
        return f"clone interpreter missing after uv sync: {clone_python}"
    probe = (
        "import importlib, json, pathlib, sys; "
        "print(json.dumps([str(pathlib.Path(importlib.import_module(m).__file__).resolve()) "
        "for m in sys.argv[1:]]))"
    )
    checked = subprocess.run(
        [str(clone_python), "-c", probe, *modules],
        cwd=clone_dir,
        env=dict(clone_env),
        capture_output=True,
        text=True,
    )
    if checked.returncode != 0:
        detail = (checked.stderr or checked.stdout).strip()
        return f"clone import verification failed: {detail}"
    resolved_clone = clone_dir.resolve()
    try:
        imported_paths = json.loads(checked.stdout)
    except ValueError as exc:
        return f"invalid import verification output: {exc}"
    for mod, raw_path in zip(modules, imported_paths, strict=True):
        if not Path(raw_path).resolve().is_relative_to(resolved_clone):
            return (
                f"module {mod} resolved outside clone: {raw_path} (expected under {resolved_clone})"
            )
    return None


def _clone_compose_projects(clone_dir: Path) -> tuple[str, str]:
    digest = zlib.crc32(str(clone_dir.resolve()).encode("utf-8"))
    return f"test-db-{digest}", f"functional-{digest}-{_E2E_RUN_ID}"


def _teardown_compose_stack(
    proj: str, files: Sequence[Path], clone_dir: Path, clone_env: Mapping[str, str]
) -> str | None:
    existing = [f for f in files if f.is_file()]
    if not existing:
        return None
    # A failed inventory cannot establish that the clone has no resources.
    label = f"label=com.docker.compose.project={proj}"
    for query in (["ps", "-aq"], ["network", "ls", "-q"], ["volume", "ls", "-q"]):
        try:
            check = subprocess.run(
                ["docker", *query, "--filter", label],
                capture_output=True,
                text=True,
                env=dict(clone_env),
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return f"cannot inspect {proj}: {exc}"
        if check.returncode:
            return f"cannot inspect {proj}: {check.stderr.strip()[-240:]}"
        if check.stdout.strip():
            break
    else:
        return None
    cmd = ["docker", "compose", "-p", proj]
    for f in existing:
        cmd.extend(["-f", str(f)])
    cmd.extend(["down", "-v", "--remove-orphans"])
    try:
        done = subprocess.run(
            cmd,
            cwd=clone_dir,
            env=dict(clone_env),
            capture_output=True,
            text=True,
            timeout=120,
        )
        if done.returncode != 0:
            detail = (done.stderr or done.stdout).strip()[-240:]
            return f"compose teardown failed for {proj}: {detail}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"compose teardown error for {proj}: {exc}"
    return None


def _release_db_stack_before_e2e(
    tier_name: str, command: Sequence[str], clone_dir: Path, clone_env: Mapping[str, str]
) -> None:
    # Stop the clone's db-tier compose stack before starting the functional e2e stack so the two
    # never hold two Docker bridge networks at once on constrained shared hosts.
    if tier_name != "e2e" and not any("test-e2e" in part for part in command):
        return
    db_proj, _ = _clone_compose_projects(clone_dir)
    error = _teardown_compose_stack(
        db_proj, [clone_dir / "tests" / "db" / "docker-compose.yml"], clone_dir, clone_env
    )
    if error:
        raise MutationConflictError(error)


def _docker_online(clone_dir: Path, env: Mapping[str, str]) -> bool:
    if not any(
        (clone_dir / "tests" / suite / "docker-compose.yml").is_file()
        for suite in ("db", "functional")
    ):
        return False
    try:
        return (
            subprocess.run(
                ["docker", "version", "--format", "{{.Server.Version}}"],
                env=dict(env),
                capture_output=True,
                timeout=15,
            ).returncode
            == 0
        )
    except (OSError, subprocess.TimeoutExpired):
        return False


def _cleanup_clone(
    clone_root: Path, clone_dir: Path, clone_env: Mapping[str, str], docker_started_online: bool
) -> list[str]:
    errors: list[str] = []
    db_proj, e2e_proj = _clone_compose_projects(clone_dir)
    stacks = (
        (db_proj, [clone_dir / "tests" / "db" / "docker-compose.yml"]),
        (
            e2e_proj,
            [
                clone_dir / "tests" / "functional" / "docker-compose.yml",
                clone_dir / "tests" / "functional" / "docker-compose.postgres.yml",
            ],
        ),
    )
    # Local-only catalogues can run with Docker Desktop off. If the daemon was
    # available at startup, losing contact during cleanup must block the record.
    if docker_started_online or _docker_online(clone_dir, clone_env):
        for proj, files in stacks:
            err = _teardown_compose_stack(proj, files, clone_dir, clone_env)
            if err is not None:
                errors.append(err)
    if clone_root.exists():
        try:
            shutil.rmtree(clone_root)
        except OSError as exc:
            errors.append(f"failed to remove isolated clone {clone_root}: {exc}")
    return errors


def _verify_clone_target(
    clone_target: Path, relative: str, expected_bytes: bytes, expected_mode: int
) -> None:
    if not _is_regular_file(clone_target):
        raise MutationConflictError(
            f"{relative}: measured file in clone is missing or no longer a regular file"
        )
    if clone_target.read_bytes() != expected_bytes:
        raise MutationConflictError(f"{relative}: test tier modified measured file inside clone")
    if stat.S_IMODE(clone_target.lstat().st_mode) != expected_mode:
        raise MutationConflictError(f"{relative}: test tier changed file mode inside clone")


def _verify_clone_targets(clone_dir: Path, clean_state: Mapping[str, tuple[bytes, int]]) -> None:
    for relative, (expected_bytes, expected_mode) in clean_state.items():
        _verify_clone_target(clone_dir / relative, relative, expected_bytes, expected_mode)


def _run_tiers(
    tiers: Mapping[str, list[str]],
    clone_dir: Path,
    clone_env: Mapping[str, str],
    snapshot: OriginSnapshot,
    clean_state: Mapping[str, tuple[bytes, int]],
) -> dict[str, TierResult]:
    results: dict[str, TierResult] = {}
    for name, command in tiers.items():
        verify_origin_unchanged(snapshot)
        _verify_clone_targets(clone_dir, clean_state)
        _release_db_stack_before_e2e(name, command, clone_dir, clone_env)
        results[name] = run_tier(command, cwd=clone_dir, env=clone_env)
        verify_origin_unchanged(snapshot)
        _verify_clone_targets(clone_dir, clean_state)
    return results


def _measure_one_in_clone(
    entry: dict[str, Any],
    tiers: Mapping[str, list[str]],
    clone_dir: Path,
    clone_env: Mapping[str, str],
    snapshot: OriginSnapshot,
    clean_state: Mapping[str, tuple[bytes, int]],
) -> dict[str, TierResult]:
    relative: str = entry["file"]
    clone_target = clone_dir / relative
    original_bytes, original_mode = clean_state[relative]
    verify_origin_unchanged(snapshot)
    _verify_clone_target(clone_target, relative, original_bytes, original_mode)
    original_text = original_bytes.decode("utf-8")
    if original_text.count(entry["find"]) != 1:
        raise MutationConflictError(f"{relative}: anchor no longer matches uniquely in clone")
    mutated_bytes = original_text.replace(entry["find"], entry["replace"], 1).encode("utf-8")

    try:
        clone_target.write_bytes(mutated_bytes)
        os.chmod(clone_target, original_mode)
        expected = {**clean_state, relative: (mutated_bytes, original_mode)}
        return _run_tiers(tiers, clone_dir, clone_env, snapshot, expected)
    finally:
        if clone_target.parent.is_dir():
            if clone_target.is_symlink():
                clone_target.unlink()
            clone_target.write_bytes(original_bytes)
            os.chmod(clone_target, original_mode)


def _write_json_atomic_exclusive(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def _display_path(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT_DIR))
    except ValueError:
        return str(path)


# Name the cheapest tier that caught the defect.
def verdict(results: dict[str, TierResult]) -> str:
    # A catch is usable only when every tier produced a conclusive result.
    for name, result in results.items():
        if result.state not in {"green", "red"}:
            return f"inconclusive:{name}"
    return next(
        (f"caught:{name}" for name, result in results.items() if result.state == "red"), "missed"
    )


# Name the defects this run catches later, or not at all, compared with the baseline.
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


def _short(test_id: str) -> str:
    return test_id.split("::")[-1].split("[")[0]


def _raise_interrupt(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


def _unique_output_name(subject: str, suffix: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{subject}-{stamp}-{os.getpid()}-{uuid.uuid4().hex[:8]}{suffix}"


# Measure the selected defects in an isolated clone and report each against the catalogue's baseline.
# Returns: 0 when measured with no lost catch, 1 when a defect is caught later or not at all
# compared with the baseline, 2 when preconditions fail, source state changes, a tier or cleanup
# fails, or the run is interrupted.
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalogue", type=Path, default=DEFAULT_CATALOGUE)
    parser.add_argument("--only", nargs="+", metavar="ID", help="measure only these defects")
    parser.add_argument(
        "--record",
        action="store_true",
        help=(
            "write a complete candidate baseline catalogue to "
            "logs/mutations/<unique>.candidate.json without modifying the input catalogue"
        ),
    )
    args = parser.parse_args([] if argv is None else argv)
    prev_sigterm = signal.signal(signal.SIGTERM, _raise_interrupt)
    try:
        return _run_main(args)
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)


def _valid_catalogue(catalogue: dict[str, Any]) -> bool:
    tiers = catalogue.get("tiers")
    entries = catalogue.get("mutations")
    if not isinstance(tiers, dict) or not tiers or not isinstance(entries, list) or not entries:
        return False
    for name, cmd in tiers.items():
        if (
            not name
            or not isinstance(cmd, list)
            or not cmd
            or not all(isinstance(arg, str) for arg in cmd)
        ):
            return False
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not all(
            isinstance(entry.get(k), str) for k in ("id", "file", "find", "replace")
        ):
            return False
        if (
            not entry["id"]
            or entry["id"] in seen
            or not entry["find"]
            or entry["find"] == entry["replace"]
        ):
            return False
        seen.add(entry["id"])
    return isinstance(catalogue.get("subject"), str) and bool(catalogue["subject"])


def _run_main(args: argparse.Namespace) -> int:
    catalogue_path = args.catalogue.resolve()
    if not _is_regular_file(catalogue_path):
        print(f"not measuring:\n  catalogue is missing or not a regular file: {catalogue_path}")
        return 2
    try:
        catalogue_bytes = catalogue_path.read_bytes()
        catalogue = json.loads(catalogue_bytes.decode("utf-8"))
    except (OSError, ValueError) as exc:
        print(f"not measuring:\n  cannot read catalogue {catalogue_path}: {exc}")
        return 2

    if not isinstance(catalogue, dict) or not _valid_catalogue(catalogue):
        print("not measuring: expected named tiers and mutations with unique IDs and valid anchors")
        return 2
    tiers: dict[str, list[str]] = catalogue["tiers"]
    selected = [
        entry for entry in catalogue["mutations"] if not args.only or entry["id"] in args.only
    ]
    unknown = set(args.only or ()) - {entry["id"] for entry in selected}
    if unknown:
        print(f"unknown defect ids: {', '.join(sorted(unknown))}")
        return 2

    snapshot, problems = capture_origin_snapshot(selected, catalogue_path, catalogue_bytes)
    if problems or snapshot is None:
        print("not measuring:\n  " + "\n  ".join(problems))
        return 2

    try:
        clone_root, clone_dir = _create_isolated_clone(ROOT_DIR, snapshot.head)
    except RuntimeError as exc:
        print(f"not measuring:\n  {exc}")
        return 2

    clone_env = _clone_env(clone_dir)
    db_proj, e2e_proj = _clone_compose_projects(clone_dir)
    print(
        f"isolated clone: {clone_dir} (docker projects: {db_proj}, {e2e_proj})",
        flush=True,
    )

    cleaned = False
    cleanup_errors: list[str] = []
    observed: dict[str, dict[str, Any]] = {}
    after: dict[str, TierResult] = {}
    baseline: dict[str, Any] = catalogue.get("baseline", {}).get("results", {})
    early_exit: int | None = None

    docker_started_online = False
    try:
        docker_started_online = _docker_online(clone_dir, clone_env)
        prep_error = _prepare_clone_environment(clone_dir, clone_env, list(snapshot.targets))
        if prep_error is not None:
            print(f"not measuring:\n  {prep_error}")
            early_exit = 2
        else:
            clean_state = {
                rel: (
                    (clone_dir / rel).read_bytes(),
                    stat.S_IMODE((clone_dir / rel).lstat().st_mode),
                )
                for rel in snapshot.targets
            }
            control = _run_tiers(tiers, clone_dir, clone_env, snapshot, clean_state)
            for name, result in control.items():
                detail = (
                    f" ({result.first_error})"
                    if result.state != "green" and result.first_error
                    else ""
                )
                print(f"control {name}: {result.state} in {result.seconds} s{detail}")
            if any(result.state != "green" for result in control.values()):
                early_exit = 2
            else:
                for entry in selected:
                    results = _measure_one_in_clone(
                        entry, tiers, clone_dir, clone_env, snapshot, clean_state
                    )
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
                        f"{entry['id']:38s} {outcome:15s} "
                        f"{', '.join(dict.fromkeys(names))[:110]}{change}"
                    )
                after = _run_tiers(tiers, clone_dir, clone_env, snapshot, clean_state)
                for name, result in after.items():
                    print(f"control after {name}: {result.state} in {result.seconds} s")
                verify_origin_unchanged(snapshot)
    except MutationConflictError as exc:
        print(f"mutation conflict: {exc}")
        early_exit = 2
    except KeyboardInterrupt:
        print("interrupted during mutation run")
        early_exit = 2
    finally:
        cleanup_errors = _cleanup_clone(clone_root, clone_dir, clone_env, docker_started_online)
        cleaned = True
        for err in cleanup_errors:
            print(f"cleanup error: {err}")

    if early_exit is not None:
        if observed or cleanup_errors:
            diag_path = REPORT_DIR / _unique_output_name(catalogue["subject"], ".json")
            _write_json_atomic_exclusive(
                diag_path,
                {
                    "commit": snapshot.head,
                    "status": "aborted",
                    "results": observed,
                    "cleanup_errors": cleanup_errors,
                },
            )
            print(f"report: {_display_path(diag_path)}")
        return early_exit

    assert cleaned
    report_path = REPORT_DIR / _unique_output_name(catalogue["subject"], ".json")
    report_payload: dict[str, Any] = {
        "commit": snapshot.head,
        "results": observed,
        "cleanup_errors": cleanup_errors,
    }
    _write_json_atomic_exclusive(report_path, report_payload)

    counts = {"caught:" + name: 0 for name in tiers} | {"missed": 0}
    for item in observed.values():
        counts[item["verdict"]] = counts.get(item["verdict"], 0) + 1
    print("total: " + ", ".join(f"{key} {value}" for key, value in counts.items()))
    print(f"report: {_display_path(report_path)}")

    worse = regressions(baseline, observed, list(tiers))
    for defect, (before, now) in worse.items():
        print(f"REGRESSION {defect}: {before} -> {now}")
    inconclusive = [
        defect for defect, item in observed.items() if item["verdict"].startswith("inconclusive:")
    ]
    for defect in inconclusive:
        print(f"INCONCLUSIVE {defect}: {observed[defect]['verdict']}")
    unfit = [name for name, result in after.items() if result.state != "green"]

    if args.record and not worse and not inconclusive and not unfit and not cleanup_errors:
        try:
            verify_origin_unchanged(snapshot)
        except MutationConflictError as exc:
            print(f"mutation conflict: {exc}")
            return 2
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
        candidate = dict(catalogue)
        candidate["baseline"] = {"commit": snapshot.head, "results": dict(baseline) | compact}
        candidate_path = REPORT_DIR / _unique_output_name(catalogue["subject"], ".candidate.json")
        _write_json_atomic_exclusive(candidate_path, candidate)
        print(
            f"baseline candidate written to {_display_path(candidate_path)} (commit {snapshot.head})"
        )
    elif args.record:
        why = [
            "the run lost catches the baseline has" if worse else "",
            f"{len(inconclusive)} defect(s) inconclusive" if inconclusive else "",
            f"the clean code is no longer green: {', '.join(unfit)}" if unfit else "",
            "clone cleanup failed" if cleanup_errors else "",
        ]
        print("baseline candidate NOT written: " + "; ".join(reason for reason in why if reason))

    if inconclusive or unfit or cleanup_errors:
        return 2
    return 1 if worse else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
