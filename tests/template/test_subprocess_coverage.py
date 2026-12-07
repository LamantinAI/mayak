# FILE: tests/template/test_subprocess_coverage.py
# SUMMARY: Regression tests verifying [tool.coverage.report].omit prevents subprocess coverage leaks from external working directories.

from __future__ import annotations

import os
import subprocess
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from scripts.run_all_tests import COVERAGE_FLOOR_PERCENT

_REPO_ROOT = Path(__file__).resolve().parents[2]

_REQUIRED_OMIT = [
    "alembic/versions/*",
    "project/infrastructure/persistence/orm_models.py",
    "project/launcher/main.py",
    "**/__init__.py",
]


def _clean_coverage_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key != "PYTEST_ADDOPTS"
        and not key.startswith("COV_CORE_")
        and not key.startswith("COVERAGE_")
    }


@pytest.mark.unit
def test_coverage_report_omit_matches_run_omit_and_preserves_thresholds() -> None:
    pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    coverage = pyproject["tool"]["coverage"]
    run_cfg = coverage["run"]
    report_cfg = coverage["report"]

    assert run_cfg["source"] == ["project"]
    assert run_cfg["branch"] is True
    assert run_cfg["patch"] == ["subprocess"]
    assert run_cfg["omit"] == _REQUIRED_OMIT
    assert report_cfg["omit"] == run_cfg["omit"]
    assert COVERAGE_FLOOR_PERCENT == 60
    verify_text = (_REPO_ROOT / "scripts/verify_change.py").read_text(encoding="utf-8")
    assert '"--fail-under"' in verify_text and '"80"' in verify_text


# Reproduces the LotTrail leak: a test runs a real child Python process with cwd outside the
# repository root while `patch = ["subprocess"]` is active. Relative `[tool.coverage.run].omit`
# paths do not match from another cwd, so without `[tool.coverage.report].omit` omitted modules
# (orm_models.py, launcher/main.py, __init__.py, alembic/versions/*) leak into coverage.xml as
# uncovered lines while real subprocess-only lines must remain measured.
@pytest.mark.unit
def test_subprocess_from_external_cwd_measures_hits_without_leaking_omitted_files(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "proj"
    external_cwd = tmp_path / "external_cwd"
    external_cwd.mkdir()

    # Copy the template's real [tool.coverage.*] sections so this guards the shipped config.
    template_pyproject = (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    cov_start = template_pyproject.index("[tool.coverage.run]")
    (proj / "pyproject.toml").parent.mkdir(parents=True)
    (proj / "pyproject.toml").write_text(template_pyproject[cov_start:], encoding="utf-8")

    files = {
        "project/__init__.py": "PACKAGE_MARKER = 1\n",
        "project/infrastructure/__init__.py": "INFRA_MARKER = 1\n",
        "project/infrastructure/persistence/__init__.py": "PERSIST_MARKER = 1\n",
        "project/infrastructure/persistence/orm_models.py": (
            "ORM_SENTINEL = 'omitted'\n\ndef unused_orm_helper() -> int:\n    return 42\n"
        ),
        "project/launcher/__init__.py": "LAUNCHER_MARKER = 1\n",
        "project/launcher/main.py": (
            "LAUNCHER_SENTINEL = 'omitted'\n\ndef launch() -> int:\n    return 0\n"
        ),
        "alembic/versions/001_init.py": "REVISION = '001'\n",
        "project/worker.py": (
            "def run_branch(flag: bool) -> str:\n"
            "    if flag:\n"
            "        return 'executed_in_subprocess'\n"
            "    return 'never_executed'\n"
        ),
        "tests/test_subproc_cov.py": (
            "import os\n"
            "import subprocess\n"
            "import sys\n"
            "from pathlib import Path\n\n"
            "def test_child_in_external_cwd() -> None:\n"
            f"    proj = Path({str(proj)!r})\n"
            f"    ext = Path({str(external_cwd)!r})\n"
            "    env = dict(os.environ)\n"
            "    env['PYTHONPATH'] = str(proj)\n"
            "    code = (\n"
            "        'import project.infrastructure.persistence.orm_models; '\n"
            "        'import project.launcher.main; '\n"
            "        'from project.worker import run_branch; '\n"
            "        'assert run_branch(True) == \"executed_in_subprocess\"'\n"
            "    )\n"
            "    proc = subprocess.run(\n"
            "        [sys.executable, '-c', code],\n"
            "        cwd=ext,\n"
            "        env=env,\n"
            "        capture_output=True,\n"
            "        text=True,\n"
            "        check=False,\n"
            "    )\n"
            "    assert proc.returncode == 0, proc.stdout + proc.stderr\n"
        ),
    }
    for rel, content in files.items():
        path = proj / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--cov=project",
            "--cov-report=xml",
            "tests/test_subproc_cov.py",
        ],
        cwd=proj,
        env=_clean_coverage_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    xml_path = proj / "coverage.xml"
    assert xml_path.is_file()
    tree = ET.parse(xml_path)
    classes = {
        cls.attrib["filename"]: {
            int(line.attrib["number"]): int(line.attrib["hits"])
            for line in cls.findall("./lines/line")
        }
        for cls in tree.findall(".//class")
    }

    leaked = [
        name
        for name in classes
        if name.endswith(
            (
                "infrastructure/persistence/orm_models.py",
                "launcher/main.py",
                "__init__.py",
            )
        )
        or "alembic/versions/" in name
    ]
    assert leaked == [], f"Omitted files leaked into coverage.xml: {leaked}"

    worker_key = next((name for name in classes if name.endswith("worker.py")), None)
    assert worker_key is not None, f"worker.py missing from coverage.xml: {sorted(classes)}"
    worker_lines = classes[worker_key]
    assert worker_lines[3] > 0, f"Executed subprocess line was not covered: {worker_lines}"
    assert worker_lines[4] == 0, f"Unexecuted branch should remain 0 hits: {worker_lines}"
