# FILE: tests/template/test_run_mutations.py
# SUMMARY: Behavioural tests for the isolated-clone mutation runner, conflict detection, and --record candidates.

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scripts import run_mutations


# Catch a stranded anchor in CI before a mutation run discovers it late.
@pytest.mark.unit
def test_catalogue_anchors_each_match_once() -> None:
    catalogue = json.loads(run_mutations.DEFAULT_CATALOGUE.read_text(encoding="utf-8"))
    entries = catalogue["mutations"] if isinstance(catalogue, dict) else catalogue
    for entry in entries:
        source = (run_mutations.ROOT_DIR / entry["file"]).read_text(encoding="utf-8")
        assert source.count(entry["find"]) == 1, entry["id"]


# A tier's pytest must never collect tests/template, which pins shipped file digests.
@pytest.mark.unit
def test_a_tier_runs_no_test_from_tests_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for directory, body in (("app", "pass"), ("template", "assert False")):
        (tmp_path / "tests" / directory).mkdir(parents=True)
        (tmp_path / "tests" / directory / f"test_{directory}.py").write_text(
            f"def test_it() -> None:\n    {body}\n", encoding="utf-8"
        )
    monkeypatch.setattr(run_mutations, "ROOT_DIR", tmp_path)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)

    result = run_mutations.run_tier(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/app",
            "tests/template",
        ]
    )

    assert (result.state, result.failed) == ("green", [])


def _git_cmd(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def _init_fake_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes]
) -> Path:
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_cmd(repo, "init", "-q")
    # Preserve the fixture's exact bytes regardless of the developer's autocrlf setting.
    _git_cmd(repo, "config", "core.autocrlf", "false")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    _git_cmd(repo, "add", *files.keys())
    _git_cmd(repo, "commit", "-qm", "base")
    return repo


def _index_stage(repo: Path, rel: str) -> str:
    return _git_cmd(repo, "ls-files", "--stage", "--", rel).stdout.strip()


def _write_catalogue(
    path: Path,
    mutations: list[dict[str, str]],
    tiers: dict[str, list[str]],
    baseline_results: dict[str, Any] | None = None,
) -> Path:
    results = (
        baseline_results
        if baseline_results is not None
        else {m["id"]: {"verdict": "caught:fast"} for m in mutations}
    )
    path.write_text(
        json.dumps(
            {
                "subject": "fake",
                "about": "keep-this-field",
                "tiers": tiers,
                "mutations": mutations,
                "baseline": {"commit": "old", "results": results},
            }
        ),
        encoding="utf-8",
    )
    return path


# Synthetic tier running in the isolated clone cwd: reads code.py from cwd and tracks runs outside.
_TIER = """
import pathlib, sys, time
state_dir, scenario = pathlib.Path(sys.argv[1]), sys.argv[2]
runs = state_dir / "runs"
count = int(runs.read_text()) + 1 if runs.exists() else 1
runs.write_text(str(count))
mutated = "broken" in pathlib.Path("code.py").read_text(encoding="utf-8")
if scenario == "final_control_red" and count == 3:
    mutated, scenario = True, "assertion"
if scenario == "regression" and mutated:
    sys.exit(0)
if not mutated:
    sys.exit(0)
if scenario in ("assertion", "final_control_red"):
    print("FAILED tests/test_code.py::test_it - assert 1 == 2")
    sys.exit(1)
if scenario == "setup_error":
    print("ERROR tests/test_code.py::test_it - psycopg.OperationalError: connection refused")
    sys.exit(1)
if scenario == "failed_and_error":
    print("FAILED tests/test_code.py::test_it - assert 1 == 2")
    print("ERROR tests/test_db.py::test_row - psycopg.OperationalError: connection refused")
    sys.exit(1)
if scenario == "infrastructure":
    print("Cannot connect to the Docker daemon at unix:///var/run/docker.sock")
    sys.exit(2)
time.sleep(30)
"""


