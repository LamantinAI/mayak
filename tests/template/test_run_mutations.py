# FILE: tests/template/test_run_mutations.py
# SUMMARY: The mutation runner measures the vertical's tests, not the template's checks of its files.

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import run_mutations


# A merge upstream of the vertical can rewrite the anchor text an entry mutates (PR #24 did, to
# health.py) without breaking anything the fast gate runs — run_mutations.py is not on the CI
# critical path. Catching a stranded anchor here, in the suite CI does run, is what makes that
# visible instead of silently turning "not measuring" the next time the catalogue actually runs.
@pytest.mark.unit
def test_catalogue_anchors_each_match_once() -> None:
    catalogue = json.loads(run_mutations.DEFAULT_CATALOGUE.read_text(encoding="utf-8"))
    entries = catalogue["mutations"] if isinstance(catalogue, dict) else catalogue
    for entry in entries:
        source = (run_mutations.ROOT_DIR / entry["file"]).read_text(encoding="utf-8")
        assert source.count(entry["find"]) == 1, entry["id"]


# The manifest test in tests/template fails on any byte a defect changes, and on 2026-09-24 a run
# credited it with every catch. A tier's pytest gets tests/template on its command line, as
# run_all_tests.py passes it, and must still not run a test from there.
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


# One tier of a fake repository: green on the clean code, and on the mutated code whatever the
# scenario says. It counts its runs, so the third — the final control — can be the one that fails.
_TIER = """
import pathlib, sys, time
root, scenario = pathlib.Path(sys.argv[1]), sys.argv[2]
runs = root / "runs"
count = int(runs.read_text()) + 1 if runs.exists() else 1
runs.write_text(str(count))
mutated = "broken" in (root / "code.py").read_text()
if scenario == "final_control_red" and count == 3:
    mutated, scenario = True, "assertion"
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


# Until 2026-09-28 any red tier was a catch — a fixture that could not reach its database, a
# Docker daemon that was down — and --record wrote the baseline before reading the final control.
# Only a test body that failed is a catch; everything else is inconclusive, exits 2 and leaves the
# baseline byte for byte, the one file a later run is judged against.
@pytest.mark.unit
@pytest.mark.parametrize(
    ("scenario", "exit_code"),
    [
        ("assertion", 0),
        ("setup_error", 2),
        ("failed_and_error", 2),
        ("infrastructure", 2),
        ("timeout", 2),
        ("final_control_red", 2),
    ],
)
def test_only_a_failed_test_is_a_catch_and_only_a_whole_run_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str, exit_code: int
) -> None:
    # Under the pre-commit hook git exports GIT_DIR and GIT_INDEX_FILE, and every git call below —
    # the test's and the runner's — would then commit into the repository being committed.
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    (tmp_path / "code.py").write_text("ok = True\n", encoding="utf-8")
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", "-c"]
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run([*git, "core.hooksPath=/dev/null", "add", "code.py"], check=True)
    subprocess.run([*git, "core.hooksPath=/dev/null", "commit", "-qm", "c"], check=True)
    catalogue = tmp_path / "catalogue.json"
    catalogue.write_text(
        json.dumps(
            {
                "subject": "fake",
                "tiers": {"fast": [sys.executable, "-c", _TIER, str(tmp_path), scenario]},
                "mutations": [
                    {"id": "d", "file": "code.py", "find": "ok = True", "replace": "broken"}
                ],
                "baseline": {"commit": "old", "results": {"d": {"verdict": "caught:fast"}}},
            }
        ),
        encoding="utf-8",
    )
    recorded = catalogue.read_bytes()
    monkeypatch.setattr(run_mutations, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(run_mutations, "REPORT_DIR", tmp_path / "reports")
    monkeypatch.setattr(run_mutations, "TIER_TIMEOUT_SECONDS", 2)

    code = run_mutations.main(["--catalogue", str(catalogue), "--record"])

    assert code == exit_code
    if exit_code == 0:
        written = json.loads(catalogue.read_text(encoding="utf-8"))["baseline"]["results"]["d"]
        assert written == {"verdict": "caught:fast", "caught_by": {"fast": ["test_it"]}}
    else:
        assert catalogue.read_bytes() == recorded


def _init_fake_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, bytes]
) -> None:
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    git = [
        "git",
        "-C",
        str(tmp_path),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "-c",
        "core.hooksPath=/dev/null",
    ]
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    subprocess.run([*git, "add", *files.keys()], check=True)
    subprocess.run([*git, "commit", "-qm", "base"], check=True)


def _index_blob(repo: Path, rel: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", f":{rel}"], text=True
    ).strip()


def _write_simple_catalogue(
    repo: Path,
    mutations: list[dict[str, str]],
    tier_cmd: list[str],
) -> Path:
    cat = repo / "catalogue.json"
    cat.write_text(
        json.dumps(
            {
                "subject": "fake",
                "tiers": {"fast": tier_cmd},
                "mutations": mutations,
                "baseline": {
                    "commit": "old",
                    "results": {m["id"]: {"verdict": "caught:fast"} for m in mutations},
                },
            }
        ),
        encoding="utf-8",
    )
    return cat


@pytest.mark.unit
def test_clean_run_preserves_crlf_and_mode_and_only_leaves_other_files_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat

    orig_a = b"v = 1\r\nline = 2\r\n"
    orig_b = b"x = 1\n"
    _init_fake_repo(tmp_path, monkeypatch, {"a.py": orig_a, "b.py": orig_b})
    target_a = tmp_path / "a.py"
    target_b = tmp_path / "b.py"
    os.chmod(target_a, 0o755)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-qam",
            "mode",
        ],
        check=True,
    )
    # Put an unowned backup and edit on b.py outside --only selection.
    backup_b = target_b.with_name("b.py" + run_mutations.BACKUP_SUFFIX)
    backup_b.write_bytes(orig_b)
    target_b.write_bytes(b"x = 99\n")

    tier_script = (
        "from pathlib import Path; import sys\n"
        "if b'v = 2' in Path(sys.argv[1]).read_bytes():\n"
        "    print('FAILED tests/t.py::test_a - boom'); sys.exit(1)\n"
    )
    cat = _write_simple_catalogue(
        tmp_path,
        [
            {"id": "mut_a", "file": "a.py", "find": "v = 1", "replace": "v = 2"},
            {"id": "mut_b", "file": "b.py", "find": "x = 1", "replace": "x = 2"},
        ],
        [sys.executable, "-c", tier_script, str(target_a)],
    )
    index_before = _index_blob(tmp_path, "a.py")
    monkeypatch.setattr(run_mutations, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(run_mutations, "REPORT_DIR", tmp_path / "reports")

    rc = run_mutations.main(["--catalogue", str(cat), "--only", "mut_a"])
    assert rc == 0
    assert target_a.read_bytes() == orig_a
    assert stat.S_IMODE(target_a.lstat().st_mode) == 0o755
    assert _index_blob(tmp_path, "a.py") == index_before
    assert not target_a.with_name("a.py" + run_mutations.BACKUP_SUFFIX).exists()
    assert not target_a.with_name("a.py" + run_mutations.META_SUFFIX).exists()
    # Unselected b.py and its backup were not touched.
    assert target_b.read_bytes() == b"x = 99\n"
    assert backup_b.read_bytes() == orig_b


@pytest.mark.unit
@pytest.mark.parametrize(
    "case",
    [
        "new_edit",
        "missing_target",
        "head_changed",
        "index_changed",
        "unknown_version",
        "corrupt_meta",
        "legacy_backup",
        "meta_without_backup",
        "corrupt_backup",
        "stray_temp",
    ],
)
def test_conflict_states_stop_with_code_2_and_preserve_all_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    orig = b"v = 1\n"
    mutated = b"v = 2\n"
    edited = b"v = 7\n"
    _init_fake_repo(tmp_path, monkeypatch, {"code.py": orig})
    target = tmp_path / "code.py"
    backup = target.with_name("code.py" + run_mutations.BACKUP_SUFFIX)
    meta_path = target.with_name("code.py" + run_mutations.META_SUFFIX)
    monkeypatch.setattr(run_mutations, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(run_mutations, "REPORT_DIR", tmp_path / "reports")

    head = run_mutations._git_head()
    assert head is not None
    idx = _index_blob(tmp_path, "code.py")
    meta = {
        "version": 1,
        "relative_path": "code.py",
        "mutation_id": "one",
        "base_head": head,
        "index_blob": idx,
        "original_sha256": run_mutations._sha256(orig),
        "mutated_sha256": run_mutations._sha256(mutated),
        "original_mode": target.lstat().st_mode & 0o7777,
    }

    if case == "legacy_backup":
        backup.write_bytes(orig)
        target.write_bytes(edited)
    elif case == "meta_without_backup":
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
    elif case == "stray_temp":
        backup.write_bytes(orig)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        target.with_name("code.py.mutation-check-1-abcd").write_bytes(mutated)
    else:
        backup.write_bytes(orig)
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        if case == "new_edit":
            target.write_bytes(edited)
        elif case == "missing_target":
            target.unlink()
        elif case == "head_changed":
            target.write_bytes(mutated)
            (tmp_path / "other.txt").write_text("x\n", encoding="utf-8")
            git = [
                "git",
                "-C",
                str(tmp_path),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "-c",
                "core.hooksPath=/dev/null",
            ]
            subprocess.run([*git, "add", "other.txt"], check=True)
            subprocess.run([*git, "commit", "-qm", "move head"], check=True)
        elif case == "index_changed":
            target.write_bytes(edited)
            subprocess.run(["git", "-C", str(tmp_path), "add", "code.py"], check=True)
            target.write_bytes(mutated)
        elif case == "unknown_version":
            target.write_bytes(mutated)
            meta["version"] = 99
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
        elif case == "corrupt_meta":
            target.write_bytes(mutated)
            meta_path.write_text("{not-json", encoding="utf-8")
        elif case == "corrupt_backup":
            target.write_bytes(mutated)
            backup.write_bytes(b"corrupted\n")

    cat = _write_simple_catalogue(
        tmp_path,
        [{"id": "one", "file": "code.py", "find": "v = 1", "replace": "v = 2"}],
        [sys.executable, "-c", "raise SystemExit(99)"],
    )
    target_before = target.read_bytes() if target.exists() else None
    backup_before = backup.read_bytes() if backup.exists() else None
    index_before = _index_blob(tmp_path, "code.py")
    cat_before = cat.read_bytes()

    rc = run_mutations.main(["--catalogue", str(cat), "--record"])
    assert rc == 2
    assert (target.read_bytes() if target.exists() else None) == target_before
    assert (backup.read_bytes() if backup.exists() else None) == backup_before
    assert _index_blob(tmp_path, "code.py") == index_before
    assert cat.read_bytes() == cat_before


@pytest.mark.unit
@pytest.mark.parametrize("point", ["after_backup", "after_mutate", "after_restore"])
def test_interrupted_runner_recovers_cleanly_on_two_reruns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    orig = b"v = 1\n"
    _init_fake_repo(tmp_path, monkeypatch, {"code.py": orig})
    target = tmp_path / "code.py"
    backup = target.with_name("code.py" + run_mutations.BACKUP_SUFFIX)
    meta_path = target.with_name("code.py" + run_mutations.META_SUFFIX)
    tier_script = (
        "from pathlib import Path; import sys\n"
        "if b'v = 2' in Path(sys.argv[1]).read_bytes():\n"
        "    print('FAILED tests/t.py::test_x - caught'); sys.exit(1)\n"
    )
    cat = _write_simple_catalogue(
        tmp_path,
        [{"id": "one", "file": "code.py", "find": "v = 1", "replace": "v = 2"}],
        [sys.executable, "-c", tier_script, str(target)],
    )
    # Run the real runner in a child process and force an abrupt exit at each interruption point.
    harness = f"""
