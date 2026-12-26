# Releases, rollback and the previous release

A release is started by a command that only serves, and it migrates as a separate step. Rolling
back means starting the previous release, by its own command, on a database the next one has
already migrated. This recipe shows the commands, the schema rule that makes rollback possible and
a check that proves it for a given pair of releases.

## 1. The commands of a release

| Step | Local checkout | Container (`entrypoint.sh`) |
|---|---|---|
| Migrate, once per release, under migration credentials | `make migrate` | `APP_STARTUP_MODE=migrate` |
| Start every replica, and the previous release on rollback | `make serve` | `APP_STARTUP_MODE=serve` |

`make serve` never runs Alembic, probes no database and sets no address: it binds what
`SERVER_HOST` says in the release environment. Against a database that was never migrated it
starts and `/health/ready` answers `503` naming `make migrate`. `make run-local` keeps migrating
before it serves on loopback; that order is for a local database and is not a start command to
ship. The container modes are described in `entrypoint.sh` itself.

An image whose start command migrates — the default `migrate-and-serve`, `make run-local`, a
`run_service.sh` that calls `alembic upgrade head` — cannot be restarted once the next release has
migrated: Alembic does not know the newer revision and the start fails with
`Can't locate revision identified by '<rev>'`.

## 2. Expand, then contract

While the previous release can still be started, a migration only adds: a nullable column, a column
with a default, a new table or index. Removing or tightening what the previous release reads or
writes waits for a later release, after the last replica of the old one is gone. The rule and the
readiness boundary are in README, *What it deliberately does not ship*: `/health/ready` stays `200`
on a revision unknown to the running image, which is the normal state during an upgrade and does
not prove that the two releases agree on the schema.

## 3. Check the previous release

`scripts/check_previous_release.py` below is copied into the project, as is; it is not part of the
template's tree. It runs the previous release by its own commands against a throwaway database next
to the db tier's (`TEST_DATABASE_URL`, or the one `tests/db/stack.py up` starts), and needs Docker
for an image. Add one line to the project's Makefile if you want a target:

```make
check-previous-release: ## Validation | Start the previous release on a database this one migrated
	$(UV) run python -m scripts.check_previous_release
```

and run it from the checkout of the release being shipped:

```sh
MAYAK_PREVIOUS_RELEASE=release-n-1.toml make check-previous-release
```

**The manifest names the release; nothing is assumed.** There is no default command: a guessed
`python -m project.launcher.main` would test a start the release never used.

```toml
kind = "image"                                    # or "git"
image = "registry.example.com/app@sha256:<digest>" # kind = "image": a digest; a tag is refused
# commit = "<40-hex SHA>"                         # kind = "git": a commit of this repository
# start = ["uv", "run", "--frozen", "python", "-m", "project.launcher.main"]
#                                                 # image: optional, overrides ENTRYPOINT/CMD
#                                                 # git: required, the release's real start
# migrate = ["uv", "run", "--frozen", "alembic", "upgrade", "head"]
#                                                 # image: optional, else APP_STARTUP_MODE=migrate
#                                                 # git: required
env = { APP_STARTUP_MODE = "serve" }              # what the release is really deployed with

[probe]                                           # optional; all four or none
seed = ["uv", "run", "python", "-m", "scripts.release_probe", "seed"]
read = ["uv", "run", "python", "-m", "scripts.release_probe", "read"]
write = ["uv", "run", "python", "-m", "scripts.release_probe", "write"]
verify = ["uv", "run", "python", "-m", "scripts.release_probe", "verify"]
```

