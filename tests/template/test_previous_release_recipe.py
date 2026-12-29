# FILE: tests/template/test_previous_release_recipe.py
# SUMMARY: Run the previous-release check exactly as docs/recipes/release-and-rollback.md ships it.
# The block is taken from the recipe verbatim and run inside projects copied from this checkout:
# the previous release is a real image, built from that copy and pulled by digest from a registry
# on loopback, or a commit of the copy; the current release adds a migration. Needs a Docker daemon:
# skipped with the reason outside CI, a failure under CI=true. The template keeps this test; a
# project made from it receives the recipe, not the test.

from __future__ import annotations

import inspect
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from scripts.check_product_from_template import copy_checkout, hermetic_env
from scripts.validate_migrations import postgres_is_enabled

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RECIPE = _REPO_ROOT / "docs" / "recipes" / "release-and-rollback.md"
_LABEL = "mayak.test.previous-release=1"
_HEAD_REVISION = "b5e2c1a9d4f0"
_START = ["uv", "run", "--frozen", "python", "-m", "project.launcher.main"]
_MIGRATE = ["uv", "run", "--frozen", "alembic", "upgrade", "head"]

# Two shapes of the next release's migration. The second is NOT NULL without a default once the
# backfill is done: the migration succeeds on existing rows, and an insert that does not name the
# column — the previous release's — is what breaks.
_NULLABLE = """    op.add_column("reference_tasks", sa.Column("note", sa.Text(), nullable=True))
"""
_NOT_NULL = """    op.add_column(
        "reference_tasks",
        sa.Column("owner", sa.Text(), nullable=False, server_default="backfilled"),
    )
    op.alter_column("reference_tasks", "owner", server_default=None)
"""

# One probe script for the four steps; RELEASE_URL and RELEASE_STATE_DIR come from the check.
_PROBES = """
import json, os, sys, urllib.request
from pathlib import Path

url, state = os.environ["RELEASE_URL"], Path(os.environ["RELEASE_STATE_DIR"])

def call(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=30) as answer:
        return json.loads(answer.read())

def create(title):
    (state / title).write_text(call("POST", "/reference-tasks", {"title": title})["id"])

def check(title):
    task = call("GET", "/reference-tasks/" + (state / title).read_text())
    assert task["title"] == title, task

step = sys.argv[1]
if step == "seed":
    create("seeded")
elif step == "read":
    check("seeded")
elif step == "write":
    create("written")
else:
    check("seeded"), check("written")
"""


def recipe_script() -> str:
    text = _RECIPE.read_text(encoding="utf-8")
    blocks: list[str] = re.findall(r"```python\n(.*?)```", text, re.DOTALL)
    found = [block for block in blocks if "# FILE: scripts/check_previous_release.py" in block]
    assert len(found) == 1, "the recipe must ship exactly one scripts/check_previous_release.py"
    return found[0]


def _docker(*arguments: str, check: bool = True) -> str:
    done = subprocess.run(["docker", *arguments], capture_output=True, text=True, timeout=900)
    if check and done.returncode:
        raise AssertionError(f"docker {' '.join(arguments)}: {done.stdout}{done.stderr}")
    return done.stdout.strip()


def _require_docker() -> None:
    reason = None
    if not shutil.which("docker"):
        reason = "docker is not installed"
    elif subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode:
        reason = "docker daemon is unreachable"
    if reason and os.environ.get("CI") == "true":
        pytest.fail(f"the previous-release recipe needs Docker in CI: {reason}")
    if reason:
        pytest.skip(f"the previous-release recipe needs Docker: {reason}")