@pytest.mark.unit
@pytest.mark.parametrize(
    ("scenario", "exit_code"),
    [
        ("assertion", 0),
        ("regression", 1),
        ("late_setup_error", 2),
        ("late_timeout", 2),
        ("setup_error", 2),
        ("failed_and_error", 2),
        ("infrastructure", 2),
        ("timeout", 2),
        ("final_control_red", 2),
    ],
)
def test_only_a_failed_test_is_a_catch_and_record_writes_unique_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, exit_code: int
) -> None:
    repo = _init_fake_repo(tmp_path, monkeypatch, {"code.py": b"ok = True\n"})
    head = _git_cmd(repo, "rev-parse", "HEAD").stdout.strip()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    command = [sys.executable, "-c", _TIER, str(state_dir)]
    tiers = {"fast": [*command, scenario]}
    if scenario.startswith("late_"):
        tiers = {"fast": [*command, "assertion"], "second": [*command, scenario[5:]]}
    catalogue = _write_catalogue(
        tmp_path / "catalogue.json",
        [
            {"id": "d", "file": "code.py", "find": "ok = True", "replace": "broken"},
            {"id": "keep", "file": "code.py", "find": "ok = True", "replace": "other"},
        ],
        tiers,
        {
            "d": {"verdict": "caught:fast"},
            "keep": {"verdict": "missed", "caught_by": {}},
        },
    )
    recorded = catalogue.read_bytes()
    reports = repo / "logs" / "mutations"
    monkeypatch.setattr(run_mutations, "ROOT_DIR", repo)
    monkeypatch.setattr(run_mutations, "REPORT_DIR", reports)
    monkeypatch.setattr(run_mutations, "TIER_TIMEOUT_SECONDS", 2)

    code = run_mutations.main(["--catalogue", str(catalogue), "--only", "d", "--record"])

    assert code == exit_code
    assert catalogue.read_bytes() == recorded
    candidates = sorted(reports.glob("*.candidate.json"))
    if exit_code == 0:
        assert len(candidates) == 1
        data = json.loads(candidates[0].read_text(encoding="utf-8"))
        assert data["about"] == "keep-this-field"
        assert data["baseline"]["commit"] == head
        assert data["baseline"]["results"]["d"] == {
            "verdict": "caught:fast",
            "caught_by": {"fast": ["test_it"]},
        }
        assert data["baseline"]["results"]["keep"] == {"verdict": "missed", "caught_by": {}}

        # A second immediate --record run creates a distinct candidate file without overwriting.
        code2 = run_mutations.main(["--catalogue", str(catalogue), "--only", "d", "--record"])
        assert code2 == 0
        candidates2 = sorted(reports.glob("*.candidate.json"))
        assert len(candidates2) == 2 and candidates2[0] != candidates2[1]
        assert catalogue.read_bytes() == recorded
    else:
        assert candidates == []


