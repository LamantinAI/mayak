# FILE: tests/template/test_gate_boundaries.py
# SUMMARY: Validate production boundaries with small independent source trees.

import ast
import json
import subprocess
from pathlib import Path

import pytest

from scripts import validate_cbm, validate_dependencies, validate_migrations, validate_secrets
from scripts.validate_repository_metadata import collect_project_context_issues
from validation_support.dynamic_imports import dynamic_import_targets
from validation_support.line_metrics import compute_module_metrics

ROOT = Path(validate_cbm.__file__).resolve().parents[1]


def test_unicode_and_spaces_in_index(tmp_path: Path) -> None:
    name = "мой файл.py"
    source = "-----BEGIN " + "PRIVATE KEY-----\n"
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / name).write_text(source)
    subprocess.run(["git", "add", name], cwd=tmp_path, check=True)
    explicit = validate_secrets.collect_secret_issues(tmp_path, [name])
    assert explicit and explicit == validate_secrets.collect_secret_issues(tmp_path)
    (tmp_path / name).write_text("edited")
    done = subprocess.run(
        ["sh", str(ROOT / ".githooks/pre-commit")], cwd=tmp_path, capture_output=True, text=True
    )
    assert done.returncode == 1 and name in done.stdout


@pytest.mark.parametrize("module", ["pytest", "scripts", "tests", "validation_support"])
def test_dev_import_is_unavailable_in_runtime(tmp_path: Path, module: str) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies=["fastapi"]\n[dependency-groups]\ndev=["pytest"]'
    )
    (tmp_path / "project").mkdir()
    (tmp_path / "project/service.py").write_text(
        f"import fastapi\ndef lazy():\n    import {module}\n"
    )
    assert [i.line for i in validate_dependencies.collect_dependency_issues(tmp_path)] == [3]


def test_relative_import_and_unrelated_parameter() -> None:
    tree = ast.parse(
        'from importlib import import_module as factory\nfactory("..infrastructure",package="project.application")\ndef run(factory):\n    factory("psycopg")'
    )
    assert dynamic_import_targets(tree) == [("project.infrastructure", 2)]


@pytest.mark.parametrize("kind", [{}, [], None, "unknown"])
def test_invalid_integration_is_diagnosed(tmp_path: Path, kind: object) -> None:
    path = Path("docs/project_context.json")
    data = json.loads((ROOT / path).read_text())
    data["integrations"]["postgres"]["type"] = kind
    (tmp_path / path).parent.mkdir()
    (tmp_path / path).write_text(json.dumps(data))
    assert "project_context.invalid_integration_type" in [
        i.rule_id for i in collect_project_context_issues(tmp_path)
    ]


def test_progress_leaves_stdout_for_json(capsys: pytest.CaptureFixture[str]) -> None:
    validate_migrations._run_command(
        validate_migrations.MigrationCommand("check", ("git", "--version"))
    )
    out, err = capsys.readouterr()
    assert not out and "check" in err


def test_code_after_unicode_string_is_charged() -> None:
    assert compute_module_metrics('"Пример"; a=1\n'.encode()).code_lines == 1


def test_empty_summary_and_wrong_filename(tmp_path: Path) -> None:
    path = tmp_path / "module.py"
    path.write_text("# SUMMARY:\n# FILE: wrong.py\n")
    assert len(validate_cbm.validate_python_source(path)) == 2


def test_move_destination_is_guarded() -> None:
    payload = {"tool_input": {"command": "*** Update File: draft\n*** Move to: AGENTS.md\n"}}
    output = subprocess.check_output(
        ["bash", str(ROOT / ".agents/hooks/pre-edit-guard.sh")],
        input=json.dumps(payload),
        text=True,
        cwd=ROOT,
    )
    assert json.loads(output)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_mypy_selects_new_suites() -> None:
    import shlex

    command = subprocess.check_output(
        ["make", "--no-print-directory", "-n", "gate-types"], cwd=ROOT, text=True
    )
    words = shlex.split(command)
    suite = Path("tests/business/test_ship.py")
    assert any(Path(target) in suite.parents for target in words[words.index("mypy") + 1 :])


def test_merge_generated_from_template_typechecks(tmp_path: Path) -> None:
    import shutil
    import sys

    from alembic.script import ScriptDirectory

    (tmp_path / "versions").mkdir()
    shutil.copy(ROOT / "alembic/script.py.mako", tmp_path)
    graph = ScriptDirectory(str(tmp_path))
    parents = ("branch1", "branch2")
    for revision in parents:
        graph.generate_revision(revision, "example", head="base")
    merged = graph.generate_revision("merged", "example", head=parents)
    assert merged and merged.module.down_revision == parents
    result = subprocess.run(
        [sys.executable, "-m", "mypy", merged.path], cwd=ROOT, text=True, capture_output=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