def _git(cwd: Path, *arguments: str) -> str:
    identity = ("-c", "user.name=probe", "-c", "user.email=probe@example.invalid")
    return subprocess.run(
        ["git", *identity, *arguments],
        cwd=cwd,
        env=hermetic_env(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _next_release(base: Path, target: Path, upgrade: str) -> Path:
    _git(base, "clone", "-q", str(base), str(target))
    (target / "alembic" / "versions" / "c0ffee000001_next_release.py").write_text(
        '"""next release"""\n\nimport sqlalchemy as sa\nfrom alembic import op\n\n'
        f'revision = "c0ffee000001"\ndown_revision = "{_HEAD_REVISION}"\n'
        "branch_labels = None\ndepends_on = None\n\n\n"
        f"def upgrade() -> None:\n{upgrade}\n\ndef downgrade() -> None:\n    pass\n",
        encoding="utf-8",
    )
    _git(target, "add", "-A")
    _git(target, "commit", "-qm", "next release")
    return target


@dataclass(frozen=True)
class Releases:
    image: str
    registry: str
    commit: str
    nullable: Path
    not_null: Path
    probes: Path
    database_url: str


@pytest.fixture(scope="module")
def releases(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Releases]:
    _require_docker()
    from tests.db.stack import ensure_up

    root = tmp_path_factory.mktemp("previous-release")
    base = root / "previous"
    base.mkdir()
    copy_checkout(_REPO_ROOT, base)
    (base / "scripts" / "check_previous_release.py").write_text(recipe_script(), "utf-8")
    _git(base, "add", "-A")
    _git(base, "commit", "-qm", "ship the previous-release check")
    probes = root / "probes.py"
    probes.write_text(_PROBES, encoding="utf-8")
    # The daemon resolves loopback inside its VM on Desktop. Bind the registry there,
    # on loopback only, instead of forwarding a random port on the client machine.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        address = f"127.0.0.1:{sock.getsockname()[1]}"
    registry = _docker(
        "run",
        "-d",
        "--rm",
        "--label",
        _LABEL,
        "--network",
        "host",
        "-e",
        f"REGISTRY_HTTP_ADDR={address}",
        "registry:2",
    )
    digest = candidate = ""
    try:
        repository = f"{address}/previous-release-{secrets.token_hex(4)}"
        candidate = f"{repository}:candidate"
        _docker("build", "-q", "--target", "app", "-t", candidate, str(base))
        pushed = _docker("push", candidate)
        match = re.search(r"digest: (sha256:[a-f0-9]{64})", pushed)
        assert match, pushed
        digest = f"{repository}@{match[1]}"
        _docker("image", "rm", candidate)
        candidate = ""
        # A local tag can point at multiple repositories. Demand a real registry fetch.
        _docker("image", "rm", digest, check=False)
        _docker("pull", digest)
        yield Releases(
            image=digest,
            registry=repository,
            commit=_git(base, "rev-parse", "HEAD"),
            nullable=_next_release(base, root / "nullable", _NULLABLE),
            not_null=_next_release(base, root / "not-null", _NOT_NULL),
            probes=probes,
            database_url=ensure_up(),
        )
    finally:
        if candidate:
            _docker("image", "rm", candidate, check=False)
        _docker("rm", "-f", registry, check=False)
        if digest:
            _docker("image", "rm", digest, check=False)


def _check(
    project: Path, manifest: str | None, releases: Releases | None = None, **extra: str
) -> tuple[int, list[str]]:
    env = {
        key: value
        for key, value in hermetic_env().items()
        if not key.startswith(("COVERAGE_", "COV_CORE_", "POSTGRES_"))
        and key not in {"VIRTUAL_ENV", "TEST_DATABASE_URL", "MAYAK_PREVIOUS_RELEASE"}
    }
    env["POSTGRES_ENABLED"] = "true"
    if releases:
        env["TEST_DATABASE_URL"] = releases.database_url
    if manifest is not None:
        path = project.parent / f"manifest-{secrets.token_hex(4)}.toml"
        path.write_text(manifest, encoding="utf-8")
        env["MAYAK_PREVIOUS_RELEASE"] = str(path)
    done = subprocess.run(
        ["uv", "run", "--frozen", "python", "-m", "scripts.check_previous_release"],
        cwd=project,
        env=env | extra,
        capture_output=True,
        text=True,
        timeout=1800,
    )
    lines = (done.stdout + done.stderr).strip().splitlines()
    print("\n".join(lines))
    verdicts = [line for line in lines if line.startswith("previous-release: ")]
    assert verdicts, f"no verdict line:\n{done.stdout}{done.stderr}"
    return done.returncode, [verdicts[-1], *lines]


def _probes(releases: Releases) -> str:
    step = f'["{sys.executable}", "{releases.probes}", "%s"]'
    return "[probe]\n" + "".join(f"{name} = {step % name}\n" for name in _STEPS)


_STEPS = ("seed", "read", "write", "verify")


def _image(releases: Releases, env: str, probes: bool = True) -> str:
    text = f'kind = "image"\nimage = "{releases.image}"\nenv = {{ {env} }}\n'
    return text + (_probes(releases) if probes else "")


# What the release is deployed with: no wildcard origin, which the runtime check refuses.
_DEPLOYED = """AGENT_LLM_MODE = "mock", SERVER_CORS_ORIGINS = '["http://localhost:8000"]'"""
_SERVE = f'{_DEPLOYED}, APP_STARTUP_MODE = "serve"'
_MIGRATES_ON_START = _DEPLOYED


# Read the checkout profile at collection, before the per-test settings override.
@pytest.mark.skipif(not postgres_is_enabled(), reason="previous-release migrations need PostgreSQL")
@pytest.mark.integration
class TestThePreviousReleaseCheck:
    def test_a_serve_only_image_reads_and_writes_after_an_expand_migration(
        self, releases: Releases
    ) -> None:
        code, (verdict, *_) = _check(releases.nullable, _image(releases, _SERVE), releases)

        assert (code, verdict) == (0, "previous-release: PASS (image-digest, read-write)")

    def test_an_image_that_migrates_on_start_cannot_restart(self, releases: Releases) -> None:
        code, (verdict, *output) = _check(
            releases.nullable, _image(releases, _MIGRATES_ON_START), releases
        )

        assert code == 1, output
        assert verdict.startswith("previous-release: FAIL (previous release exited"), output
        assert "Can't locate revision" in verdict

    def test_not_null_without_default_fails_the_previous_releases_write(
        self, releases: Releases
    ) -> None:
        code, (verdict, *output) = _check(releases.not_null, _image(releases, _SERVE), releases)

        assert code == 1, output
        assert verdict.startswith("previous-release: FAIL (probe.write through the previous"), (
            output
        )

    def test_without_probes_the_same_defect_passes_as_startup_only(
        self, releases: Releases
    ) -> None:
        manifest = _image(releases, _SERVE, probes=False)
        code, (verdict, *_) = _check(releases.not_null, manifest, releases)

        assert (code, verdict) == (0, "previous-release: PASS (image-digest, startup-only)")

    def test_a_commit_runs_with_its_own_start_and_migrate(self, releases: Releases) -> None:
        manifest = (
            f'kind = "git"\ncommit = "{releases.commit}"\nstart = {json.dumps(_START)}\n'
            f"migrate = {json.dumps(_MIGRATE)}\nenv = {{ {_MIGRATES_ON_START} }}\n"
            + _probes(releases)
        )
        code, (verdict, *_) = _check(releases.nullable, manifest, releases)

        assert (code, verdict) == (0, "previous-release: PASS (git-commit, read-write)")

    def test_an_image_that_cannot_be_had_is_blocked_and_a_tag_is_refused(
        self, releases: Releases
    ) -> None:
        missing = f'kind = "image"\nimage = "{releases.registry}@sha256:{"0" * 64}"\n'
        code, (verdict, *_) = _check(releases.nullable, missing, releases)
        assert code == 3
        assert verdict.startswith(
            f"previous-release: BLOCKED (cannot get image {releases.registry}"
        )

        unreachable = "unix:///nonexistent/docker.sock"
        code, (verdict, *_) = _check(
            releases.nullable, _image(releases, _SERVE), releases, DOCKER_HOST=unreachable
        )
        assert (code, verdict) == (3, "previous-release: BLOCKED (docker daemon is unreachable)")

        tagged = f'kind = "image"\nimage = "{releases.registry}:candidate"\n'
        code, (verdict, *_) = _check(releases.nullable, tagged)
        assert (code, verdict) == (
            1,
            "previous-release: FAIL (manifest: image must be pinned as <name>@sha256:<digest>, "
            "not a tag)",
        )


def test_manifest_and_stateless_verdicts_do_not_require_a_database(tmp_path: Path) -> None:
    project = tmp_path / "service"
    project.mkdir()
    copy_checkout(_REPO_ROOT, project)
    (project / "scripts/check_previous_release.py").write_text(recipe_script(), "utf-8")
    manifest = 'kind = "git"\ncommit = "' + "1" * 40 + '"\nmigrate = ["true"]\n'
    code, (verdict, *_) = _check(project, manifest)
    assert code == 1
    assert verdict == (
        "previous-release: FAIL (manifest: kind = 'git' needs start = [...], "
        "the release's own command)"
    )
    assert _check(project, None)[1][0] == "previous-release: N/A (no previous release named)"
    code, (verdict, *_) = _check(project, manifest, POSTGRES_ENABLED="false")
    assert (code, verdict) == (0, "previous-release: N/A (no relational store)")


def test_failed_push_only_removes_owned_resources(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    calls: list[tuple[str, ...]] = []

    def fake(*args: str, check: bool = True) -> str:
        calls.append(args)
        if args[0] == "push":
            raise AssertionError("push failed")
        return {"run": "mine", "port": "127.0.0.1:5000", "ps": "foreign"}.get(args[0], "")

    monkeypatch.setattr(sys.modules[__name__], "_docker", fake)
    monkeypatch.setattr(sys.modules[__name__], "_require_docker", lambda: None)
    with pytest.raises(AssertionError, match="push failed"):
        next(inspect.unwrap(releases)(tmp_path_factory))
    assert [a[-1] for a in calls if a[0] == "rm"] == ["mine"]
    assert any(a[:2] == ("image", "rm") and a[-1].endswith(":candidate") for a in calls)