@pytest.mark.unit
def test_clean_detached_run_preserves_crlf_mode_and_unselected_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig_a = b"v = 1\r\nline = 2\r\n"
    orig_b = b"x = 1\n"
    repo = _init_fake_repo(tmp_path, monkeypatch, {"a.py": orig_a, "b.py": orig_b})
    target_a, target_b = repo / "a.py", repo / "b.py"
    os.chmod(target_a, 0o755)
    _git_cmd(repo, "commit", "-qam", "mode")
    # Detach HEAD to confirm local detached commits clone without a remote.
    head = _git_cmd(repo, "rev-parse", "HEAD").stdout.strip()
    _git_cmd(repo, "checkout", "--detach", "-q", head)

    # Unselected b.py has a local edit, mode change, and a legacy backup that must stay untouched.
    backup_b = target_b.with_name("b.py" + run_mutations.BACKUP_SUFFIX)
    backup_b.write_bytes(orig_b)
    target_b.write_bytes(b"x = 99\n")
    os.chmod(target_b, 0o750)

    tier_script = (
        "from pathlib import Path; import sys\n"
        "raw = Path('a.py').read_bytes()\n"
        "assert b'\\r\\n' in raw\n"
        "if b'v = 2' in raw:\n"
        "    print('FAILED tests/t.py::test_a - boom'); sys.exit(1)\n"
    )
    cat = _write_catalogue(
        repo / "catalogue.json",
        [
            {"id": "mut_a", "file": "a.py", "find": "v = 1", "replace": "v = 2"},
            {"id": "mut_b", "file": "b.py", "find": "x = 1", "replace": "x = 2"},
        ],
        {"fast": [sys.executable, "-c", tier_script]},
    )
    index_before = _index_stage(repo, "a.py")
    reports = repo / "logs" / "mutations"
    monkeypatch.setattr(run_mutations, "ROOT_DIR", repo)
    monkeypatch.setattr(run_mutations, "REPORT_DIR", reports)

    rc = run_mutations.main(["--catalogue", str(cat), "--only", "mut_a", "--record"])
    assert rc == 0
    assert target_a.read_bytes() == orig_a
    assert stat.S_IMODE(target_a.lstat().st_mode) == 0o755
    assert _index_stage(repo, "a.py") == index_before
    assert target_b.read_bytes() == b"x = 99\n"
    assert stat.S_IMODE(target_b.lstat().st_mode) == 0o750
    assert backup_b.read_bytes() == orig_b
    (cand,) = reports.glob("*.candidate.json")
    assert json.loads(cand.read_text(encoding="utf-8"))["baseline"]["commit"] == head


@pytest.mark.unit
@pytest.mark.parametrize(
    "case",
    [
        "legacy_backup",
        "meta_without_backup",
        "stray_check_temp",
        "stray_restore_temp",
        "dirty_target",
        "staged_index",
        "unmerged_index",
        "missing_target",
        "abs_path",
        "traversal_path",
        "symlink_target",
    ],
)
def test_preflight_conflicts_and_unsafe_paths_stop_with_code_2_and_preserve_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    orig = b"v = 1\n"
    repo = _init_fake_repo(tmp_path, monkeypatch, {"code.py": orig, "other.py": b"y = 1\n"})
    target = repo / "code.py"
    marker = tmp_path / "tier_ran"
    target_field = "code.py"
    preserved_extra: Path | None = None

    if case == "legacy_backup":
        preserved_extra = target.with_name("code.py" + run_mutations.BACKUP_SUFFIX)
        preserved_extra.write_bytes(orig)
        target.write_bytes(b"v = 7\n")
    elif case == "meta_without_backup":
        preserved_extra = target.with_name("code.py" + run_mutations.META_SUFFIX)
        preserved_extra.write_text("{}", encoding="utf-8")
    elif case == "stray_check_temp":
        preserved_extra = target.with_name("code.py.mutation-check-1-abcd")
        preserved_extra.write_bytes(b"v = 2\n")
    elif case == "stray_restore_temp":
        preserved_extra = target.with_name("code.py.mutation-restore-1-abcd")
        preserved_extra.write_bytes(orig)
    elif case == "dirty_target":
        target.write_bytes(b"v = 7\n")
    elif case == "staged_index":
        target.write_bytes(b"v = 7\n")
        _git_cmd(repo, "add", "code.py")
    elif case == "unmerged_index":
        blob_a = _git_cmd(repo, "hash-object", "-w", "code.py").stdout.strip()
        index_info = f"100644 {blob_a} 1\tcode.py\n100644 {blob_a} 2\tcode.py\n"
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(
            ["git", "-C", str(repo), "update-index", "--index-info"],
            input=index_info,
            text=True,
            env=env,
            check=True,
        )
    elif case == "missing_target":
        target.unlink()
    elif case == "abs_path":
        target_field = str(target)
    elif case == "traversal_path":
        target_field = "../repo/code.py"
    elif case == "symlink_target":
        target.unlink()
        target.symlink_to(repo / "other.py")

    cat = _write_catalogue(
        tmp_path / "catalogue.json",
        [{"id": "other_mut", "file": target_field, "find": "v = 1", "replace": "v = 2"}],
        {
            "fast": [
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(marker)!r}).touch()",
            ]
        },
    )
    target_before = target.read_bytes() if target.exists() and not target.is_symlink() else None
    extra_before = preserved_extra.read_bytes() if preserved_extra is not None else None
    cat_before = cat.read_bytes()
    reports = repo / "logs" / "mutations"
    monkeypatch.setattr(run_mutations, "ROOT_DIR", repo)
    monkeypatch.setattr(run_mutations, "REPORT_DIR", reports)

    rc = run_mutations.main(["--catalogue", str(cat), "--record"])
    assert rc == 2
    assert not marker.exists()
    assert not list(reports.glob("*.candidate.json"))
    assert cat.read_bytes() == cat_before
    if target_before is not None:
        assert target.read_bytes() == target_before
    if preserved_extra is not None:
        assert preserved_extra.read_bytes() == extra_before


