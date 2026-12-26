# FILE: tests/template/test_bootstrap_guards.py
# SUMMARY: Check ownership of files and configuration across extraction and repeated setup.

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import extract_reference_vertical as extract
from scripts import sync_agent_docs as sync
from scripts.check_product_from_template import copy_checkout

ROOT = Path(extract.__file__).resolve().parents[1]


def test_two_creators_publish_one_private_env(tmp_path: Path) -> None:
    (tmp_path / ".env.sample").write_text("POSTGRES_PASSWORD=generate\n")
    code = "import os; from scripts.create_env_file import create_env_file,Path; os.umask(0o022); print(create_env_file(Path.cwd()))"
    jobs = [
        subprocess.Popen(
            [sys.executable, "-c", code],
            cwd=tmp_path,
            env=os.environ | {"PYTHONPATH": str(ROOT)},
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    assert sorted(job.communicate(timeout=10)[0].strip() for job in jobs) == ["created", "exists"]
    assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600
    assert "**/.env" in (ROOT / ".dockerignore").read_text().splitlines()


def test_listener_follows_compose_port(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("SERVER_PORT=8000\n")
    (tmp_path / "docker-compose.yml").write_bytes((ROOT / "docker-compose.yml").read_bytes())
    for port in ("8000", "8989"):
        output = subprocess.check_output(
            ["docker", "compose", "config", "--format", "json"],
            cwd=tmp_path,
            env=os.environ | {"SERVER_PORT": port},
        )
        app = json.loads(output)["services"]["app"]
        assert app["environment"]["SERVER_PORT"] == str(app["ports"][0]["target"]) == port
        assert ":" + port + "/" in app["healthcheck"]["test"][-1]


def test_only_shipped_links_change(tmp_path: Path) -> None:
    copy_checkout(ROOT, tmp_path)
    for name in ("local.txt", "docs/adr/ADR-099.md"):
        (tmp_path / name).write_bytes(b"before\0after tests/db/test_reference_tasks_api.py")
    plan = extract.build_plan(tmp_path, converting=True)
    assert isinstance(plan, extract.Plan), plan
    assert {"local.txt", "docs/adr/ADR-099.md"}.isdisjoint(plan.writes)


def test_invalid_rules_stop_before_deletions(tmp_path: Path) -> None:
    copy_checkout(ROOT, tmp_path)
    rules = tmp_path / "docs/agent_rules.md"
    original = rules.read_text()
    rules.write_text(original + "\n**Broken**:\n- keep me\n")
    for _ in range(2):
        result = extract.build_plan(tmp_path, converting=True)
        assert isinstance(result, str) and "Broken" in result
    rules.write_text(original)
    assert isinstance(extract.build_plan(tmp_path, converting=True), extract.Plan)


def test_multiline_rule_and_duplicate_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "rules"
    path.write_text("Harbor:\n- retain manifest\n  continuation rule\n")
    monkeypatch.setattr(sync, "SHARED_RULES_PATH", path)
    assert path.read_text().split("\n", 1)[1] in sync.build_documents()[sync.AGENTS_PATH]
    path.write_text("Harbor:\n- repeated\n\n**Broken**:\n- repeated\n")
    with pytest.raises(sync.DroppedSectionError):
        sync.build_documents()
