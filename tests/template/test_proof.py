# FILE: tests/template/test_proof.py
# SUMMARY: An import, a nested pytest, a skipped product test and a stale XML are not proof.

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import verify_change as verify
from scripts.validate_endpoint_wiring import (
    _router_definitions,
    collect_registered_router_qualnames,
)

ROOT = Path(verify.__file__).resolve().parents[1]


def test_import_or_direct_call_is_not_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    name = "infrastructure/api/endpoints/preview.py"
    path = Path("project") / name
    path.parent.mkdir(parents=True)
    path.write_text("router = APIRouter()\n@router.get('/silent')\nasync def silent(): return 44\n")
    xml = Path("coverage.xml")
    xml.write_text(
        f'<coverage><class filename="{name}"><lines><line number="3" hits="1"/></lines></class></coverage>'
    )
    count, missing = verify.unexercised_handlers(xml)
    assert count == 1 and len(missing) == 1


def test_typed_router_and_keyword_registration(tmp_path: Path) -> None:
    tree = ast.parse("preview: APIRouter = APIRouter()")
    assert set(_router_definitions(tree)) == {"preview"}
    reg = tmp_path / "project/infrastructure/api/router_registration.py"
    reg.parent.mkdir(parents=True)
    reg.write_text("from room import preview\napp.include_router(router=preview)\n")
    assert collect_registered_router_qualnames(tmp_path) == {"room.preview"}


def test_setup_error_cannot_establish_db_execution(tmp_path: Path) -> None:
    path = tmp_path / "db.json"
    path.write_text(json.dumps({"executed": 1, "passed": 0, "failed": 1}))
    assert (
        verify._report_db_tier(path, declared_db="postgres", pg_enabled=True, pg_source="explicit")
        == 3
    )


def test_nested_pytest_cannot_publish_database_receipt(tmp_path: Path) -> None:
    path = tmp_path / "db.json"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests/application/test_db_tier_contract.py"],
        cwd=ROOT,
        env=os.environ | {"MAYAK_DB_TEST_SUMMARY_FILE": str(path)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout
    assert not path.exists()


@pytest.mark.parametrize("mark", ["skip", "xfail(run=False)", "xfail"])
def test_only_product_test_is_disabled(tmp_path: Path, mark: str) -> None:
    from scripts.run_all_tests import TestStep, _run_command_capturing_e2e_summary

    src = tmp_path / "src"
    src.mkdir()
    raw = (ROOT / "tests/functional/conftest.py").read_text()
    (tmp_path / "conftest.py").write_text(
        "import json, pytest\nfrom pathlib import Path\n" + raw[raw.index("_CORE_E2E_FILES =") :]
    )
    (src / "test_health_api.py").write_text("def test_core(): assert True\n")
    (src / "test_product.py").write_text(
        f"import pytest\n@pytest.mark.{mark}\ndef test_product(): assert False\n"
    )
    path = tmp_path / "summary.json"
    step = TestStep(
        name="functional",
        command=(sys.executable, "-m", "pytest", "-q", "src"),
        cwd=tmp_path,
        env=dict(os.environ),
    )
    _run_command_capturing_e2e_summary(step, path)
    assert json.loads(path.read_text())["passed"] == 1
    assert verify._report_e2e(tmp_path, path, declared_db="postgres") == 3


def test_restored_mtime_cannot_revalidate_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    source = Path("project/api.py")
    source.parent.mkdir()
    source.write_text("x=1")
    report = Path("coverage.xml")
    report.write_text("<coverage/>")
    old = source.stat()
    source.write_text("x=2")
    os.utime(source, ns=(old.st_atime_ns, old.st_mtime_ns))
    assert verify._stale_report(report, {str(source)})