@pytest.mark.unit
@pytest.mark.parametrize(
    "phase",
    [
        "before_control",
        "during_mutation",
        "before_final",
        "head_changed",
        "index_changed",
        "target_deleted",
        "second_file_edited",
        "clone_tampered",
    ],
)
def test_midrun_edits_via_open_fd_and_clone_tampering_abort_without_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    repo = _init_fake_repo(tmp_path, monkeypatch, {"a.py": b"v = 1\r\n", "b.py": b"b = 1\n"})
    target_a, target_b = repo / "a.py", repo / "b.py"
    tier_script = (
        "from pathlib import Path; import sys\n"
        "if b'v = 2' in Path('a.py').read_bytes():\n"
        "    print('FAILED tests/t.py::test_a - caught'); sys.exit(1)\n"
    )
    cat = _write_catalogue(
        tmp_path / "cat.json",
        [
            {"id": "m1", "file": "a.py", "find": "v = 1", "replace": "v = 2"},
            {"id": "m2", "file": "b.py", "find": "b = 1", "replace": "b = 2"},
        ],
        {"fast": [sys.executable, "-c", tier_script]},
    )
    cat_before = cat.read_bytes()
    reports = repo / "logs" / "mutations"
    monkeypatch.setattr(run_mutations, "ROOT_DIR", repo)
    monkeypatch.setattr(run_mutations, "REPORT_DIR", reports)

    real_run_tier = run_mutations.run_tier
    calls = 0

    with target_a.open("r+b") as editor:

        def save_via_fd(data: bytes) -> None:
            editor.seek(0)
            editor.write(data)
            editor.truncate()
            editor.flush()
            os.fsync(editor.fileno())

        def hook(
            command: Any, *, cwd: Path | None = None, env: Any = None
        ) -> run_mutations.TierResult:
            nonlocal calls
            calls += 1
            if phase == "before_control" and calls == 1:
                save_via_fd(b"v = 7\r\n")
            elif phase == "during_mutation" and calls == 2:
                save_via_fd(b"v = 8\r\n")
            elif phase == "before_final" and calls == 4:
                save_via_fd(b"v = 9\r\n")
            elif phase == "head_changed" and calls == 2:
                (repo / "extra.txt").write_text("n\n", encoding="utf-8")
                _git_cmd(repo, "add", "extra.txt")
                _git_cmd(repo, "commit", "-qm", "move head")
            elif phase == "index_changed" and calls == 2:
                target_a.write_bytes(b"v = 7\r\n")
                _git_cmd(repo, "add", "a.py")
            elif phase == "target_deleted" and calls == 2:
                target_a.unlink()
            elif phase == "second_file_edited" and calls == 2:
                target_b.write_bytes(b"b = 9\n")
            elif phase == "clone_tampered" and calls == 2 and cwd is not None:
                (cwd / "a.py").write_bytes(b"v = 99\r\n")
            return real_run_tier(command, cwd=cwd, env=env)

        monkeypatch.setattr(run_mutations, "run_tier", hook)
        rc = run_mutations.main(["--catalogue", str(cat), "--record"])

    assert rc == 2
    assert cat.read_bytes() == cat_before
    assert not list(reports.glob("*.candidate.json"))
    if phase == "before_control":
        assert target_a.read_bytes() == b"v = 7\r\n"
    elif phase == "during_mutation":
        assert target_a.read_bytes() == b"v = 8\r\n"
    elif phase == "before_final":
        assert target_a.read_bytes() == b"v = 9\r\n"
    elif phase == "target_deleted":
        assert not target_a.exists()
    elif phase == "second_file_edited":
        assert target_b.read_bytes() == b"b = 9\n"


