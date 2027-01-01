# FILE: scripts/verify_change.py
# SUMMARY: Verify project health and report which parts of the change were measured.

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
from typing import TypedDict, cast
from tempfile import TemporaryDirectory
from pathlib import Path
from xml.etree import ElementTree

from scripts.validate_endpoint_wiring import (
    _is_endpoint_module,
    _route_handler_routers,
    _router_definitions,
)

CONTAINER_INPUTS = {
    ".dockerignore",
    ".env.sample",
    "Dockerfile",
    "alembic.ini",
    "docker-compose.yml",
    "docker-compose.postgres.yml",
    "entrypoint.sh",
    "pyproject.toml",
    "uv.lock",
}


def _git(*arguments: str) -> str:
    return subprocess.check_output(
        ("git", *arguments),
        text=True,
        stderr=subprocess.DEVNULL,
        env=os.environ | {"GIT_OPTIONAL_LOCKS": "0"},
    )


def _paths(*arguments: str) -> set[str]:
    return set(_git(*arguments, "-z", "--").split("\0")) - {""}


def _resolve_base(explicit: str) -> str | None:
    if explicit:
        return explicit
    try:
        remote_head = _git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD").strip()
    except subprocess.CalledProcessError:
        remote_head = ""
    for ref in (remote_head, "origin/main", "origin/master"):
        if not ref:
            continue
        try:
            _git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
            return ref
        except subprocess.CalledProcessError:
            continue
    return None