The check supplies the database (`POSTGRES_*`) and a loopback address (`SERVER_HOST`,
`SERVER_PORT`) on top of `env`; this release migrates and starts (`make serve`'s command) with the
same `env`. On native Linux the image uses host networking. On Docker Desktop for Mac it publishes only the chosen loopback port and reaches the host's forwarded database port via `host.docker.internal`. Probes are the project's own
commands, run from this checkout with `RELEASE_URL` (the server under test) and `RELEASE_STATE_DIR`
(a directory shared by the four steps): `seed` writes data, `read` reads it back, `write` writes
more, `verify` reads both.

The steps:

1. Create a throwaway database.
2. The previous release migrates it with its own command.
3. The previous release starts with its own command; `probe.seed`; stop.
4. This release migrates the database.
5. A new container or process of the previous release starts cold, by its own command, and must
   become ready.
6. `probe.read` and `probe.write` through the previous release.
7. This release starts on the same database; `probe.verify`.
8. Every container, process, directory and the database are removed.

Processes of the previous release run with the coverage variables (`COVERAGE_*`, `COV_CORE_*`)
removed, so a measured test run does not count lines of another tree.

**The last line is the verdict.**

| Line | Meaning | Exit code |
|---|---|---|
| `previous-release: PASS (image-digest, read-write)` / `(git-commit, read-write)` | All steps passed with probes. | 0 |
| `previous-release: PASS (…, startup-only)` | No probes: only start and readiness were checked. | 0 |
| `previous-release: N/A (no relational store)` | `POSTGRES_ENABLED=false` | 0 |
| `previous-release: N/A (no previous release named)` | `MAYAK_PREVIOUS_RELEASE` is not set | 0 |
| `previous-release: BLOCKED (<reason>)` | A release was named but the image, the Docker daemon, the commit, its dependencies or the database could not be had | 3 |
| `previous-release: FAIL (<symptom>)` | The check ran and failed, or the manifest is wrong | 1 |

What each verdict proves:

- `image-digest` tests the artifact that was shipped. `git-commit` rebuilds the environment from the
  commit and its lock file; it is evidence about the code, not about the shipped image.
- `startup-only` does not prove that the previous release can still write: a `NOT NULL` column
  without a default passes startup and readiness and fails on the first insert of the old code.
  Only probes catch it.
- `BLOCKED` is not a pass. Name the reason in the handoff.

```python
#!/usr/bin/env python3
# FILE: scripts/check_previous_release.py
# SUMMARY: Prove the previous release still starts, reads and writes on a database this one migrated.
# Copied from docs/recipes/release-and-rollback.md in Mayak; the recipe explains the manifest, the
# eight steps and what each verdict proves. Run it from the checkout of the release being shipped:
#   MAYAK_PREVIOUS_RELEASE=release-n-1.toml uv run python -m scripts.check_previous_release
# It prints one final line, `previous-release: PASS|N/A|BLOCKED|FAIL (...)`, and exits 0, 0, 3 or 1.

from __future__ import annotations

import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import unquote, urlsplit

import psycopg

ROOT = Path.cwd()
READY_TIMEOUT_S = 120
STEP_TIMEOUT_S = 900
PROBES = ("seed", "read", "write", "verify")
CURRENT_START = ("uv", "run", "--frozen", "python", "-m", "project.launcher.main")
CURRENT_MIGRATE = ("uv", "run", "--frozen", "alembic", "upgrade", "head")
IMAGE_REF = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")
STARTED: list[Process] = []


class Verdict(Exception):
    def __init__(self, word: str, detail: str) -> None:
        super().__init__(f"previous-release: {word} ({detail})")
        self.code = {"PASS": 0, "N/A": 0, "BLOCKED": 3, "FAIL": 1}[word]


def blocked(detail: str) -> NoReturn:
    raise Verdict("BLOCKED", detail)


def fail(detail: str) -> NoReturn:
    raise Verdict("FAIL", detail)


# The line of a failed process that says why: Alembic's own sentence when it is there, otherwise
# the last line printed. Never a guess from an exit code alone.
def symptom(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    for line in lines:
        if "Can't locate revision" in line:
            return line[:300]
    return lines[-1][:300] if lines else "no output"


def command(value: Any, field: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        fail(f"manifest: {field} must be a non-empty list of strings")
    return list(value)


def read_manifest(path: Path) -> dict[str, Any]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        fail(f"manifest: {path}: {error}")
    kind = data.get("kind")
    env = data.get("env", {})
    if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
        fail("manifest: env must be a table of strings")
    probe = data.get("probe", {})
    probes = {name: command(probe.get(name), f"probe.{name}") for name in PROBES}
    if any(probes.values()) and not all(probes.values()):
        fail("manifest: probe needs all of seed, read, write and verify, or none")
    manifest = {
        "kind": kind,
        "env": env,
        "probes": probes if all(probes.values()) else None,
        "start": command(data.get("start"), "start"),
        "migrate": command(data.get("migrate"), "migrate"),
    }
    if kind == "image":
        if not IMAGE_REF.match(str(data.get("image", ""))):
            fail("manifest: image must be pinned as <name>@sha256:<digest>, not a tag")
        return manifest | {"ref": data["image"]}
    if kind == "git":
        if not re.fullmatch(r"[0-9a-f]{40}", str(data.get("commit", ""))):
            fail("manifest: commit must be a full 40-character SHA")
        for field in ("start", "migrate"):
            if manifest[field] is None:
                fail(f"manifest: kind = 'git' needs {field} = [...], the release's own command")
        return manifest | {"ref": data["commit"]}
    fail("manifest: kind must be 'image' or 'git'")


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


# Coverage of this checkout must not count lines the previous release ran, and a release must not
# pick up this checkout's virtual environment or database.
def clean_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("COVERAGE_", "COV_CORE_", "POSTGRES_", "SERVER_"))
        and key not in {"VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"}
    }


class Database:
    def __init__(self) -> None:
        url = os.environ.get("TEST_DATABASE_URL")
        if not url:
            done = subprocess.run(
                [sys.executable, "tests/db/stack.py", "up"], capture_output=True, text=True
            )
            if done.returncode:
                blocked(f"database: {symptom(done.stdout + done.stderr)}")
            url = done.stdout.strip().splitlines()[-1]
        parts = urlsplit(url)
        self.admin = parts._replace(path="/postgres").geturl()
        self.name = f"previous_release_{secrets.token_hex(4)}"
        self.env = {
            "POSTGRES_ENABLED": "true",
            "POSTGRES_HOST": parts.hostname or "127.0.0.1",
            "POSTGRES_PORT": str(parts.port or 5432),
            "POSTGRES_USER": unquote(parts.username or ""),
            "POSTGRES_PASSWORD": unquote(parts.password or ""),
            "POSTGRES_DB": self.name,
        }
        self.execute(f'CREATE DATABASE "{self.name}"')

    def execute(self, statement: str) -> None:
        try:
            with psycopg.connect(self.admin, autocommit=True, connect_timeout=10) as connection:
                connection.execute(statement.encode())
        except psycopg.Error as error:
            blocked(f"database: {str(error).strip().splitlines()[0]}")

    def drop(self) -> None:
        try:
            self.execute(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')
        except Verdict:
            print(f"previous-release: could not drop database {self.name}", file=sys.stderr)


class Process:
    """One running server: a container or a process group, its log and its address."""

    def __init__(
        self,
        who: str,
        argv: list[str],
        port: int,
        *,
        container: str | None = None,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        self.who, self.port, self.container = who, port, container
        self.log = tempfile.TemporaryFile()
        self.child = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdout=self.log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        STARTED.append(self)

    def output(self) -> str:
        if self.container:
            done = subprocess.run(
                ["docker", "logs", self.container], capture_output=True, text=True
            )
            return done.stdout + done.stderr
        self.log.seek(0)
        return self.log.read().decode("utf-8", "replace")

    def running(self) -> bool:
        if self.container:
            state = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Running}}", self.container],
                capture_output=True,
                text=True,
            )
            return state.stdout.strip() == "true"
        return self.child.poll() is None

    def wait_ready(self) -> None:
        deadline, status = time.monotonic() + READY_TIMEOUT_S, "no answer"
        while time.monotonic() < deadline:
            try:
                url = f"http://127.0.0.1:{self.port}/health/ready"
                with urllib.request.urlopen(url, timeout=5) as answer:
                    if answer.status == 200:
                        return
            except urllib.error.HTTPError as error:
                status = f"/health/ready {error.code}"
            except OSError:
                pass
            if not self.running():
                time.sleep(1)
                fail(f"{self.who} exited before it was ready: {symptom(self.output())}")
            time.sleep(1)
        fail(f"{self.who} was not ready within {READY_TIMEOUT_S} s ({status})")

    def stop(self) -> None:
        if self.log.closed:
            return
        if self.container:
            subprocess.run(["docker", "rm", "-f", self.container], capture_output=True)
        elif self.child.poll() is None:
            os.killpg(self.child.pid, signal.SIGTERM)
            try:
                self.child.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(self.child.pid, signal.SIGKILL)
                self.child.wait()
        self.log.close()


class Release:
    """The previous release, started and migrated by its own commands, never by this checkout's."""

    def __init__(self, manifest: dict[str, Any], database: Database, workdir: Path):
        self.manifest, self.database = manifest, database
        self.kind = manifest["kind"]
        self.tree = workdir / "release"
        self.owner = secrets.token_hex(16)
        self.containers: list[str] = []
        if self.kind == "image":
            self._get_image(manifest["ref"])
        else:
            self._get_commit(manifest["ref"])

    def _get_image(self, ref: str) -> None:
        if not shutil.which("docker"):
            blocked("docker is not installed")
        if subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode:
            blocked("docker daemon is unreachable")
        if subprocess.run(["docker", "image", "inspect", ref], capture_output=True).returncode:
            pulled = subprocess.run(["docker", "pull", ref], capture_output=True, text=True)
            if pulled.returncode:
                blocked(f"cannot get image {ref}: {symptom(pulled.stdout + pulled.stderr)}")

    def _get_commit(self, commit: str) -> None:
        found = subprocess.run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=ROOT)
        if found.returncode:
            blocked(f"commit {commit} not found in this repository")
        self.tree.mkdir()
        archive = subprocess.Popen(["git", "archive", commit], cwd=ROOT, stdout=subprocess.PIPE)
        subprocess.run(["tar", "-x", "-C", str(self.tree)], stdin=archive.stdout, check=True)
        if archive.wait():
            blocked(f"git archive {commit} failed")
        synced = subprocess.run(
            ["uv", "sync", "--frozen"],
            cwd=self.tree,
            env=clean_env(),
            capture_output=True,
            text=True,
        )
        if synced.returncode:
            blocked(f"dependencies of {commit[:12]}: {symptom(synced.stdout + synced.stderr)}")

    def _env(self, port: int, *extra: dict[str, str]) -> dict[str, str]:
        env = dict(self.manifest["env"])
        for more in extra:
            env |= more
        return env | self.database.env | {"SERVER_HOST": "127.0.0.1", "SERVER_PORT": str(port)}

    def _docker(self, argv: list[str] | None, env: dict[str, str], *, detach: bool) -> list[str]:
        name = f"previous-release-{self.owner}-{secrets.token_hex(4)}"
        self.containers.append(name)
        line = ["docker", "run", "--name", name, "--label", f"mayak.previous-release={self.owner}"]
        if sys.platform == "darwin":
            if env["POSTGRES_HOST"] in ("localhost", "127.0.0.1", "::1"):
                env["POSTGRES_HOST"] = "host.docker.internal"
            if detach:
                env["SERVER_HOST"] = "0.0.0.0"
                port = env["SERVER_PORT"]
                line += ["-p", f"127.0.0.1:{port}:{port}"]
        else:
            line += ["--network", "host"]
        line.append("-d" if detach else "--rm")
        for key, value in env.items():
            line += ["-e", f"{key}={value}"]
        if argv:
            line += ["--entrypoint", argv[0], self.manifest["ref"], *argv[1:]]
        else:
            line.append(self.manifest["ref"])
        return line

    def migrate(self) -> None:
        argv = self.manifest["migrate"]
        env = self._env(free_port())
        if self.kind == "image":
            mode = {} if argv else {"APP_STARTUP_MODE": "migrate"}
            line, cwd, run_env = self._docker(argv, env | mode, detach=False), None, None
        else:
            line, cwd, run_env = argv, self.tree, clean_env() | env
        try:
            done = subprocess.run(
                line, cwd=cwd, env=run_env, capture_output=True, text=True, timeout=STEP_TIMEOUT_S
            )
        except subprocess.TimeoutExpired:
            fail(f"previous release migration did not finish within {STEP_TIMEOUT_S} s")
        if done.returncode:
            fail(f"previous release migration: {symptom(done.stdout + done.stderr)}")

    def start(self) -> Process:
        port = free_port()
        env = self._env(port)
        if self.kind == "image":
            line = self._docker(self.manifest["start"], env, detach=True)
            server = Process("previous release", line, port, container=line[3])
            if server.child.wait():
                server.container = None
                fail(f"previous release exited before start: {symptom(server.output())}")
            return server
        argv = self.manifest["start"]
        return Process("previous release", argv, port, cwd=self.tree, env=clean_env() | env)

    def cleanup(self) -> None:
        for name in self.containers:
            owned = subprocess.run(
                ["docker", "ps", "-aq", "--no-trunc", "--filter", f"name=^/{name}$",
                 "--filter", f"label=mayak.previous-release={self.owner}"],
                capture_output=True, text=True, check=True,
            ).stdout.split()
            for container_id in owned:
                subprocess.run(["docker", "rm", "-f", container_id], capture_output=True)


def current(manifest: dict[str, Any], database: Database) -> Process:
    port = free_port()
    env = clean_env() | manifest["env"] | database.env
    env |= {"SERVER_HOST": "127.0.0.1", "SERVER_PORT": str(port)}
    return Process("current release", list(CURRENT_START), port, cwd=ROOT, env=env)


def probe(name: str, manifest: dict[str, Any], server: Process, state: Path) -> None:
    url = f"http://127.0.0.1:{server.port}"
    env = os.environ | {"RELEASE_URL": url, "RELEASE_STATE_DIR": str(state)}
    try:
        done = subprocess.run(
            manifest["probes"][name],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=STEP_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        fail(f"probe.{name} through the {server.who} did not finish")
    if done.returncode:
        fail(f"probe.{name} through the {server.who}: {symptom(done.stdout + done.stderr)}")


def serving(server: Process) -> Process:
    try:
        server.wait_ready()
    except Verdict:
        server.stop()
        raise
    return server


def check(manifest: dict[str, Any], workdir: Path) -> str:
    database = Database()
    release: Release | None = None
    state = workdir / "probe-state"
    state.mkdir()
    probes = manifest["probes"]
    try:
        release = Release(manifest, database, workdir)
        release.migrate()
        server = serving(release.start())
        if probes:
            probe("seed", manifest, server, state)
        server.stop()
        migrated = subprocess.run(
            CURRENT_MIGRATE,
            cwd=ROOT,
            env=clean_env() | manifest["env"] | database.env,
            capture_output=True,
            text=True,
            timeout=STEP_TIMEOUT_S,
        )
        if migrated.returncode:
            fail(f"current release migration: {symptom(migrated.stdout + migrated.stderr)}")
        server = serving(release.start())
        if probes:
            probe("read", manifest, server, state)
            probe("write", manifest, server, state)
        server.stop()
        server = serving(current(manifest, database))
        if probes:
            probe("verify", manifest, server, state)
        server.stop()
    finally:
        for server in STARTED:
            server.stop()
        if release:
            release.cleanup()
        database.drop()
    proof = "image-digest" if manifest["kind"] == "image" else "git-commit"
    return f"{proof}, {'read-write' if probes else 'startup-only'}"


def postgres_enabled() -> bool:
    from scripts.validate_migrations import postgres_is_enabled

    return bool(postgres_is_enabled())


def main() -> int:
    try:
        if not postgres_enabled():
            raise Verdict("N/A", "no relational store")
        named = os.environ.get("MAYAK_PREVIOUS_RELEASE", "").strip()
        if not named:
            raise Verdict("N/A", "no previous release named")
        manifest = read_manifest(Path(named))
        print(f"previous-release: {manifest['kind']} {manifest['ref']}", flush=True)
        with tempfile.TemporaryDirectory(prefix="previous-release-") as workdir:
            raise Verdict("PASS", check(manifest, Path(workdir)))
    except Verdict as verdict:
        print(verdict, flush=True)
        return verdict.code


if __name__ == "__main__":
    raise SystemExit(main())
```

## 4. When the previous release already migrates on start

That release cannot be rolled back to over a newer revision, whatever the new release does. Ship a
foundation release first: no new migration, and a start command that only serves
(`APP_STARTUP_MODE=serve` or `make serve`, with `make migrate` as a separate step). Put the schema
expansion in the release after it. DDL applied outside Alembic to keep an old image starting is a
last resort for one product with a written removal date; it is not a mechanism of the kernel or of
this recipe.