@pytest.mark.unit
@pytest.mark.parametrize("stop_call", [1, 2, 3])
def test_interrupted_runs_leave_origin_clean_and_reruns_reproduce_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_call: int
) -> None:
    orig = b"v = 1\n"
    repo = _init_fake_repo(tmp_path, monkeypatch, {"code.py": orig})
    tier_script = (
        "from pathlib import Path; import sys\n"
        "if b'v = 2' in Path('code.py').read_bytes():\n"
        "    print('FAILED tests/t.py::test_x - caught'); sys.exit(1)\n"
    )
    cat = _write_catalogue(
        tmp_path / "cat.json",
        [{"id": "one", "file": "code.py", "find": "v = 1", "replace": "v = 2"}],
        {"fast": [sys.executable, "-c", tier_script]},
    )
    reports = repo / "logs" / "mutations"
    monkeypatch.setattr(run_mutations, "ROOT_DIR", repo)
    monkeypatch.setattr(run_mutations, "REPORT_DIR", reports)

    real_run_tier = run_mutations.run_tier
    calls = 0

    def sigterm_on_call(
        command: Any, *, cwd: Path | None = None, env: Any = None
    ) -> run_mutations.TierResult:
        nonlocal calls
        calls += 1
        if calls == stop_call:
            os.kill(os.getpid(), signal.SIGTERM)
        return real_run_tier(command, cwd=cwd, env=env)

    monkeypatch.setattr(run_mutations, "run_tier", sigterm_on_call)
    rc = run_mutations.main(["--catalogue", str(cat), "--record"])
    assert rc == 2
    assert (repo / "code.py").read_bytes() == orig
    assert not list(reports.glob("*.candidate.json"))

    monkeypatch.setattr(run_mutations, "run_tier", real_run_tier)
    for _ in range(2):
        assert run_mutations.main(["--catalogue", str(cat)]) == 0
        assert (repo / "code.py").read_bytes() == orig


@pytest.mark.unit
def test_oserror_cleanup_failure_and_distinct_db_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Command launch failure (OSError) is inconclusive, never a catch.
    bad_result = run_mutations.run_tier(["/nonexistent/mayak-mutation-binary"])
    assert bad_result.state == "inconclusive" and bad_result.failed == []

    # Distinct clone paths yield distinct Docker/DB projects so concurrent runs never share a DB.
    proj_a = run_mutations._clone_compose_projects(tmp_path / "clone-a")
    proj_b = run_mutations._clone_compose_projects(tmp_path / "clone-b")
    assert proj_a[0] != proj_b[0] and proj_a[1] != proj_b[1]

    # Cleanup failure is reflected in the written report and blocks --record candidate output.
    repo = _init_fake_repo(tmp_path, monkeypatch, {"code.py": b"v = 1\n"})
    tier_script = (
        "from pathlib import Path; import sys\n"
        "if b'v = 2' in Path('code.py').read_bytes():\n"
        "    print('FAILED tests/t.py::test_x - caught'); sys.exit(1)\n"
    )
    cat = _write_catalogue(
        tmp_path / "cat.json",
        [{"id": "one", "file": "code.py", "find": "v = 1", "replace": "v = 2"}],
        {"fast": [sys.executable, "-c", tier_script]},
    )
    reports = repo / "logs" / "mutations"
    monkeypatch.setattr(run_mutations, "ROOT_DIR", repo)
    monkeypatch.setattr(run_mutations, "REPORT_DIR", reports)

    real_cleanup = run_mutations._cleanup_clone

    def failing_cleanup(
        clone_root: Path, clone_dir: Path, clone_env: Any, online: bool
    ) -> list[str]:
        real_cleanup(clone_root, clone_dir, clone_env, online)
        return ["simulated clone teardown failure"]

    monkeypatch.setattr(run_mutations, "_cleanup_clone", failing_cleanup)
    rc = run_mutations.main(["--catalogue", str(cat), "--record"])
    assert rc == 2
    assert not list(reports.glob("*.candidate.json"))
    (report_file,) = reports.glob("fake-*.json")
    payload = json.loads(report_file.read_text(encoding="utf-8"))
    assert payload["cleanup_errors"] == ["simulated clone teardown failure"]


