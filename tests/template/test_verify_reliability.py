# FILE: tests/template/test_verify_reliability.py
# SUMMARY: Regression tests for A1 — reliable verify gate, Postgres profile conflict detection, and honest pytest execution summaries.

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_IDENTITY = ("-c", "user.name=Probe", "-c", "user.email=probe@example.invalid")


def _make_repo(tmp_path: Path, context: dict[str, object] | str | None = None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(("git", "init", "-q"), cwd=repo, check=True)
    subprocess.run(
        ("git", *_IDENTITY, "commit", "--allow-empty", "-qm", "base"), cwd=repo, check=True
    )
    if context is not None:
        ctx_path = repo / "docs" / "project_context.json"
        ctx_path.parent.mkdir(parents=True, exist_ok=True)
        raw = context if isinstance(context, str) else json.dumps(context)
        ctx_path.write_text(raw, encoding="utf-8")
    (repo / "project").mkdir(exist_ok=True)
    (repo / "project" / "service.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(("git", "add", "-A"), cwd=repo, check=True)
    subprocess.run(("git", *_IDENTITY, "commit", "-qm", "change"), cwd=repo, check=True)
    return repo


def _clear_postgres_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.upper().startswith("POSTGRES_"):
            monkeypatch.delenv(key, raising=False)


class TestPostgresEnabledResolution:
    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("POSTGRES_ENABLED", "false"),
            ("POSTGRES_ENABLED", "FALSE"),
            ("POSTGRES_ENABLED", "0"),
            ("POSTGRES_ENABLED", "no"),
            ("POSTGRES_ENABLED", "off"),
            ("POSTGRES_ENABLED", "f"),
            ("POSTGRES_ENABLED", "n"),
            ("postgres_enabled", "false"),
        ],
    )
    def test_dotenv_case_and_falsy_variants_match_settings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str, value: str
    ) -> None:
        from project.core.config_settings_core import PostgresSettings
        from scripts.validate_migrations import postgres_enabled_state

        _clear_postgres_env(monkeypatch)
        (tmp_path / ".env").write_text(f"{key}={value}\n", encoding="utf-8")

        enabled, source = postgres_enabled_state(tmp_path)
        settings = PostgresSettings(_env_file=tmp_path / ".env")  # type: ignore[call-arg]

        assert enabled is False
        assert settings.enabled is False
        assert ".env" in source

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("dotenv_val", "env_val", "expected"),
        [("false", "true", True), ("true", "false", False), ("0", "1", True)],
    )
    def test_environment_overrides_dotenv_in_both_directions(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        dotenv_val: str,
        env_val: str,
        expected: bool,
    ) -> None:
        from project.core.config_settings_core import PostgresSettings
        from scripts.validate_migrations import postgres_enabled_state

        _clear_postgres_env(monkeypatch)
        (tmp_path / ".env").write_text(f"POSTGRES_ENABLED={dotenv_val}\n", encoding="utf-8")
        monkeypatch.setenv("POSTGRES_ENABLED", env_val)

        enabled, source = postgres_enabled_state(tmp_path)
        settings = PostgresSettings(_env_file=tmp_path / ".env")  # type: ignore[call-arg]

        assert enabled is expected
        assert settings.enabled is expected
        assert "environment" in source

    @pytest.mark.unit
    def test_env_sample_does_not_decide_postgres_enabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from scripts.validate_migrations import postgres_is_enabled

        _clear_postgres_env(monkeypatch)
        (tmp_path / ".env.sample").write_text("POSTGRES_ENABLED=false\n", encoding="utf-8")

        assert postgres_is_enabled(tmp_path) is True

    @pytest.mark.unit
    @pytest.mark.parametrize("via", ["env", "dotenv"])
    def test_invalid_postgres_enabled_does_not_echo_raw_value(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via: str
    ) -> None:
        from scripts.validate_migrations import postgres_enabled_state

        _clear_postgres_env(monkeypatch)
        raw_secret = "unparsed-raw-token-9f8e7d"
        if via == "env":
            monkeypatch.setenv("POSTGRES_ENABLED", raw_secret)
            expected = "invalid environment POSTGRES_ENABLED"
        else:
            (tmp_path / ".env").write_text(f"POSTGRES_ENABLED={raw_secret}\n", encoding="utf-8")
            expected = "invalid .env POSTGRES_ENABLED"

        enabled, source = postgres_enabled_state(tmp_path)

        assert enabled is True
        assert source == expected
        assert raw_secret not in source