def _working_diff(base: str) -> tuple[str, set[str], set[str]]:
    commit = _git("rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()
    start = _git("merge-base", "HEAD", commit).strip()
    names = ("diff", "--no-renames", "--name-only")
    mixed = _paths(*names, "--cached", "HEAD") & _paths(*names)
    if mixed:
        raise ValueError(
            "index and working tree disagree on staged paths: " + ", ".join(sorted(mixed))
        )
    untracked = _paths("ls-files", "--others", "--exclude-standard")
    local = _paths(*names, "HEAD") | untracked
    return start, _paths(*names, start) | untracked, local


def _needs_e2e(paths: set[str]) -> bool:
    return bool(paths & CONTAINER_INPUTS) or any(
        path.startswith(("alembic/", "project/", "tests/functional/")) for path in paths
    )


def _verify_web(paths: set[str], *, has_base: bool) -> int:
    marker, check = Path(".mayak-web.json"), Path("web/check.py")
    # These paths only exist after attachment. Derive them from the package name.
    package = "mayak-web"
    anchors = (
        Path(".github/workflows") / f"{package}.yml",
        Path(".agents/skills") / package,
        Path(".claude/skills") / package,
    )
    make = Path("Makefile")
    wired = make.is_file() and "python -m web.check " in make.read_text()
    client = Path("web/operations.json").is_file() and Path("web/contract.py").is_file()
    if not (wired or client or any(os.path.lexists(p) for p in (marker, *anchors))):
        return 0
    if check.parent.is_symlink() or any(p.is_symlink() or not p.is_file() for p in (marker, check)):
        print("verify: BLOCKED — incomplete Web installation (.mayak-web.json, web/check.py)")
        return 3
    # The installed client owns the list of paths requiring a browser.
    changes = json.dumps(sorted(paths) if has_base else None)
    result = subprocess.run(
        [sys.executable, "-m", "web.check", "changed"], input=changes, text=True
    )
    return result.returncode


def needs_e2e(base: str) -> bool:
    return _needs_e2e(_working_diff(base)[1])


def coverage_fingerprint(report: Path | None = None) -> str:
    digest = hashlib.sha256()
    for path in [
        *([report] if report else []),
        *sorted(Path("project").rglob("*.py")),
        *sorted(Path("tests").rglob("*.py")),
    ]:
        digest.update(
            str(path.resolve()).encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest()
        )
    return digest.hexdigest()


def _receipt(report: Path) -> dict[str, object]:
    try:
        data = json.loads(report.with_suffix(".proof").read_text())
    except (OSError, ValueError):
        return {}
    if isinstance(data, dict) and data.get("digest") == coverage_fingerprint(report):
        return data
    return {}


def unexercised_handlers(report: Path) -> tuple[int, list[str]]:
    """Report every host HTTP handler, including those inherited from earlier commits."""
    hits = {
        item.get("filename", "").removeprefix("project/"): {
            int(line.get("number", "0"))
            for line in item.findall("./lines/line")
            if int(line.get("hits", "0")) > 0
        }
        for item in ElementTree.parse(report).findall(".//class")
    }
    calls = _receipt(report).get("calls")
    if not isinstance(calls, list):
        calls = []
    count = 0
    missing = []
    for path in sorted(Path("project/infrastructure/api/endpoints").rglob("*.py")):
        if not _is_endpoint_module(path):
            continue
        name = path.as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        routers = set(_router_definitions(tree))
        for handler in tree.body:
            if not isinstance(
                handler, (ast.FunctionDef, ast.AsyncFunctionDef)
            ) or not _route_handler_routers(handler, routers):
                continue
            body = handler.body[1:] if ast.get_docstring(handler, clean=False) else handler.body
            covered = hits.get(name.removeprefix("project/"), set())
            end = handler.end_lineno or handler.lineno
            first = handler.decorator_list[0].lineno
            for dec in handler.decorator_list:
                if (
                    not isinstance(dec, ast.Call)
                    or not isinstance(dec.func, ast.Attribute)
                    or not isinstance(dec.func.value, ast.Name)
                    or dec.func.value.id not in routers
                ):
                    continue
                count += 1
                url = (
                    dec.args[0]
                    if dec.args
                    else next((k.value for k in dec.keywords if k.arg == "path"), None)
                )
                suffix = (
                    url.value
                    if isinstance(url, ast.Constant) and isinstance(url.value, str)
                    else ""
                )
                dispatched = any(
                    Path(file).resolve() == path.resolve()
                    and line == first
                    and method == dec.func.attr.upper()
                    and route.endswith(suffix)
                    for file, line, method, route in calls
                )
                if (
                    not dispatched
                    or not body
                    or not any(body[0].lineno <= line <= end for line in covered)
                ):
                    missing.append(f"{name}:{handler.lineno} {handler.name}")

    return count, missing


def _check_routes(report: Path) -> int:
    count, missing = unexercised_handlers(report)
    for handler in missing:
        print(
            f"coverage.route_unexercised: {handler}. Call it in a host HTTP test "
            "(tests/application or tests/db); the Docker image is measured separately."
        )
    result = "FAIL" if missing else "PASS"
    print(f"verify: routes: {result} ({count - len(missing)} of {count} handlers ran)")
    return int(bool(missing))


def _coverage(start: str, paths: set[str], report: Path, uv: str, tool: str) -> int:
    if not paths:
        print("verify: diff-coverage: N/A (no paths changed)")
        return 0
    with TemporaryDirectory(prefix="mayak-coverage-") as directory:
        receipt = Path(directory) / "diff.json"
        status = subprocess.call(
            (
                uv,
                "run",
                "--with",
                tool,
                "diff-cover",
                str(report),
                "--compare-branch",
                start,
                "--include-untracked",
                "--fail-under",
                "80",
                "--format",
                f"json:{receipt}",
            ),
            env=os.environ | {"GIT_OPTIONAL_LOCKS": "0"},
        )
        if status:
            print("verify: diff-coverage: FAIL")
            print(
                "verify: hint: a line run only in a subprocess is measured when the child inherits "
                "the test's environment and exits normally; one in a container is not"
            )
            return status
        totals = json.loads(receipt.read_text(encoding="utf-8"))
        lines = totals["total_num_lines"]
    if lines:
        print(
            f"verify: diff-coverage: PASS ({totals['total_percent_covered']}% of {lines} measured lines)"
        )
    else:
        print(f"verify: diff-coverage: N/A ({len(paths)} changed paths, no measurable lines)")
    return 0


# The first of three probes that fails names why Docker E2E cannot run: binary, daemon, Compose.
# Decided before any stage runs; a failed E2E run is never re-read to guess that it was blocked.
def _docker_blocker() -> str | None:
    if not shutil.which("docker"):
        return "docker is not installed"
    for command, reason in (
        (("docker", "info"), "docker daemon is unreachable"),
        (("docker", "compose", "version"), "docker compose is unavailable"),
    ):
        try:
            if subprocess.run(command, capture_output=True, timeout=10).returncode:
                return reason
        except subprocess.TimeoutExpired:
            return reason
    return None


# A coverage verdict from a report older than the change would be a PASS nobody measured.
def _stale_report(report: Path, paths: set[str]) -> str | None:
    changed = [Path(path) for path in paths if Path(path).is_file()]
    newest = max(changed, key=lambda path: path.stat().st_mtime, default=None)
    if not report.is_file() or (newest and newest.stat().st_mtime > report.stat().st_mtime):
        return str(newest or "the change")
    if not _receipt(report):
        return "the measured source snapshot"
    return None


def _declared_database(root: Path) -> str | None:
    path = root / "docs" / "project_context.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("is_template") is True or "database" not in data:
        return None
    database = data["database"]
    if not isinstance(database, str) or database not in ("postgres", "none"):
        raise ValueError('docs/project_context.json requires database="postgres" or "none"')
    return database


def _has_test_files(directory: Path) -> bool:
    return directory.is_dir() and any(directory.rglob("test_*.py"))


class _Summary(TypedDict, total=False):
    passed: int
    failed: int
    skipped: int
    executed: int
    deselected: int
    product_executed: int
    product_skipped: int
    product_deselected: int
    executed_product_files: list[str]


def _read_json_summary(path: Path) -> _Summary | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    files = data.get("executed_product_files", [])
    if not isinstance(files, list) or not all(isinstance(item, str) for item in files):
        return None
    if any(
        type(data.get(k, 0)) is not int or data.get(k, 0) < 0
        for k in _Summary.__annotations__
        if k != "executed_product_files"
    ):
        return None
    return cast(_Summary, data)


def _check_database_profile_conflict(root: Path) -> tuple[str | None, bool, str, int]:
    from scripts.validate_migrations import postgres_enabled_state

    try:
        declared_db = _declared_database(root)
    except ValueError as exc:
        print(f"verify: BLOCKED — {exc}", flush=True)
        return None, False, "", 3
    pg_enabled, pg_source = postgres_enabled_state(root)
    if declared_db == "postgres" and not pg_enabled:
        print(
            'verify: database: BLOCKED (docs/project_context.json declares database="postgres", '
            f"but PostgreSQL is disabled via {pg_source})",
            flush=True,
        )
        print(
            "verify: action: enable PostgreSQL (unset POSTGRES_ENABLED or set "
            "POSTGRES_ENABLED=true in .env/environment), start PostgreSQL (make db-up-worktree), "
            "and rerun make verify",
            flush=True,
        )
        print(
            f'verify: BLOCKED — declared database="postgres" conflicts with disabled PostgreSQL ({pg_source})',
            flush=True,
        )
        return declared_db, pg_enabled, pg_source, 3
    return declared_db, pg_enabled, pg_source, 0


def _preflight_database() -> int:
    """Read-only migration and PostgreSQL preflight before full verify runs expensive stages."""
    from scripts.validate_migrations import (
        collect_migration_precheck_issues,
        format_migration_issue_lines,
    )

    issues = collect_migration_precheck_issues(Path.cwd(), require_database=True)
    blocking = [issue for issue in issues if issue.severity == "error"]
    if not blocking:
        return 0
    for issue in blocking:
        for line in format_migration_issue_lines(issue):
            print(f"[validate_migrations] {line}", flush=True)
    print(
        "verify: not run after preflight failure: quality-gates, routes, diff-coverage, test-e2e",
        flush=True,
    )
    print(f"verify: preflight: FAIL ({blocking[0].rule_id})", flush=True)
    print("verify: FAIL — migration preflight", flush=True)
    return max(issue.returncode for issue in blocking) or 1


def _report_db_tier(
    summary_path: Path,
    *,
    declared_db: str | None,
    pg_enabled: bool,
    pg_source: str,
) -> int:
    summary = _read_json_summary(summary_path)
    if summary is not None:
        executed = int(summary.get("executed", 0))
        skipped = int(summary.get("skipped", 0))
        deselected = int(summary.get("deselected", 0))
        print(
            f"verify: tests/db: executed={executed}, skipped={skipped}, "
            f"deselected={deselected} (source: pytest)",
            flush=True,
        )
        if declared_db == "postgres" and (
            summary.get("failed") or (executed and executed != summary.get("passed"))
        ):
            print("verify: BLOCKED — inconsistent or failed tests/db summary")
            return 3
        if declared_db == "postgres" and executed == 0:
            print(
                f"verify: BLOCKED — tests/db executed 0 tests (skipped={skipped}, "
                f'deselected={deselected}) while database="postgres" is required',
                flush=True,
            )
            return 3
        return 0
    if not pg_enabled:
        print(f"verify: tests/db: N/A (PostgreSQL disabled via {pg_source})", flush=True)
        return 0
    if declared_db == "postgres":
        print(
            "verify: tests/db: BLOCKED (no pytest execution summary from current run)",
            flush=True,
        )
        print(
            "verify: BLOCKED — tests/db produced no pytest execution summary "
            'while database="postgres" is required',
            flush=True,
        )
        return 3
    return 0


def _report_e2e(root: Path, summary_path: Path, *, declared_db: str | None) -> int:
    summary = _read_json_summary(summary_path)
    if summary is None:
        if declared_db == "postgres" and _has_test_files(root / "tests" / "functional" / "src"):
            print("verify: test-e2e: BLOCKED (no pytest execution summary from current E2E run)")
            print("verify: BLOCKED — Docker E2E produced no pytest execution summary")
            return 3
        print("verify: test-e2e: PASS (no pytest summary reported)")
        return 0
    executed = int(summary.get("executed", 0))
    skipped = int(summary.get("skipped", 0))
    deselected = int(summary.get("deselected", 0))
    prod_exec = int(summary.get("product_executed", 0))
    prod_skip = int(summary.get("product_skipped", 0))
    prod_desel = int(summary.get("product_deselected", 0))
    exec_files = [str(item) for item in summary.get("executed_product_files", [])]
    if executed == 0:
        print(
            f"verify: test-e2e: BLOCKED (executed=0, skipped={skipped}, "
            f"deselected={deselected}; source: pytest)"
        )
        print("verify: BLOCKED — Docker E2E executed 0 tests")
        return 3
    if declared_db == "postgres" and prod_exec == 0 and (prod_skip > 0 or prod_desel > 0):
        print(
            f"verify: test-e2e: BLOCKED (executed={executed}, skipped={skipped}, "
            f"deselected={deselected}; product executed=0, skipped={prod_skip}, "
            f"deselected={prod_desel}; source: pytest)"
        )
        print(
            "verify: BLOCKED — product E2E tests executed 0 tests while "
            'database="postgres" is required'
        )
        return 3
    print(
        f"verify: test-e2e: PASS (executed={executed}, skipped={skipped}, "
        f"deselected={deselected}; executed product files: {', '.join(exec_files) or 'none'}; "
        "source: pytest)"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="")
    parser.add_argument("--e2e", action="store_true")
    parser.add_argument("--coverage-only", action="store_true")
    parser.add_argument("--uv", default="uv")
    parser.add_argument("--diff-cover", required=True)
    args = parser.parse_args()
    try:
        head = _git("rev-parse", "--verify", "HEAD").strip()
    except subprocess.CalledProcessError:
        print("verify: BLOCKED (commit the initial project snapshot first)", file=sys.stderr)
        return 1
    base = _resolve_base(args.base)
    try:
        start, paths, local = _working_diff(base or head)
    except (subprocess.CalledProcessError, ValueError) as error:
        reason = str(error) if isinstance(error, ValueError) else f"unusable diff base {base!r}"
        print(f"verify: BLOCKED ({reason})", file=sys.stderr)
        return 1
    unknown_change = base is None and not paths
    if unknown_change:
        print(
            f"verify: change: HEAD {head[:12]}, clean tree with no integration branch; "
            "supply DIFF_COMPARE_BRANCH=<starting commit> to measure committed work",
            flush=True,
        )
    else:
        print(
            f"verify: change: {base or 'working tree'} ({start[:12]})...{head[:12]}"
            f"; {len(paths)} changed paths, {len(local)} uncommitted",
            flush=True,
        )
    # Without a base only the uncommitted paths are in scope, and a final line identical to a
    # full run's let an agent quote it for committed work nobody measured. The starting commit
    # is not guessed: a whole project left uncommitted on a snapshot and work already committed
    # look the same from here, so only the person handing off can name it.
    only_local = base is None and bool(paths)
    if base is None:
        scope = "project only (clean tree, no base)"
        if paths:
            scope = "uncommitted paths only (no base); commits are not measured"
    else:
        scope = f"change since {base} ({'explicit' if args.base else 'auto'} base)"
    print(f"verify: scope: {scope}", flush=True)
    report = Path("coverage.xml")
    wants_e2e = args.e2e or unknown_change or _needs_e2e(paths)
    blocker = None if args.coverage_only or not wants_e2e else _docker_blocker()
    if blocker:
        print(f"verify: test-e2e: BLOCKED ({blocker}) — the remaining stages still run", flush=True)
    if args.coverage_only and (stale := _stale_report(report, paths)):
        print(
            f"verify: diff-coverage: BLOCKED (coverage.xml is missing or older than {stale}; "
            "run make gate-tests)"
        )
        return 3
    root = Path.cwd()
    declared_db: str | None = None
    pg_enabled = True
    pg_source = ""
    if not args.coverage_only:
        declared_db, pg_enabled, pg_source, conflict_status = _check_database_profile_conflict(root)
        if conflict_status:
            return conflict_status
        if web_status := _verify_web(paths, has_base=base is not None):
            return web_status
        status = _preflight_database()
        if status:
            return status
    with TemporaryDirectory(prefix="mayak-verify-") as run_dir:
        db_summary = Path(run_dir) / "db-tests.json"
        e2e_summary = Path(run_dir) / "e2e-tests.json"
        env = os.environ | {
            "STRICT_GENERATED": "1",
            "STRICT_RUFF": "1",
            "MAYAK_REQUIRE_MIGRATION_DB": "1",
            "MAYAK_DB_TEST_SUMMARY_FILE": str(db_summary),
            "MAYAK_E2E_SUMMARY_FILE": str(e2e_summary),
        }
        if not args.coverage_only:
            status = subprocess.call(("make", "--no-print-directory", "quality-gates"), env=env)
            print(f"verify: quality-gates: {'PASS' if status == 0 else 'FAIL'}", flush=True)
            if status:
                skipped_stages = (
                    "routes, diff-coverage, test-e2e" if wants_e2e else "routes, diff-coverage"
                )
                print(f"verify: not run after failure: {skipped_stages}", flush=True)
                print("verify: FAIL — quality gates")
                return status
            db_status = _report_db_tier(
                db_summary,
                declared_db=declared_db,
                pg_enabled=pg_enabled,
                pg_source=pg_source,
            )
            if db_status:
                return db_status
        status = _check_routes(report)
        if not status:
            if unknown_change:
                print("verify: diff-coverage: NOT MEASURED (no committed change in scope)")
            else:
                status = _coverage(start, paths, report, args.uv, args.diff_cover)
        if status:
            if not args.coverage_only and wants_e2e:
                print("verify: not run after failure: test-e2e", flush=True)
            print("verify: FAIL — host route or diff coverage")
            return status
        if args.coverage_only:
            return 0
        if blocker:
            print(
                f"verify: BLOCKED — Docker E2E was required and did not run ({blocker}); "
                "the executed stages passed"
            )
            return 3
        if wants_e2e:
            status = subprocess.call(("make", "--no-print-directory", "test-e2e"), env=env)
            if status:
                print("verify: FAIL — Docker E2E")
                return status
            e2e_status = _report_e2e(root, e2e_summary, declared_db=declared_db)
            if e2e_status:
                return e2e_status
        else:
            where = " in the uncommitted paths; commits were not examined" if only_local else ""
            print(
                f"verify: test-e2e: N/A (no runtime, migration, container or functional test changes{where})"
            )
    if only_local:
        print("verify: full handoff: make verify DIFF_COMPARE_BRANCH=<starting commit>")
        print("verify: PASS — project and uncommitted paths only; commits were not measured")
        return 0
    scope = "project only; no change was measured" if not paths else "project and change"
    print(f"verify: PASS — {scope}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