@pytest.mark.unit
@pytest.mark.parametrize("case", ["empty", "duplicate"])
def test_invalid_catalogue_stops_before_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    item = {"id": "d", "file": "code.py", "find": "ok", "replace": "broken"}
    cat = _write_catalogue(
        tmp_path / "entries.json",
        [item] if case == "empty" else [item, item],
        {} if case == "empty" else {"fast": [sys.executable]},
    )

    def unexpected(*args: object) -> None:
        pytest.fail("invalid catalogue reached Git preflight")

    monkeypatch.setattr(run_mutations, "capture_origin_snapshot", unexpected)
    assert run_mutations.main(["--catalogue", str(cat), "--record"]) == 2


@pytest.mark.unit
@pytest.mark.parametrize("unavailable", [True, False])
def test_cleanup_handles_volume_only_and_inspection_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unavailable: bool
) -> None:
    compose = tmp_path / "compose.yaml"
    compose.touch()
    calls = []

    def cli(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd[1])
        return subprocess.CompletedProcess(
            cmd, int(unavailable), "id" if cmd[1] == "volume" else "", "offline"
        )

    monkeypatch.setattr(run_mutations.subprocess, "run", cli)
    error = run_mutations._teardown_compose_stack("fixture", [compose], tmp_path, {})
    if unavailable:
        assert error and "offline" in error and "compose" not in calls
    else:
        assert error is None and calls == ["ps", "network", "volume", "compose"]


@pytest.mark.unit
@pytest.mark.parametrize("online_at_start", [False, True])
def test_local_only_cleanup_distinguishes_daemon_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, online_at_start: bool
) -> None:
    root = tmp_path / "disposable"
    clone = root / "repo"
    (clone / "tests/db").mkdir(parents=True)
    (clone / "tests/db/docker-compose.yml").touch()
    monkeypatch.setattr(run_mutations, "_docker_online", lambda *_: False)
    monkeypatch.setattr(run_mutations, "_teardown_compose_stack", lambda *_: "offline")
    errors = run_mutations._cleanup_clone(root, clone, {}, online_at_start)
    assert bool(errors) == online_at_start
    assert not root.exists()


def test_cleanup_targets_the_actual_functional_project() -> None:
    root = run_mutations.ROOT_DIR
    observed = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "from scripts.run_all_tests import functional_compose_project; print(functional_compose_project())",
        ],
        env=run_mutations._clone_env(root),
        cwd=root,
        text=True,
    )
    assert observed.strip() == run_mutations._clone_compose_projects(root)[1]


def test_mutations_can_copy_a_shallow_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _init_fake_repo(tmp_path, monkeypatch, {"code.py": b"x = 1\n"})
    _git_cmd(repo, "commit", "-qm", "second", "--allow-empty")
    source = tmp_path / "shallow"
    _git_cmd(repo, "clone", "--no-local", "--depth=1", str(repo), str(source))
    assert _git_cmd(source, "rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    head = _git_cmd(source, "rev-parse", "HEAD").stdout.strip()
    root, clone = run_mutations._create_isolated_clone(source, head)
    try:
        assert (clone / "code.py").read_bytes() == b"x = 1\n"
        assert _git_cmd(clone, "rev-parse", "HEAD").stdout.strip() == head
    finally:
        assert not run_mutations._cleanup_clone(root, clone, {}, False)