import os, sys
from pathlib import Path
sys.path.insert(0, {str(run_mutations.ROOT_DIR)!r})
from scripts import run_mutations as rm
rm.ROOT_DIR = Path({str(tmp_path)!r})
rm.REPORT_DIR = Path({str(tmp_path / "reports")!r})
point = {point!r}
if point == "after_backup":
    orig_fn = rm._create_backup_and_meta
    def wrapped(*a, **kw):
        res = orig_fn(*a, **kw)
        os._exit(137)
    rm._create_backup_and_meta = wrapped
elif point == "after_mutate":
    orig_fn = rm._apply_mutation
    def wrapped(*a, **kw):
        orig_fn(*a, **kw)
        os._exit(137)
    rm._apply_mutation = wrapped
elif point == "after_restore":
    def wrapped(*a, **kw):
        os._exit(137)
    rm._cleanup_artifacts = wrapped
raise SystemExit(rm.main(["--catalogue", {str(cat)!r}]))
"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    proc = subprocess.run(
        [sys.executable, "-c", harness], env=env, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 137
    assert backup.exists() and meta_path.exists()
    if point == "after_mutate":
        assert target.read_bytes() == b"v = 2\n"
    else:
        assert target.read_bytes() == orig

    monkeypatch.setattr(run_mutations, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(run_mutations, "REPORT_DIR", tmp_path / "reports")
    for _ in range(2):
        rc = run_mutations.main(["--catalogue", str(cat)])
        assert rc == 0
        assert target.read_bytes() == orig
        assert not backup.exists()
        assert not meta_path.exists()


@pytest.mark.unit
def test_second_file_conflict_blocks_start_and_command_oserror_is_inconclusive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_fake_repo(tmp_path, monkeypatch, {"a.py": b"a = 1\n", "b.py": b"b = 1\n"})
    target_a = tmp_path / "a.py"
    target_b = tmp_path / "b.py"
    backup_b = target_b.with_name("b.py" + run_mutations.BACKUP_SUFFIX)
    backup_b.write_bytes(b"b = 1\n")
    target_b.write_bytes(b"b = 9\n")

    marker = tmp_path / "tier_ran"
    tier_script = f"from pathlib import Path; Path({str(marker)!r}).write_text('yes')"
    cat = _write_simple_catalogue(
        tmp_path,
        [
            {"id": "mut_a", "file": "a.py", "find": "a = 1", "replace": "a = 2"},
            {"id": "mut_b", "file": "b.py", "find": "b = 1", "replace": "b = 2"},
        ],
        [sys.executable, "-c", tier_script],
    )
    cat_before = cat.read_bytes()
    monkeypatch.setattr(run_mutations, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(run_mutations, "REPORT_DIR", tmp_path / "reports")

    rc = run_mutations.main(["--catalogue", str(cat), "--record"])
    assert rc == 2
    assert not marker.exists(), "conflict on second file must prevent starting any test tier"
    assert target_a.read_bytes() == b"a = 1\n"
    assert target_b.read_bytes() == b"b = 9\n"
    assert backup_b.read_bytes() == b"b = 1\n"
    assert cat.read_bytes() == cat_before

    # Command launch failure (OSError) is inconclusive, never a catch.
    bad_result = run_mutations.run_tier(["/nonexistent/mayak-mutation-binary"])
    assert bad_result.state == "inconclusive"
    assert bad_result.failed == []


@pytest.mark.unit
@pytest.mark.parametrize("edited_before_signal", [False, True])
def test_sigterm_during_mutation_applies_safe_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited_before_signal: bool
) -> None:
    import signal

    orig = b"v = 1\n"
    _init_fake_repo(tmp_path, monkeypatch, {"code.py": orig})
    target = tmp_path / "code.py"
    backup = target.with_name("code.py" + run_mutations.BACKUP_SUFFIX)
    meta_path = target.with_name("code.py" + run_mutations.META_SUFFIX)
    tier_script = (
        "from pathlib import Path; import sys\n"
        "if b'v = 2' in Path(sys.argv[1]).read_bytes():\n"
        "    print('FAILED tests/t.py::test_x - caught'); sys.exit(1)\n"
    )
    cat = _write_simple_catalogue(
        tmp_path,
        [{"id": "one", "file": "code.py", "find": "v = 1", "replace": "v = 2"}],
        [sys.executable, "-c", tier_script, str(target)],
    )
    cat_before = cat.read_bytes()
    monkeypatch.setattr(run_mutations, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(run_mutations, "REPORT_DIR", tmp_path / "reports")

    calls = 0
    real_run_tier = run_mutations.run_tier

    def interrupt_on_mutation(command: object) -> run_mutations.TierResult:
        nonlocal calls
        calls += 1
        if calls == 2:
            if edited_before_signal:
                target.write_bytes(b"v = 7\n")
            os.kill(os.getpid(), signal.SIGTERM)
        return real_run_tier(command)  # type: ignore[arg-type]

    monkeypatch.setattr(run_mutations, "run_tier", interrupt_on_mutation)
    prev = signal.getsignal(signal.SIGTERM)
    try:
        rc = run_mutations.main(["--catalogue", str(cat), "--record"])
    finally:
        signal.signal(signal.SIGTERM, prev)

    assert rc == 2
    assert cat.read_bytes() == cat_before
    if edited_before_signal:
        assert target.read_bytes() == b"v = 7\n"
        assert backup.read_bytes() == orig
        assert meta_path.exists()
    else:
        assert target.read_bytes() == orig
        assert not backup.exists()
        assert not meta_path.exists()
