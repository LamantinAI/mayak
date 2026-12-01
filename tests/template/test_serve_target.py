# FILE: tests/template/test_serve_target.py
# SUMMARY: Guard `make serve` as a start command that never migrates and binds what the release sets.
# A fake `uv` stands in for every tool the recipes call and writes down what it was asked to run,
# so the test sees the order and the environment of each call rather than the recipe's spelling.

from __future__ import annotations

import os
import re
from pathlib import Path
from subprocess import run

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

# `$(UV) run python -c "...postgres_is_enabled..."` must print true, the reachability probe must
# exit 0 and everything else is recorded as "<SERVER_HOST or -> <arguments>".
_FAKE_UV = """#!/bin/sh
case "$*" in
  *postgres_is_enabled*) echo true; exit 0 ;;
  *_is_database_reachable*) exit 0 ;;
esac
printf '%s %s\\n' "${SERVER_HOST:--}" "$*" >> "$UV_CALLS"
"""


def _make(target: str, tmp_path: Path, **extra: str) -> list[str]:
    uv = tmp_path / "uv"
    uv.write_text(_FAKE_UV, encoding="utf-8")
    uv.chmod(0o755)
    calls = tmp_path / "calls"
    env = {key: value for key, value in os.environ.items() if key != "SERVER_HOST"}
    env |= {"UV_CALLS": str(calls), **extra}
    result = run(
        ["make", "-s", target, f"UV={uv}"],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []


class TestServeStartsWithoutMigrating:
    @pytest.mark.unit
    def test_serve_runs_the_launcher_and_never_alembic(self, tmp_path: Path) -> None:
        calls = _make("serve", tmp_path)

        assert calls == ["- run python -m project.launcher.main"]

    @pytest.mark.unit
    def test_run_local_still_migrates_then_serves_on_loopback(self, tmp_path: Path) -> None:
        calls = _make("run-local", tmp_path)

        assert calls == [
            "- run alembic upgrade head",
            "127.0.0.1 run python -m project.launcher.main",
        ]

    @pytest.mark.unit
    @pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0", "10.1.2.3"])
    def test_serve_binds_the_address_the_release_environment_sets(
        self, tmp_path: Path, host: str
    ) -> None:
        assert _make("serve", tmp_path, SERVER_HOST=host) == [
            f"{host} run python -m project.launcher.main"
        ]

    @pytest.mark.unit
    def test_serve_names_no_address_of_its_own(self) -> None:
        makefile = (_REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        recipe = makefile.split("\nserve:", 1)[1].split("\n\n", 1)[0]

        assert "SERVER_HOST=" not in recipe
        assert "migrate" not in recipe.split("##", 1)[0]


class TestHelpTellsTheStartCommandsApart:
    @pytest.mark.unit
    def test_each_run_and_coverage_target_has_its_own_description(self) -> None:
        result = run(["make", "-s", "help"], cwd=_REPO_ROOT, capture_output=True, text=True)
        described = {
            match.group(1): match.group(2).strip()
            for match in re.finditer(r"(?m)^  make (\S+)\s+(.+)$", result.stdout)
        }
        names = ("serve", "migrate", "run-local", "diff-coverage-report")

        assert set(names) <= set(described), result.stdout
        assert len({described[name] for name in names}) == len(names)
        assert "without migrating" in described["serve"]