class TestVerifyDatabaseProfileConflictAndSummaries:
    def _run_verify(
        self,
        repo: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        *,
        db_summary: dict[str, object] | None = None,
        e2e_summary: dict[str, object] | None = None,
        gate_rc: int = 0,
        e2e_rc: int = 0,
        preflight_rc: int = 0,
        docker_blocker: str | None = None,
    ) -> tuple[int, list[str], list[str]]:
        from scripts import verify_change

        monkeypatch.chdir(repo)
        stages: list[str] = []

        def fake_call(command: tuple[str, ...], **kwargs: object) -> int:
            stage = command[-1]
            stages.append(stage)
            env = kwargs.get("env")
            if isinstance(env, dict):
                if stage == "quality-gates" and db_summary is not None:
                    Path(env["MAYAK_DB_TEST_SUMMARY_FILE"]).write_text(
                        json.dumps(db_summary), encoding="utf-8"
                    )
                if stage == "test-e2e" and e2e_summary is not None:
                    Path(env["MAYAK_E2E_SUMMARY_FILE"]).write_text(
                        json.dumps(e2e_summary), encoding="utf-8"
                    )
            if stage == "quality-gates":
                return gate_rc
            if stage == "test-e2e":
                return e2e_rc
            return 0

        monkeypatch.setattr("sys.argv", ["verify_change", "--base", "HEAD^", "--diff-cover", "dc"])
        monkeypatch.setattr(verify_change, "_preflight_database", lambda: preflight_rc)
        monkeypatch.setattr(verify_change, "_docker_blocker", lambda: docker_blocker)
        monkeypatch.setattr(verify_change.subprocess, "call", fake_call)
        monkeypatch.setattr(verify_change, "unexercised_handlers", lambda _report: (1, []))
        monkeypatch.setattr(verify_change, "_coverage", lambda *_args: 0)
        rc = verify_change.main()
        return rc, stages, capsys.readouterr().out.splitlines()

    @pytest.mark.unit
    @pytest.mark.parametrize("value", ["Postgres", "postgresql", [], None, 1])
    def test_invalid_declared_profile_blocks_verification(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        value: object,
    ) -> None:
        repo = _make_repo(tmp_path, {"is_template": False, "database": value})
        rc, stages, lines = self._run_verify(repo, monkeypatch, capsys)
        assert rc == 3 and not stages
        assert "BLOCKED" in lines[-1] and "project_context.json" in lines[-1]

    @pytest.mark.unit
    @pytest.mark.parametrize("identity", [{"is_template": False}, {}])
    def test_declared_postgres_with_disabled_env_is_blocked(
        self,
        identity: dict[str, bool],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _clear_postgres_env(monkeypatch)
        monkeypatch.setenv("POSTGRES_ENABLED", "false")
        repo = _make_repo(tmp_path, {**identity, "database": "postgres"})

        rc, stages, lines = self._run_verify(repo, monkeypatch, capsys)

        assert rc == 3
        assert stages == []
        assert any("verify: database: BLOCKED" in line for line in lines)
        assert any("environment POSTGRES_ENABLED=false" in line for line in lines)
        assert any("verify: action:" in line for line in lines)
        assert lines[-1].startswith("verify: BLOCKED —")
        assert not any(line.startswith("verify: PASS") for line in lines)

    @pytest.mark.unit
    def test_declared_postgres_with_disabled_dotenv_is_blocked(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _clear_postgres_env(monkeypatch)
        repo = _make_repo(tmp_path, {"is_template": False, "database": "postgres"})
        (repo / ".env").write_text("POSTGRES_ENABLED=OFF\n", encoding="utf-8")

        rc, stages, lines = self._run_verify(repo, monkeypatch, capsys)

        assert rc == 3
        assert stages == []
        assert any(".env POSTGRES_ENABLED=OFF" in line for line in lines)
        assert lines[-1].startswith("verify: BLOCKED —")

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "context",
        [
            {"is_template": True},
            {"is_template": False, "project_name": "Legacy"},
            {"is_template": False, "database": "none"},
            "{not valid json",
        ],
    )
    def test_template_legacy_none_and_malformed_context_do_not_false_block(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        context: dict[str, object] | str,
    ) -> None:
        _clear_postgres_env(monkeypatch)
        monkeypatch.setenv("POSTGRES_ENABLED", "false")
        repo = _make_repo(tmp_path, context)

        rc, stages, lines = self._run_verify(
            repo,
            monkeypatch,
            capsys,
            db_summary={"executed": 0, "passed": 0, "failed": 0, "skipped": 0, "deselected": 2},
            e2e_summary={
                "executed": 2,
                "passed": 2,
                "failed": 0,
                "skipped": 2,
                "deselected": 0,
                "product_executed": 0,
                "product_skipped": 0,
                "product_deselected": 0,
                "executed_product_files": [],
            },
        )

        assert rc == 0
        assert stages == ["quality-gates", "test-e2e"]
        assert any(
            "verify: tests/db: executed=0, skipped=0, deselected=2" in line for line in lines
        )
        assert lines[-1] == "verify: PASS — project and change"

    @pytest.mark.unit
    @pytest.mark.parametrize("db_dir_state", ["missing", "empty"])
    def test_declared_postgres_blocks_when_db_tier_summary_missing_even_without_files(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        db_dir_state: str,
    ) -> None:
        _clear_postgres_env(monkeypatch)
        monkeypatch.setenv("POSTGRES_ENABLED", "true")
        repo = _make_repo(tmp_path, {"is_template": False, "database": "postgres"})
        if db_dir_state == "empty":
            (repo / "tests" / "db").mkdir(parents=True)

        rc, stages, lines = self._run_verify(repo, monkeypatch, capsys, db_summary=None)

        assert rc == 3
        assert stages == ["quality-gates"]
        assert any("verify: tests/db: BLOCKED" in line for line in lines)
        assert lines[-1].startswith(
            "verify: BLOCKED — tests/db produced no pytest execution summary"
        )
        assert not any(line.startswith("verify: PASS") for line in lines)

    @pytest.mark.unit
    def test_declared_postgres_blocks_when_db_tier_executes_zero_tests(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _clear_postgres_env(monkeypatch)
        monkeypatch.setenv("POSTGRES_ENABLED", "true")
        repo = _make_repo(tmp_path, {"is_template": False, "database": "postgres"})

        rc, stages, lines = self._run_verify(
            repo,
            monkeypatch,
            capsys,
            db_summary={"executed": 0, "passed": 0, "failed": 0, "skipped": 3, "deselected": 0},
        )

        assert rc == 3
        assert stages == ["quality-gates"]
        assert any("tests/db executed 0 tests" in line for line in lines)
        assert not any(line.startswith("verify: PASS") for line in lines)

    @pytest.mark.unit
    def test_declared_postgres_blocks_when_all_product_e2e_tests_are_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _clear_postgres_env(monkeypatch)
        monkeypatch.setenv("POSTGRES_ENABLED", "true")
        repo = _make_repo(tmp_path, {"is_template": False, "database": "postgres"})

        rc, stages, lines = self._run_verify(
            repo,
            monkeypatch,
            capsys,
            db_summary={"executed": 5, "passed": 5, "failed": 0, "skipped": 0, "deselected": 0},
            e2e_summary={
                "executed": 2,
                "passed": 2,
                "failed": 0,
                "skipped": 3,
                "deselected": 0,
                "product_executed": 0,
                "product_skipped": 1,
                "product_deselected": 0,
                "executed_product_files": [],
            },
        )

        assert rc == 3
        assert stages == ["quality-gates", "test-e2e"]
        assert any("product E2E tests executed 0 tests" in line for line in lines)
        assert not any("test_booking_api.py" in line for line in lines)

    @pytest.mark.unit
    def test_empty_new_postgres_service_passes_without_product_e2e_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _clear_postgres_env(monkeypatch)
        monkeypatch.setenv("POSTGRES_ENABLED", "true")
        repo = _make_repo(tmp_path, {"is_template": False, "database": "postgres"})

        rc, _, lines = self._run_verify(
            repo,
            monkeypatch,
            capsys,
            db_summary={"executed": 1, "passed": 1, "failed": 0, "skipped": 0, "deselected": 0},
            e2e_summary={
                "executed": 4,
                "passed": 4,
                "failed": 0,
                "skipped": 0,
                "deselected": 0,
                "product_executed": 0,
                "product_skipped": 0,
                "product_deselected": 0,
                "executed_product_files": [],
            },
        )

        assert rc == 0
        assert any(
            "executed=4, skipped=0, deselected=0; executed product files: none; source: pytest"
            in line
            for line in lines
        )
        assert lines[-1] == "verify: PASS — project and change"

    @pytest.mark.unit
    def test_early_quality_gates_failure_marks_unrun_stages(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _clear_postgres_env(monkeypatch)
        monkeypatch.setenv("POSTGRES_ENABLED", "true")
        repo = _make_repo(tmp_path, {"is_template": False, "database": "postgres"})

        rc, stages, lines = self._run_verify(repo, monkeypatch, capsys, gate_rc=1)

        assert rc == 1
        assert stages == ["quality-gates"]
        assert any(
            "verify: not run after failure: routes, diff-coverage, test-e2e" in line
            for line in lines
        )
        assert lines[-1] == "verify: FAIL — quality gates"


class TestRealPytestSummaryCapture:
    @pytest.mark.unit
    def test_functional_summary_captures_nested_and_skipped_tests(self, tmp_path: Path) -> None:
        from scripts.run_all_tests import TestStep, _run_command_capturing_e2e_summary

        func_dir = tmp_path / "tests" / "functional"
        src_dir = func_dir / "src"
        (src_dir / "nested").mkdir(parents=True)
        conftest_text = (_REPO_ROOT / "tests" / "functional" / "conftest.py").read_text(
            encoding="utf-8"
        )
        summary_section = conftest_text[conftest_text.index("_CORE_E2E_FILES =") :]
        (func_dir / "conftest.py").write_text(
            "import json\nfrom pathlib import Path\nimport pytest\n\n" + summary_section,
            encoding="utf-8",
        )
        (src_dir / "test_health_api.py").write_text(
            "def test_health() -> None:\n    assert True\n", encoding="utf-8"
        )
        (src_dir / "test_skipped_only.py").write_text(
            "import pytest\n@pytest.mark.skip(reason='disabled')\ndef test_skip() -> None:\n    pass\n",
            encoding="utf-8",
        )
        (src_dir / "nested" / "test_order_api.py").write_text(
            "def test_order() -> None:\n    assert True\n", encoding="utf-8"
        )
        summary_file = tmp_path / "e2e-summary.json"
        env = {
            k: v
            for k, v in os.environ.items()
            if k != "PYTEST_ADDOPTS" and not k.startswith("COV_CORE_")
        }
        step = TestStep(
            name="functional",
            command=(sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "src"),
            cwd=func_dir,
            env=env,
        )
        _run_command_capturing_e2e_summary(step, summary_file)
        data = json.loads(summary_file.read_text(encoding="utf-8"))

        assert data == {
            "deselected": 0,
            "executed": 2,
            "executed_product_files": ["nested/test_order_api.py"],
            "failed": 0,
            "passed": 2,
            "product_deselected": 0,
            "product_executed": 1,
            "product_skipped": 1,
            "skipped": 1,
        }

    @pytest.mark.unit
    def test_db_summary_captures_nested_skipped_and_deselected_tests(self, tmp_path: Path) -> None:
        db_dir = tmp_path / "tests" / "db"
        (db_dir / "nested").mkdir(parents=True)
        (tmp_path / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (db_dir / "conftest.py").write_text(
            "import json, os\nfrom pathlib import Path\nimport pytest\n"
            "_TIER_DIR = Path(__file__).resolve().parent\n"
            "_DESELECTED_KEY = pytest.StashKey[int]()\n"
            + (
                (_REPO_ROOT / "tests" / "db" / "conftest.py")
                .read_text(encoding="utf-8")
                .split("def _in_db_tier(", 1)[1]
                .split('\n@pytest.fixture(scope="session")', 1)[0]
            ).replace("rootpath: Path", "rootpath: Path"),
            encoding="utf-8",
        )
        (tmp_path / "tests/conftest.py").write_text(
            "import os\ndef pytest_configure(config):\n    config.option.mayak_db_summary=os.environ.pop('MAYAK_DB_TEST_SUMMARY_FILE')\n"
        )
        # Re-add def _in_db_tier( prefix
        raw = (db_dir / "conftest.py").read_text(encoding="utf-8")
        (db_dir / "conftest.py").write_text(
            raw.replace(
                "_DESELECTED_KEY = pytest.StashKey[int]()\n",
                "_DESELECTED_KEY = pytest.StashKey[int]()\ndef _in_db_tier(",
            ),
            encoding="utf-8",
        )
        (db_dir / "nested" / "test_sub.py").write_text(
            "import pytest\n"
            "def test_ok() -> None:\n    assert True\n"
            "@pytest.mark.skip(reason='skip')\n"
            "def test_sk() -> None:\n    pass\n",
            encoding="utf-8",
        )
        summary_file = tmp_path / "db-summary.json"
        env = {
            k: v
            for k, v in os.environ.items()
            if k != "PYTEST_ADDOPTS" and not k.startswith("COV_CORE_")
        } | {"MAYAK_DB_TEST_SUMMARY_FILE": str(summary_file)}
        res = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/db"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        assert json.loads(summary_file.read_text(encoding="utf-8")) == {
            "deselected": 0,
            "executed": 1,
            "failed": 0,
            "passed": 1,
            "skipped": 1,
        }
