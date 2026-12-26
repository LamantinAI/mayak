# FILE: tests/template/test_verify_blocked.py
# SUMMARY: Guard verify's BLOCKED verdict: Docker E2E that cannot run is never reported as a PASS.
# The three probes run for real against a fake `docker` on PATH; the stages themselves are faked,
# and the test reads which of them ran and the lines verify printed.

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from subprocess import run

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_IDENTITY = ("-c", "user.name=Probe", "-c", "user.email=probe@example.invalid")

# exit codes of `docker info` and `docker compose version`; None means no docker on PATH.
_NO_DOCKER = None
_NO_COMPOSE = (0, 1)
_NO_DAEMON = (1, 0)
_DOCKER_OK = (0, 0)


def _repo(tmp_path: Path, changed: str) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(("git", "init", "-q"), cwd=repo, check=True)
    subprocess.run(
        ("git", *_IDENTITY, "commit", "--allow-empty", "-qm", "base"), cwd=repo, check=True
    )
    path = repo / changed
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("value = 1\n", encoding="utf-8")
    subprocess.run(("git", "add", "-A"), cwd=repo, check=True)
    subprocess.run(("git", *_IDENTITY, "commit", "-qm", "change"), cwd=repo, check=True)
    return repo


def _path_with(tmp_path: Path, docker: tuple[int, int] | None) -> str:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    git = shutil.which("git")
    assert git
    (bin_dir / "git").symlink_to(git)
    if docker is not None:
        shim = bin_dir / "docker"
        shim.write_text(
            "#!/bin/sh\n"
            f'[ "$1" = info ] && exit {docker[0]}\n'
            f'[ "$1 $2" = "compose version" ] && exit {docker[1]}\n'
            "exit 0\n",
            encoding="utf-8",
        )
        shim.chmod(0o755)
    return str(bin_dir)


def _verify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    changed: str = "project/service.py",
    docker: tuple[int, int] | None = _NO_DOCKER,
    failing: str = "",
) -> tuple[int, list[str], list[str]]:
    from scripts import verify_change

    monkeypatch.chdir(_repo(tmp_path, changed))
    monkeypatch.setenv("PATH", _path_with(tmp_path, docker))
    stages: list[str] = []

    def fake_call(command: tuple[str, ...], **kwargs: object) -> int:
        stages.append(command[-1])
        return 1 if command[-1] == failing else 0

    def fake_coverage(*args: object) -> int:
        stages.append("diff-coverage")
        return 0

    monkeypatch.setattr("sys.argv", ["verify_change", "--base", "HEAD^", "--diff-cover", "dc"])
    monkeypatch.setattr(verify_change, "_preflight_database", lambda: 0)
    monkeypatch.setattr(verify_change.subprocess, "call", fake_call)
    monkeypatch.setattr(verify_change, "unexercised_handlers", lambda report: (0, []))
    monkeypatch.setattr(verify_change, "_coverage", fake_coverage)
    code = verify_change.main()
    return code, stages, capsys.readouterr().out.splitlines()


