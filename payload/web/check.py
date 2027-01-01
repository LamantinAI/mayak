# SUMMARY: Static by default. A real contract must match both source and the selected live server.
import json
from typing import Any
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler

from .contract import client

WEB = Path("web")
SKILL = Path(".agents/skills/mayak-web")
WORKFLOW = ".github/workflows/mayak-web.yml"


class Direct(HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def integrity() -> None:
    for path in [
        Path(".mayak-web.json"),
        Path(WORKFLOW),
        SKILL / "SKILL.md",
        SKILL / "NOTICE.md",
        SKILL / "references/Apache-2.0.txt",
        SKILL / "references/Mayak-MIT.txt",
        SKILL / "references/frontend-design.md",
        SKILL / "references/browser-review.md",
        *(
            WEB / name
            for name in (
                "package.json",
                "package-lock.json",
                "index.html",
                "src/main.tsx",
                "required-tests.json",
                "tsconfig.json",
                "vite.config.ts",
                "playwright.config.ts",
                "check.py",
                "test_contract.py",
                "tests/watch.ts",
                "operations.json",
            )
        ),
    ]:
        if not path.is_file() or any(p.is_symlink() for p in (path, *path.parents)):
            sys.exit(f"Web incomplete or linked: {path}")
    if not list((WEB / "tests").rglob("*.spec.ts")):
        sys.exit("Web: missing browser scenario")
    link = Path(".claude/skills/mayak-web")
    if (
        any(p.is_symlink() for p in link.parents)
        or not link.is_symlink()
        or link.resolve() != SKILL.resolve()
    ):
        sys.exit(f"Web: check {link}")
    receipt = json.loads(Path(".mayak-web.json").read_bytes())
    context = json.loads(Path("docs/project_context.json").read_bytes())
    if (
        receipt.get("backend") != context["template"]["version"]
        or not re.fullmatch(r"0\.1\.\d+", receipt.get("version", ""))
        or not re.fullmatch("[0-9a-f]{64}", receipt.get("sha256", ""))
    ):
        sys.exit("Web: incomplete or incompatible .mayak-web.json")


def drift(message: str, expected: str, actual: str) -> None:
    if expected == actual:
        return
    # Compare only generated labels. Never echo file contents or request values.
    known = set(actual.splitlines())
    changed = next(
        (
            line[3:].rsplit(" ", 1)[0]
            for line in expected.splitlines()
            if line.startswith("// API ") and line not in known
        ),
        "declarations",
    )
    sys.exit(f"Web: {message}. Review {changed} before regenerating web/src/api.ts.")


def contract(mode: str) -> dict[str, Any]:
    uses = json.loads((WEB / "operations.json").read_bytes())
    target = WEB / "src/api.ts"
    if uses == {}:
        if target.exists():
            sys.exit("Web: empty operations with generated client")
        print("Web: static · API N/A", flush=True)
        return {}
    from project.launcher.main import create_app

    expected = client(create_app().openapi(), uses)
    if mode == "generate":
        target.write_text(expected)
        return {}
    drift("consumed API changed", expected, target.read_text() if target.is_file() else "")
    print("Web: local API projection matched", flush=True)
    if mode == "contract":
        return {}
    origin = os.getenv("WEB_API", "")
    if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", origin):
        sys.exit("Real API required. Set WEB_API=http://127.0.0.1:PORT (isolated test data).")
    opener = build_opener(ProxyHandler({}), Direct())
    with opener.open(origin + "/openapi.json", timeout=5) as response:
        live = json.load(response)
        drift("live API differs", client(live, uses), expected)
    print(f"Web: schema matched at {origin}, checking real calls in browser", flush=True)
    return dict(live["paths"])


def run(*args: str, **kwargs: Any) -> None:
    subprocess.run(args, cwd=WEB, check=True, **kwargs)


def requirements() -> dict[str, list[str]]:
    uses = json.loads((WEB / "operations.json").read_bytes())
    declared = {
        f"{op['method']} {op['path']} {status}"
        for op in uses.values()
        for status in op["responses"]
    }

    def unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
        if len(dict(items)) != len(items):
            sys.exit("Web: duplicate required tag")
        return dict(items)

    required = json.loads((WEB / "required-tests.json").read_bytes(), object_pairs_hook=unique)
    error = "Web: declare required scenario tags in required-tests.json"
    if not uses:
        if not isinstance(required, list) or len(required) != len(set(required)):
            sys.exit(error)
        required = {tag: [] for tag in required}
    if not isinstance(required, dict) or not required:
        sys.exit(error)
    for tag, calls in required.items():
        if (
            not re.fullmatch(r"[a-z][a-z0-9-]*", tag)
            or not isinstance(calls, list)
            or (uses and not calls)
        ):
            sys.exit(error)
        if not set(calls) <= declared or len(calls) != len(set(calls)):
            sys.exit(f"Web: check method, template and declared statuses for @{tag}")
    return dict(required)


def matches(template: str, path: str) -> bool:
    # A placeholder consumes one segment. Static text is literal, including dots.
    parts = re.split(r"(\{[\w-]+\})", template)
    return bool(
        re.fullmatch(
            "".join("[^/]+" if i % 2 else re.escape(part) for i, part in enumerate(parts)), path
        )
    )


def scenarios(report: dict[str, Any], receipts: Path, routes: dict[str, Any]) -> None:
    required = requirements()
    stats = report["stats"]
    if not stats["expected"] or any(stats[k] for k in ("skipped", "unexpected", "flaky")):
        sys.exit("Web: incomplete Playwright run")
    upstream = {tuple(json.loads(line)) for line in receipts.read_text().splitlines()}
    suites = list(report["suites"])
    tags = []
    while suites:
        suite = suites.pop()
        suites.extend(suite.get("suites", []))
        for spec in suite["specs"]:
            for test in spec["tests"]:
                results = test["results"]
                if test["expectedStatus"] != "passed" or [r["status"] for r in results] != [
                    "passed"
                ]:
                    sys.exit(f"Web: incomplete Playwright run: {spec['title']}")
                selected = set(spec["tags"]).intersection(required)
                if len(selected) > 1:
                    sys.exit("Web: use a separate test for each required scenario")
                if not selected:
                    continue
                tag = selected.pop()
                tags.append(tag)
                if not any(a["type"] == "web-observed" for a in test["annotations"]):
                    sys.exit(f"Web: import test from tests/watch in @{tag}")
                calls = set()
                for annotation in test["annotations"]:
                    if annotation["type"] != "web-call":
                        continue
                    nonce, method, path, status, rid, confirmed = json.loads(
                        annotation["description"]
                    )
                    if not rid or (nonce, method, path, status, rid) not in upstream:
                        continue
                    if method != "GET" and 200 <= status < 300 and not confirmed:
                        continue
                    matched = next(
                        (
                            route
                            for route, operations in routes.items()
                            if method.lower() in operations and matches(route, path)
                        ),
                        None,
                    )
                    if matched:
                        calls.add(f"{method} {matched} {status}")
                for expected in required[tag]:
                    if expected not in calls:
                        sys.exit(
                            f"Web: missing verified live call {expected} in @{tag}. Check upstream ID and write readback."
                        )
                print(f"Web: @{tag} {results[0]['duration']} ms", *required[tag])
    for tag in required:
        if tags.count(tag) != 1:
            sys.exit(f"Web: incomplete Playwright run: expected one @{tag} scenario")
    print("Web: browser scenarios passed:", stats["expected"])


def targets_ok() -> bool:
    # Ask Make for the resolved commands. Do not execute ci-local or nested Make recipes.
    rules = Path("Makefile").read_text().splitlines()
    if "ci-local: verify-web" not in rules:
        return False
    expected = ["dev", "guard", "full"]
    goals = ["web-dev", "verify-web"]
    if "_verify_web(paths," not in Path("scripts/verify_change.py").read_text():
        if "verify: web-auto" not in rules:
            return False
        expected.append("auto")
        goals.append("web-auto")
    plan = subprocess.run(
        ["make", "--no-print-directory", "-n", "UV=uv", *goals],
        env={k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MFLAGS")},
        text=True,
        stdout=subprocess.PIPE,
    )
    return plan.returncode == 0 and plan.stdout.splitlines() == [
        f"uv run python -m web.check {mode}" for mode in expected
    ]


def selected(paths: list[str] | None) -> str:
    if paths is None or os.getenv("CI"):
        return "full"
    for path in paths:
        if path.startswith(("web/", str(SKILL), ".claude/skills/mayak-web")) or path in {
            WORKFLOW,
            "Makefile",
            ".mayak-web.json",
        }:
            return "full"
    return "contract"


def main(mode: str) -> None:
    integrity()
    if mode == "auto":  # Original template, before the optional Web hook
        from scripts.verify_change import _resolve_base, _working_diff

        if "_verify_web(paths," in Path("scripts/verify_change.py").read_text():
            print("Web: remove legacy verify: web-auto after upgrading the verifier")
            return
        base = _resolve_base(os.getenv("DIFF_COMPARE_BRANCH", ""))
        mode = selected(sorted(_working_diff(base)[1]) if base else None)
    elif mode == "changed":
        mode = selected(json.load(sys.stdin))
    if mode in {"contract", "full"}:
        print(f"verify: web ({mode})", flush=True)
    valid = targets_ok()
    if mode == "guard" and valid:
        return
    if not valid:
        print("Web incomplete: check Web targets in Makefile", file=sys.stderr, flush=True)
        if mode not in {"guard", "full"}:
            sys.exit(1)
        # Keep the independent compiler diagnosis, but never proceed to browser writes.
        run("node_modules/.bin/tsc", "--noEmit")
        sys.exit(1)
    routes = contract(mode)
    if mode in {"full", "contract"}:
        requirements()
        for args in [("ruff", "check", "web"), ("mypy", "web"), ("unittest", "web.test_contract")]:
            subprocess.run([sys.executable, "-m", *args], check=True)
    if mode in {"contract", "generate"}:
        return
    if mode == "dev":
        os.chdir(WEB)
        os.execvp("npm", ["npm", "run", "dev"])
    if mode != "full":
        sys.exit("Expected full, dev, contract, auto or generate")
    for command in ["tsc", "vite", "playwright"]:
        if not (WEB / "node_modules/.bin" / command).is_file():
            sys.exit("Web blocked: run npm ci --ignore-scripts in web")
    run("node_modules/.bin/tsc", "--noEmit")
    run("node_modules/.bin/vite", "build")
    print("Web: types and bundle built", flush=True)
    with tempfile.TemporaryDirectory() as directory:
        receipts = Path(directory).resolve() / "calls"
        receipts.touch()
        report = Path(directory).resolve() / "suite.json"
        run(
            "node_modules/.bin/playwright",
            "test",
            "--reporter=list,json",
            env=os.environ
            | {
                "WEB_RECEIPTS": str(receipts),
                "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report),
                "WEB_DEV": "",
            },
        )
        scenarios(json.loads(report.read_bytes()), receipts, routes)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"Web check failed or blocked: {error}")
