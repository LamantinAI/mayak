# SUMMARY: The optional client cannot turn its disappearance or a skipped check green.
from pathlib import Path
import subprocess
import hashlib
import json
from zipfile import ZipFile

import pytest

from scripts.verify_change import _verify_web


@pytest.mark.unit
def test_activation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CI", raising=False)
    assert _verify_web({"project/api.py"}, has_base=True) == 0
    Path(".mayak-web.json").touch()
    assert _verify_web(set(), has_base=True) != 0
    Path("web").mkdir()
    Path("web/check.py").write_text(
        "import sys\nfrom pathlib import Path\nassert sys.argv[1] == 'changed'\n"
        "Path('ran').write_text(sys.stdin.read())\n"
    )
    for base, path in [(True, "project/api.py"), (True, "web/src/App.tsx"), (False, "docs/change")]:
        assert _verify_web({path}, has_base=base) == 0
        assert json.loads(Path("ran").read_text()) == ([path] if base else None)
    # A missing Make recipe must not suppress the independent interpreter call.
    Path("Makefile").write_text(".PHONY: verify-web\nverify-web:\n")
    Path("web/check.py").write_text(
        "import sys\nraise SystemExit(3 if sys.argv[1] == 'changed' else 0)"
    )
    assert _verify_web({"Makefile"}, has_base=True) == 3
    monkeypatch.setenv("CI", "true")
    assert _verify_web(set(), has_base=True) == 3


@pytest.mark.unit
def test_remnants_and_detachment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    make = Path("Makefile")
    make.write_text("verify-web:\n\t$(UV) run python -m web.check full\n")
    web = Path("web")
    web.mkdir()
    (web / "package.json").write_text("{}")
    assert _verify_web(set(), has_base=True) != 0
    assert _verify_web({"web/check.py", ".mayak-web.json"}, has_base=True) != 0
    make.write_text("verify:\n")
    (web / "package.json").unlink()
    (web / "dist").mkdir()
    assert _verify_web({".mayak-web.json", "web/check.py"}, has_base=True) == 0
    (web / "package.json").write_text("{}")
    (web / "check.py").write_text("raise AssertionError()")
    assert _verify_web({"web/check.py"}, has_base=True) == 0


@pytest.mark.unit
def test_never_launch_before_both_checks(tmp_path: Path) -> None:
    archive = tmp_path / "local.pyz"
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("manifest.json", '{"version":"0.1.0"}')
        bundle.writestr("__main__.py", "from pathlib import Path\nPath('ran').touch()")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    launcher = Path(__file__).resolve().parents[2] / "scripts/add_web.sh"
    for sha, version in [("0" * 64, "0.1.0"), (digest, "0.1.1"), (digest, "0.1.0")]:
        result = subprocess.run(
            [
                "sh",
                str(launcher),
                "--project",
                ".",
                "--archive",
                str(archive),
                "--sha256",
                sha,
                "--version",
                version,
            ],
            cwd=tmp_path,
        )
        expected = sha == digest and version == "0.1.0"
        assert (result.returncode == 0) == expected
        assert (tmp_path / "ran").exists() == expected