class TestDockerE2EThatCannotRunIsBlocked:
    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("docker", "reason"),
        [
            (_NO_DOCKER, "docker is not installed"),
            (_NO_COMPOSE, "docker compose is unavailable"),
            (_NO_DAEMON, "docker daemon is unreachable"),
        ],
    )
    def test_runtime_change_without_docker_is_blocked_after_the_other_stages(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        docker: tuple[int, int] | None,
        reason: str,
    ) -> None:
        code, stages, lines = _verify(tmp_path, monkeypatch, capsys, docker=docker)

        assert code == 3
        assert stages == ["quality-gates", "diff-coverage"]
        early = f"verify: test-e2e: BLOCKED ({reason}) — the remaining stages still run"
        assert lines[lines.index(early) - 1].startswith("verify: scope: ")
        assert lines[-1] == (
            f"verify: BLOCKED — Docker E2E was required and did not run ({reason}); "
            "the executed stages passed"
        )
        assert not any(line.startswith("verify: PASS") for line in lines)

    @pytest.mark.unit
    def test_a_documentation_change_needs_no_docker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, stages, lines = _verify(tmp_path, monkeypatch, capsys, changed="docs/note.md")

        assert code == 0
        assert stages == ["quality-gates", "diff-coverage"]
        assert any(line.startswith("verify: test-e2e: N/A") for line in lines)
        assert lines[-1] == "verify: PASS — project and change"

    @pytest.mark.unit
    def test_a_failed_e2e_with_docker_present_stays_a_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, stages, lines = _verify(
            tmp_path, monkeypatch, capsys, docker=_DOCKER_OK, failing="test-e2e"
        )

        assert code == 1
        assert stages == ["quality-gates", "diff-coverage", "test-e2e"]
        assert lines[-1] == "verify: FAIL — Docker E2E"
        assert not any("BLOCKED" in line for line in lines)

    @pytest.mark.unit
    def test_a_passing_e2e_with_docker_present_is_the_old_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, stages, lines = _verify(tmp_path, monkeypatch, capsys, docker=_DOCKER_OK)

        assert (code, stages[-1], lines[-1]) == (0, "test-e2e", "verify: PASS — project and change")

    @pytest.mark.unit
    def test_a_failed_gate_wins_over_blocked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, stages, lines = _verify(tmp_path, monkeypatch, capsys, failing="quality-gates")

        assert code == 1
        assert stages == ["quality-gates"]
        assert lines[-1] == "verify: FAIL — quality gates"

    # GNU Make answers 2 for any failed recipe, so through `make` only the final line tells BLOCKED
    # from FAIL; 3 belongs to the direct call alone.
    @pytest.mark.unit
    def test_make_turns_the_blocked_exit_code_into_two_and_keeps_the_line(
        self, tmp_path: Path
    ) -> None:
        line = "verify: BLOCKED — Docker E2E was required and did not run (x); the executed stages passed"
        uv = tmp_path / "uv"
        uv.write_text(f"#!/bin/sh\necho '{line}'\nexit 3\n", encoding="utf-8")
        uv.chmod(0o755)
        done = run(
            ["make", "-s", "verify", f"UV={uv}"],
            cwd=_REPO_ROOT,
            env=os.environ,
            capture_output=True,
            text=True,
        )

        assert done.returncode == 2
        assert done.stdout.splitlines()[-1] == line


class TestCoverageReportMustBeFresh:
    def _report(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        report_age: int | None,
    ) -> tuple[int, list[str]]:
        from scripts import verify_change

        repo = _repo(tmp_path, "project/service.py")
        monkeypatch.chdir(repo)
        if report_age is not None:
            (repo / "coverage.xml").write_text("<coverage/>", encoding="utf-8")
            import json

            (repo / "coverage.proof").write_text(
                json.dumps(
                    {
                        "digest": verify_change.coverage_fingerprint(repo / "coverage.xml"),
                        "calls": [],
                    }
                )
            )
            changed = (repo / "project/service.py").stat().st_mtime
            os.utime(repo / "coverage.proof", (changed - 1, changed - 1))
            os.utime(repo / "coverage.xml", (changed + report_age, changed + report_age))
        monkeypatch.setattr(
            "sys.argv",
            ["verify_change", "--base", "HEAD^", "--diff-cover", "dc", "--coverage-only"],
        )
        monkeypatch.setattr(verify_change, "_check_routes", lambda report: 0)
        monkeypatch.setattr(verify_change, "_coverage", lambda *args: 0)
        code = verify_change.main()
        return code, capsys.readouterr().out.splitlines()

    @pytest.mark.unit
    @pytest.mark.parametrize("report_age", [None, -60])
    def test_a_missing_or_older_report_is_blocked(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        report_age: int | None,
    ) -> None:
        code, lines = self._report(tmp_path, monkeypatch, capsys, report_age)

        assert code == 3
        assert lines[-1] == (
            "verify: diff-coverage: BLOCKED (coverage.xml is missing or older than "
            "project/service.py; run make gate-tests)"
        )
        assert not any("PASS" in line for line in lines)

    @pytest.mark.unit
    def test_a_report_newer_than_the_change_is_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        code, lines = self._report(tmp_path, monkeypatch, capsys, 60)

        assert code == 0
        assert not any("BLOCKED" in line for line in lines)


# The hint is printed only beside a diff-coverage failure, never on a pass.
@pytest.mark.unit
@pytest.mark.parametrize(("status", "hinted"), [(1, True), (0, False)])
def test_a_coverage_failure_names_lines_run_only_in_a_subprocess(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    hinted: bool,
) -> None:
    from scripts import verify_change

    def fake_call(command: tuple[str, ...], **kwargs: object) -> int:
        receipt = next(arg for arg in command if arg.startswith("json:")).removeprefix("json:")
        Path(receipt).write_text('{"total_num_lines": 0}', encoding="utf-8")
        return status

    monkeypatch.setattr(verify_change.subprocess, "call", fake_call)
    verify_change._coverage("HEAD", {"project/a.py"}, tmp_path / "coverage.xml", "uv", "dc")

    assert ("subprocess" in capsys.readouterr().out) is hinted
