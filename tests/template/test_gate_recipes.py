# FILE: tests/template/test_gate_recipes.py
# SUMMARY: Guard the Makefile recipes whose defect is what they do NOT do — a gate that measures
# less than it claims, or that keeps a second copy of a definition that already exists elsewhere.

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path
from uuid import uuid4
from subprocess import CompletedProcess, run

import pytest

from scripts.check_product_from_template import hermetic_env

_REPO_ROOT = Path(__file__).resolve().parents[2]

# The tool steps that must exist as their own target, because more than one caller runs them.
_SHARED_GATE_TARGETS = ("gate-lockfile", "gate-lint", "gate-format", "gate-types", "gate-tests")


# target: Target name, without the colon.
def _recipe(target: str) -> list[str]:
    makefile = (_REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    body = makefile.split(f"\n{target}:", 1)[1].split("\n\n", 1)[0]
    return [line.strip().lstrip("@") for line in body.splitlines() if line.startswith("\t")]


def test_diff_coverage_includes_new_files() -> None:
    assert "--coverage-only" in " ".join(_recipe("diff-coverage-report"))
    assert "diff-coverage-report" in " ".join(_recipe("diff-coverage"))


# scripts/doctor_ai_context.py runs these targets to diagnose a failed gate. A second spelling
# of `ruff check $(PYTHON_SOURCES)` anywhere means the doctor and the gate can disagree about what
# the step is — which is the class of defect this repository keeps paying for.
class TestToolStepsHaveOneDefinition:
    @pytest.mark.unit
    @pytest.mark.parametrize("target", _SHARED_GATE_TARGETS)
    def test_each_shared_step_exists_as_its_own_target(self, target: str) -> None:
        makefile = (_REPO_ROOT / "Makefile").read_text(encoding="utf-8")

        assert f"\n{target}:" in makefile
        assert _recipe(target), f"{target} is declared with an empty recipe"

    @pytest.mark.unit
    @pytest.mark.parametrize("aggregate", ["quality-gates-steps"])
    def test_no_aggregate_target_respells_a_shared_step(self, aggregate: str) -> None:
        owned = {line for target in _SHARED_GATE_TARGETS for line in _recipe(target)}
        repeated = [
            line
            for line in _recipe(aggregate)
            # Compared against the targets' own recipe lines, so this keeps
            # holding if a flag changes — it is the duplication that is forbidden, not a literal.
            if line in owned
        ]

        assert repeated == [], (
            f"{aggregate} repeats a step that already has a target: {repeated}. "
            "Call `$(MAKE) --no-print-directory gate-<name>` instead."
        )

    @pytest.mark.unit
    def test_the_doctor_names_targets_that_exist(self) -> None:
        source = (_REPO_ROOT / "scripts" / "doctor_ai_context.py").read_text(encoding="utf-8")
        makefile = (_REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        named = set(re.findall(r'"(gate-[a-z]+)"', source))

        assert named, "the doctor names no gate target at all"
        missing = sorted(target for target in named if f"\n{target}:" not in makefile)
        assert missing == [], f"the doctor would run targets that do not exist: {missing}"

    # Restricting this check to the Makefile is how three stale copies survived unnoticed:
    # .github/workflows/ci.yml ran mypy over four roots where the gate covers five and installed
    # it with `--with mypy` instead of the pin; the generated context map handed an agent a
    # lint command still naming top-level script paths that moved into scripts/ long ago, and a
    # type check covering `project` alone. Each was a command someone could run and believe.
    # Only the two steps that carry a source list. `uv lock --check` and
    # `run_all_tests.py --skip-functional` take no arguments that can go stale, and they appear
    # legitimately as recommended commands in validator playbooks and skill prose —
    # forbidding them there would be a rule with no defect behind it.
    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("tool", "pattern"),
        [
            ("ruff", re.compile(r"(?:uv run |uv run --with ruff )ruff (?:check|format)\s+\w")),
            ("mypy", re.compile(r"(?:uv run |uv run --with mypy )mypy\s+\w")),
            # bandit is included because the CI job spells the whole command
            # itself, so a flag added to the target would leave CI scanning with the old one and
            # nobody would see the two diverge.
            ("bandit", re.compile(r"(?:uv run |uv run --with bandit )bandit\s+-")),
        ],
    )
    def test_no_file_outside_the_makefile_respells_a_tool_step(
        self, tool: str, pattern: re.Pattern[str]
    ) -> None:
        # The Makefile is where these belong, and this test file quotes them in
        # its own patterns, so both are excluded. Everything else — CI, generators, skills, docs —
        # must go through the target.
        listed = run(
            ["git", "ls-files", "-z"], cwd=_REPO_ROOT, capture_output=True, text=True, check=True
        )
        exempt = {"Makefile", "tests/template/test_gate_recipes.py"}
        offenders: list[str] = []
        for name in listed.stdout.split("\0"):
            if not name or name in exempt:
                continue
            path = _REPO_ROOT / name
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for line in text.splitlines():
                # A comment quoting the old command is documentation of what not
                # to run, and a commented-out command is not a second spelling — nothing executes
                # either. Without this the guard failed on the very comment explaining the fix.
                if line.lstrip().startswith("#"):
                    continue
                if pattern.search(line):
                    offenders.append(f"{name}: {line.strip()[:110]}")

        assert offenders == [], (
            f"a second spelling of the {tool} step lives outside the Makefile: {offenders}. "
            "Call the gate-* target instead."
        )


# If `security-scan` were only a lane of `make ci-local`, `make quality-gates` would be
# green on code bandit would reject, and only the pipeline could see it. Nobody runs `ci-local`
# between edits; that is what makes the difference load-bearing.
class TestTheSecurityScanIsPartOfTheGate:
    @pytest.mark.unit
    def test_the_gate_runs_the_security_scan(self) -> None:
        recipe = "\n".join(_recipe("quality-gates-steps"))

        assert "security-scan" in recipe, (
            "quality-gates-steps must call security-scan; without it `make quality-gates` is "
            "green on anything only bandit would catch."
        )

    @pytest.mark.unit
    def test_the_gate_calls_the_target_instead_of_respelling_bandit(self) -> None:
        # Same rule as the shared gate-* targets above — one spelling per command.
        # A bare bandit invocation here plus the one inside `security-scan` is two flag lists to
        # keep in step, which is the defect class this file exists for.
        recipe = "\n".join(_recipe("quality-gates-steps"))

        assert "bandit" not in recipe


# This pins tool behaviour, not a recipe, because the behaviour is what made the gap above
# expensive. In the field an agent put `# nosec B608` on the closing-paren line of a multi-line
# query — reviewable-looking, and suppressing nothing, since bandit matches the marker against
# the exact line it reports the issue on. Neither half of this is guesswork now: both directions
# run the real command.
class TestBanditResolvesNosecByLine:
    # Returns bandit's completed run, unasserted.
    @staticmethod
    def _scan(tmp_path: Path, source: str) -> CompletedProcess[str]:
        package = tmp_path / "project"
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "queries.py").write_text(source, encoding="utf-8")
        # `--project` points uv at this repository's environment, where bandit is
        # pinned, while the scan itself reads the throwaway package under `cwd`.
        return run(
            ["uv", "run", "--project", str(_REPO_ROOT), "bandit", "-q", "-r", "project", "-ll"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

    @pytest.mark.unit
    def test_a_marker_on_the_closing_paren_line_suppresses_nothing(self, tmp_path: Path) -> None:
        result = self._scan(
            tmp_path,
            "columns = 'id, title'\n"
            "QUERY = (\n"
            '    f"SELECT {columns} FROM reference_tasks WHERE id = %s"\n'
            ")  # nosec B608\n",
        )

        assert result.returncode != 0, (
            f"bandit accepted a marker on the closing-paren line:\n{result.stdout}{result.stderr}"
        )
        assert "B608" in result.stdout + result.stderr

    @pytest.mark.unit
    def test_a_marker_on_the_literals_own_line_suppresses_the_finding(self, tmp_path: Path) -> None:
        result = self._scan(
            tmp_path,
            "columns = 'id, title'\n"
            "QUERY = (\n"
            '    f"SELECT {columns} FROM reference_tasks WHERE id = %s"  # nosec B608\n'
            ")\n",
        )

        assert result.returncode == 0, (
            f"bandit flagged a correctly suppressed finding:\n{result.stdout}{result.stderr}"
        )


class TestTheWorktreeDatabaseIsThisWorktreesAlone:
    @pytest.mark.unit
    def test_the_project_name_is_derived_from_the_whole_path(self) -> None:
        makefile = (_REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        assert re.search(r"(?m)^WORKTREE_HASH .*CURDIR", makefile)
        assert "WORKTREE_PROJECT := wt-$(WORKTREE_HASH)" in makefile
        assert "WORKTREE_DB_COMPOSE := docker compose -p $(WORKTREE_PROJECT)" in makefile

    @pytest.mark.unit
    def test_disabled_database_never_calls_docker(self, tmp_path: Path) -> None:
        shim = tmp_path / "docker"
        shim.write_text('#!/bin/sh\ntouch "$DOCKER_CALLED"\nexit 8\n', encoding="utf-8")
        shim.chmod(0o755)
        seen = tmp_path / "docker-called"
        env = {
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "DOCKER_CALLED": str(seen),
            "POSTGRES_ENABLED": "false",
        }
        result = run(
            ["make", "-s", "db-up-worktree"],
            cwd=_REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 0, result.stderr
        assert "POSTGRES_ENABLED=false" in result.stdout
        assert not seen.exists()


# Every job in .github/workflows/ci.yml and the local command that covers it.
# The value is either a `make` target `ci-local` runs as one of its lanes, or the sentinel
# below for a job whose check is a step inside `make quality-gates` rather than a lane of its own.
# This table is the coupling between the pipeline and the local command, checked here as code
# rather than left as a comment nobody verifies.
_INSIDE_THE_GATE_SUITE = "inside make quality-gates"
_CI_JOB_TO_LOCAL_COVER: dict[str, str] = {
    "quality-gates": "quality-gates",
    # Not _INSIDE_THE_GATE_SUITE: this job no longer runs the gate at all, only the two
    # DB-relevant steps (gate-tests, validate_migrations.py) under POSTGRES_ENABLED=false.
    "no-postgres-path": "gate-tests",
    "functional-tests": "test-e2e",
    "security": _INSIDE_THE_GATE_SUITE,
    "dependency-audit": "audit-deps",
    "diff-coverage": "diff-coverage",
    "secret-scan": _INSIDE_THE_GATE_SUITE,
    "type-check": _INSIDE_THE_GATE_SUITE,
    "product-from-template": "check-product",
}


def _ci_job_names() -> set[str]:
    workflow = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    # `on:` declares `push:` at the same indentation as a job, so a regex over the
    # whole file reports a job named "push". Cut at the `jobs:` key first.
    _, _, jobs_block = workflow.partition("\njobs:\n")
    return {match.group(1) for match in re.finditer(r"(?m)^  ([a-z0-9-]+):\s*$", jobs_block)}


# A workflow nobody watches can quietly drift from the local command that claims to mirror
# it — once, this pipeline was believed dead while it kept running the whole time, green, on
# every push to main, and the drift stayed invisible because both stayed green. Two of these
# tests exist so adding or removing a job cannot be a silent decision.
class TestPipelineAndLocalCommandCoverTheSameGround:
    @pytest.mark.unit
    def test_every_ci_job_has_a_declared_local_cover(self) -> None:
        jobs = _ci_job_names()

        assert jobs, "no jobs parsed out of ci.yml — the parser, not the workflow, is broken"
        # What this can prove is coverage of the job LIST, both ways. What it
        # cannot prove is that a job and its lane run equivalent commands; that claim lives in the
        # table above and is a human's to keep true.
        assert sorted(jobs) == sorted(_CI_JOB_TO_LOCAL_COVER), (
            "ci.yml and the local-cover table disagree. Add the new job to "
            "_CI_JOB_TO_LOCAL_COVER with the lane that covers it, or add a lane to `ci-local`."
        )

    @pytest.mark.unit
    def test_every_named_lane_exists_in_ci_local(self) -> None:
        # Only the lines that invoke something count — every lane is preceded by
        # an `@echo "===> 1/6 quality-gates"` banner naming it, so a test that read the whole
        # recipe as one string stayed green even after deleting the invocation and leaving the
        # banner behind. Measured: removing the `$(MAKE) ... quality-gates` line passed. The echo
        # lines are stripped first.
        invocations = "\n".join(
            line for line in _recipe("ci-local") if not line.startswith("echo ")
        )
        named_targets = {
            target for target in _CI_JOB_TO_LOCAL_COVER.values() if target != _INSIDE_THE_GATE_SUITE
        }

        missing = sorted(target for target in named_targets if target not in invocations)
        assert missing == [], (
            f"the table maps a CI job onto a lane `ci-local` does not run: {missing}"
        )

    @pytest.mark.unit
    def test_every_announced_lane_actually_runs_something(self) -> None:
        # The test above cannot see a deleted lane whose target name still appears
        # elsewhere in the recipe, so removing one invocation can leave the name behind and every
        # assertion green. What no substring check can fake is the arithmetic: the recipe announces
        # `===> i/N` for each lane, so N banners must be matched by N commands.
        # `_recipe` strips the leading `@`, so a banner arrives as
        # `echo "===> 1/5 quality-gates"`.
        lines = [line for line in _recipe("ci-local") if line]
        banners = re.findall(r'echo "===> (\d+)/(\d+) ', "\n".join(lines))
        commands = [line for line in lines if not line.startswith("echo ")]

        assert banners, "ci-local no longer announces its lanes; this test reads those banners"
        # Three claims the recipe makes about itself, each checkable: the lanes are
        # numbered from one without a gap, every banner agrees on the total, and the total is the
        # number of commands. The closing `===> ci-local: all lanes passed` line carries no
        # numbering and is not a lane, which is why the pattern requires `i/N`.
        assert [index for index, _ in banners] == [str(n) for n in range(1, len(banners) + 1)]
        assert {total for _, total in banners} == {str(len(banners))}, (
            f"the lane banners disagree about how many lanes there are: {sorted(banners)}"
        )
        assert len(commands) == len(banners), (
            f"ci-local announces {len(banners)} lanes and runs {len(commands)} commands"
        )

    @pytest.mark.unit
    def test_the_gate_job_refuses_a_stale_generated_artifact(self) -> None:
        # Locally the gate regenerates a stale artifact and prints a notice,
        # because the fix is always the same command. In the pipeline there is nobody to rerun the
        # generator, so the same situation has to fail instead — otherwise "CI is green" and "the
        # local gate is green" stop meaning the same thing. The flag was documented in the
        # Makefile as something the pipeline sets, while the pipeline itself did not set it.
        # Only one job runs `make quality-gates` now — `no-postgres-path` calls
        # `gate-tests` and the migration validator directly, neither of which touches a generated
        # artifact, so there is nothing there for STRICT_GENERATED to guard.
        workflow = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        strict_lanes = workflow.count('STRICT_GENERATED: "1"')

        assert strict_lanes == 1, (
            f"expected the one full quality-gates job to set STRICT_GENERATED, found {strict_lanes}"
        )


# `make migrate` carried a help annotation for months and was missing from the permission
# allowlist — the one target of nineteen that stopped an agent mid-task with a permission prompt.
# Two lists of the same commands, kept in step by nobody, is the same defect class the
# GENERATED_PATHS list already fixed for the hooks.
class TestDocumentedTargetsRunWithoutAPrompt:
    @pytest.mark.unit
    def test_every_documented_target_is_pre_approved(self) -> None:
        # The help annotations are what `make help` prints, which is where the
        # wrapper now sends the reader instead of carrying a second copy of the list. This compares
        # what an agent is told to run against what it may run without asking. A
        # target that should stay behind a prompt belongs in the exemption tuple below with the
        # reason written down — not silently absent from one of the two lists.
        # Project conversion and Git configuration are explicit opt-ins.
        exempt_from_pre_approval = ("bootstrap", "init-project", "install-hooks")
        makefile = (_REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        settings = json.loads(
            (_REPO_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8")
        )

        documented = {
            match.group(1) for match in re.finditer(r"(?m)^([a-z0-9-]+):[^#\n]*##", makefile)
        }
        approved = {
            match.group(1)
            for rule in settings["permissions"]["allow"]
            if (match := re.match(r"Bash\(make ([a-z0-9-]+)", rule))
        }

        assert documented, "no target carries a help annotation"
        missing = sorted(documented - approved - set(exempt_from_pre_approval))
        assert missing == [], (
            f"documented but not pre-approved, so an agent hits a permission prompt: {missing}. "
            "Add each to permissions.allow in .claude/settings.json."
        )


# Measured. An A/B measurement ran the same task twice, and the ONLY red gate either arm
# saw was `drift.generated.outdated` — a generated map left behind by an edit, fixed by the same
# command both times. Two out of two, plus three more in one session. A
# step whose remedy is always the identical command is a ritual, not a check.
class TestGeneratedArtifactsAreRefreshedNotReported:
    @pytest.mark.unit
    def test_the_gate_refreshes_before_it_checks(self) -> None:
        recipe = _recipe("quality-gates")

        assert any("refresh-generated-unless-strict" in line for line in recipe), (
            f"quality-gates must refresh generated artifacts before checking them; recipe: {recipe}"
        )
        refresh_at = next(
            index for index, line in enumerate(recipe) if "refresh-generated-unless-strict" in line
        )
        steps_at = next(index for index, line in enumerate(recipe) if "--run-quality-gates" in line)
        assert refresh_at < steps_at, "the refresh has to happen before the checks, not after"

    @pytest.mark.unit
    def test_ci_local_asks_for_the_strict_behaviour(self) -> None:
        # ci-local answers "would the pipeline pass?". There a stale artifact is a
        # failure — fixing it on the fly would hide exactly what the pipeline would reject.
        # Lines that INVOKE the gate, not the `echo` announcing the lane — without
        # this filter, a banner mentioning quality-gates would match and count as a lane on its own.
        gate_lanes = [
            line for line in _recipe("ci-local") if "quality-gates" in line and "$(MAKE)" in line
        ]

        assert gate_lanes, "ci-local no longer runs quality-gates at all"
        assert all("STRICT_GENERATED=1" in line for line in gate_lanes), (
            f"every ci-local gate lane must be strict about generated artifacts: {gate_lanes}"
        )
        assert all("STRICT_RUFF=1" in line for line in gate_lanes), (
            f"every ci-local gate lane must be strict about Python it could fix: {gate_lanes}"
        )

    @pytest.mark.unit
    def test_the_hook_reads_the_generated_paths_from_the_makefile(self) -> None:
        # The hook's own copy had drifted once — it named six of the eight outputs,
        # so a regenerated file went unstaged and the commit passed with the output left behind.
        hook = (_REPO_ROOT / ".githooks" / "pre-commit").read_text(encoding="utf-8")

        assert "make -s print-generated-paths" in hook
        assert "CLAUDE.md AGENTS.md" not in hook

    # Verify the list names real outputs, so the refresh and the hook act on something.
    @pytest.mark.unit
    def test_every_declared_generated_path_exists(self) -> None:
        listed = run(
            ["make", "-s", "print-generated-paths"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        paths = listed.stdout.split()

        assert paths, "GENERATED_PATHS is empty"
        missing = [name for name in paths if not (_REPO_ROOT / name).exists()]
        assert missing == [], f"GENERATED_PATHS names things that do not exist: {missing}"


# Verify the PreToolUse hook is installed and actually denies a write to every generated
# path, running the hook rather than reading it.
# CLAUDE.md's comment says "Do not edit this file manually" and the AGENTS.md bullet it
# imports says both wrappers "are generated and must not be edited directly" — enforced only here. The drift check cannot catch this any more: once the gate
# refreshes generated artifacts itself, a hand edit is simply overwritten on the next run and the
# work disappears silently. The hook is the only place the agent still learns anything.
class TestGeneratedFilesRefuseTheEdit:
    # Run the hook against one absolute path and return its decision, or None for allow.
    # cwd: Repository the hook resolves its generated list from.
    # Returns the permissionDecision, or None when the hook stayed silent.
    @staticmethod
    def _decision(path: str, cwd: Path = _REPO_ROOT) -> str | None:
        payload = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": path}})
        result = run(
            [str(_REPO_ROOT / ".agents" / "hooks" / "pre-edit-guard.sh")],
            input=payload,
            cwd=cwd,
            env=hermetic_env(),
            capture_output=True,
            text=True,
            check=True,
        )
        if not result.stdout.strip():
            return None
        return str(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"])

    @pytest.mark.unit
    def test_the_hook_is_registered_for_every_writing_tool(self) -> None:
        settings = json.loads(
            (_REPO_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8")
        )
        entries = settings["hooks"]["PreToolUse"]
        commands = [hook["command"] for entry in entries for hook in entry["hooks"]]

        assert ".agents/hooks/pre-edit-guard.sh" in commands
        matchers = [entry["matcher"] for entry in entries]
        assert any(
            {"Edit", "Write", "MultiEdit"} <= set(matcher.split("|")) for matcher in matchers
        ), f"the guard must cover every writing tool; matchers are {matchers}"

    @pytest.mark.unit
    def test_every_generated_path_is_refused(self) -> None:
        listed = run(
            ["make", "-s", "print-generated-paths"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        allowed = [
            name
            for name in listed.stdout.split()
            if self._decision(str(_REPO_ROOT / name)) != "deny"
        ]

        assert allowed == [], f"the guard let a generated path through: {allowed}"

    # No entry in GENERATED_PATHS is a directory today — `.claude/commands` was the
    # last one and it left with its generator. The branch stays because a project that generates a
    # directory needs it, and it is exercised here against a synthetic entry so that removing the
    # branch turns this red rather than passing on an empty case.
    @pytest.mark.unit
    def test_a_file_inside_a_generated_directory_is_refused(self, tmp_path: Path) -> None:
        # Without git's own variables: run from the pre-commit hook, an inherited GIT_DIR made this
        # re-initialise the repository being committed and set core.bare=true on its main checkout.
        run(["git", "init", "-q"], cwd=tmp_path, check=True, env=hermetic_env())
        (tmp_path / "Makefile").write_text(
            "print-generated-paths:\n\t@echo rendered\n", encoding="utf-8"
        )
        rendered = tmp_path / "rendered"
        rendered.mkdir()
        page = rendered / "page.md"
        page.write_text("generated", encoding="utf-8")

        assert self._decision(str(page), cwd=tmp_path) == "deny"

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "name",
        [
            "docs/agent_rules.md",
            ".agents/skills/add-vertical/SKILL.md",
            "project/core/logging/logger.py",
            "README.md",
        ],
    )
    def test_hand_written_sources_are_left_alone(self, name: str) -> None:
        assert self._decision(str(_REPO_ROOT / name)) is None

    # The same file under another spelling passed until 2026-09-28 (round-4 finding K3); a patch
    # names files relative to the root, Edit and Write absolutely.
    @pytest.mark.unit
    @pytest.mark.parametrize(
        "spelling",
        ["./AGENTS.md", "docs/../AGENTS.md", str(_REPO_ROOT / "docs" / ".." / "CLAUDE.md")],
    )
    def test_every_spelling_of_a_generated_path_is_refused(self, spelling: str) -> None:
        assert self._decision(spelling) == "deny"

    @pytest.mark.unit
    def test_an_unreadable_payload_allows_rather_than_blocks(self) -> None:
        # Failing closed here would block every edit in the repository on a machine
        # without jq or python3 — a guard that bricks the workspace is worse than the drift it stops.
        result = run(
            [str(_REPO_ROOT / ".agents" / "hooks" / "pre-edit-guard.sh")],
            input="not json at all",
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )

        assert result.stdout.strip() == ""


class TestBothAgentsRunTheSameGuard:
    # Repository-relative path both agent configurations must name.
    GUARD = ".agents/hooks/pre-edit-guard.sh"

    # apply_patch is the one Claude Code has no equivalent of, and it is how Codex
    # edits a file by default — a matcher that lists only Edit and Write would leave the ordinary
    # path unguarded while looking configured.
    @pytest.mark.unit
    def test_codex_registers_the_guard_for_its_writing_tools(self) -> None:
        config = json.loads((_REPO_ROOT / ".codex" / "hooks.json").read_text(encoding="utf-8"))
        entries = config["hooks"]["PreToolUse"]
        matchers = " ".join(entry.get("matcher", "") for entry in entries)
        commands = [hook["command"] for entry in entries for hook in entry["hooks"]]

        assert self.GUARD in " ".join(commands)
        for tool in ("Edit", "Write", "apply_patch"):
            assert tool in matchers

    # Codex sends the whole patch as `tool_input.command`. A guard that only knew
    # `file_path` would return silence here — allowing every Codex edit while every Claude Code
    # edit was refused, which is worse than no guard because it looks like one.
    @pytest.mark.unit
    def test_a_patch_naming_a_generated_file_is_refused(self) -> None:
        patch_body = "*** Begin Patch\n*** Update File: CLAUDE.md\n@@\n-was\n+now\n*** End Patch"
        payload = json.dumps({"tool_name": "apply_patch", "tool_input": {"command": patch_body}})

        result = run(
            [str(_REPO_ROOT / ".agents" / "hooks" / "pre-edit-guard.sh")],
            input=payload,
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )

        decision = json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"]
        assert decision == "deny"

    @pytest.mark.unit
    def test_both_agent_configurations_name_the_one_script(self) -> None:
        claude = (_REPO_ROOT / ".claude" / "settings.json").read_text(encoding="utf-8")
        codex = (_REPO_ROOT / ".codex" / "hooks.json").read_text(encoding="utf-8")

        assert self.GUARD in claude
        assert self.GUARD in codex
        assert len(_copies_outside_nested_checkouts(_REPO_ROOT, "**/pre-edit-guard.sh")) == 1

    # The count above was a plain `**/` glob, which counts the guard once per
    # checkout. `git worktree add .claude/worktrees/<name>`, which this template's own workflow
    # asks for, put a second copy in the tree and turned this test red with nothing in the
    # repository changed — reproduced on the main checkout after PR 11 while every worktree stayed
    # green. A git worktree carries a `.git` file at its own root, and that is what tells a nested
    # checkout apart from an agent that really did grow its own copy.
    @pytest.mark.unit
    def test_a_nested_checkout_is_not_a_second_copy(self, tmp_path: Path) -> None:
        (tmp_path / ".agents" / "hooks").mkdir(parents=True)
        (tmp_path / ".agents" / "hooks" / "pre-edit-guard.sh").write_text("#!/bin/sh\n")
        nested = tmp_path / ".claude" / "worktrees" / "review"
        (nested / ".agents" / "hooks").mkdir(parents=True)
        (nested / ".agents" / "hooks" / "pre-edit-guard.sh").write_text("#!/bin/sh\n")
        (nested / ".git").write_text("gitdir: /elsewhere/.git/worktrees/review\n")

        copies = _copies_outside_nested_checkouts(tmp_path, "**/pre-edit-guard.sh")

        assert [path.relative_to(tmp_path) for path in copies] == [
            Path(".agents/hooks/pre-edit-guard.sh")
        ]


# pattern: Glob relative to root, `**/` included when the search is recursive.
def _copies_outside_nested_checkouts(root: Path, pattern: str) -> list[Path]:
    copies: list[Path] = []
    for path in sorted(root.glob(pattern)):
        # Every directory between the match and the root, except the root itself —
        # whose own `.git` is the one this checkout is meant to have. A git worktree writes a
        # `.git` file at its root, a clone writes a directory; `exists()` covers both.
        enclosing = list(path.relative_to(root).parents)[:-1]
        if any((root / directory / ".git").exists() for directory in enclosing):
            continue
        copies.append(path)
    return copies


# stdout: Written to standard output before exiting, as `docker compose logs` would.
def _with_docker_shim(
    directory: Path, *, exit_code: int, stdout: str = "", container: str = "app-id"
) -> dict[str, str]:
    shim = directory / "docker"
    shim.write_text(
        "#!/bin/sh\n"
        f'case " $* " in *" ps "*) printf %s {shlex.quote(container)}; exit 0 ;; esac\n'
        f"printf '%s' {shlex.quote(stdout)}\nexit {exit_code}\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return {**os.environ, "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}"}


def _make(target: str, env: dict[str, str]) -> tuple[int, str]:
    result = run(["make", "-s", target], cwd=_REPO_ROOT, env=env, capture_output=True, text=True)
    return result.returncode, result.stdout


# Behavioural, with a fake `docker` on PATH — not a grep over the recipe. The first
# version pinned the words "mktemp" and "&&", and a reviewer rewrote the recipe to contain both
# while piping compose into the formatter exactly as before: 35 passed, exit 0 restored. Why the
# recipes do not use `set -o pipefail` is explained above the `logs` target in the Makefile.
class TestLogTargetsReportAFailedCompose:
    @pytest.mark.unit
    def test_logs_fails_when_compose_fails(self, tmp_path: Path) -> None:
        returncode, stdout = _make("logs", _with_docker_shim(tmp_path, exit_code=1))

        assert returncode != 0
        assert "(no events found)" not in stdout

    @pytest.mark.unit
    def test_logs_renders_an_empty_log_as_no_events(self, tmp_path: Path) -> None:
        returncode, stdout = _make("logs", _with_docker_shim(tmp_path, exit_code=0))

        assert returncode == 0
        assert "(no events found)" in stdout

    # LOGS_DIR is pinned to a tmp_path, not this checkout's own logs/. That
    # directory is written into by whatever container is actually running this checkout, and a
    # before/after glob compared against it went red whenever that happened mid-test — the new
    # file it saw was somebody else's write, not this recipe's. See
    # test_logs_raw_is_unaffected_by_files_already_in_the_repositorys_own_logs_dir below for the
    # trap that pins this isolation.
    @pytest.mark.unit
    def test_logs_raw_fails_and_leaves_no_file_when_compose_fails(self, tmp_path: Path) -> None:
        logs_dir = tmp_path / "logs"
        env = {**_with_docker_shim(tmp_path, exit_code=1), "LOGS_DIR": str(logs_dir)}

        returncode, _ = _make("logs-raw", env)

        assert returncode != 0
        assert list(logs_dir.glob("container-*.ndjson")) == []

    @pytest.mark.unit
    def test_logs_raw_prints_the_file_it_wrote(self, tmp_path: Path) -> None:
        logs_dir = tmp_path / "logs"
        line = '{"event_id":"probe"}\n'
        env = {**_with_docker_shim(tmp_path, exit_code=0, stdout=line), "LOGS_DIR": str(logs_dir)}

        returncode, stdout = _make("logs-raw", env)
        written = Path(stdout.strip())

        assert returncode == 0
        assert written.parent == logs_dir
        assert written.read_text(encoding="utf-8") == line

    # Trap for the LOGS_DIR isolation above — a decoy file in the real logs/ changes nothing.
    # This guards what the two tests above can get wrong: a file appearing in this
    # checkout's own logs/ while they run, from a source that has nothing to do with the recipe
    # under test. Writing that decoy here and staying green is the fix; reverting either test above
    # to compare against `_REPO_ROOT / "logs"` instead of an isolated LOGS_DIR turns this red,
    # since the decoy this test writes is then exactly the kind of concurrent write that would
    # break them.
    @pytest.mark.unit
    def test_logs_raw_is_unaffected_by_files_already_in_the_repositorys_own_logs_dir(
        self, tmp_path: Path
    ) -> None:
        # The decoy's name carries this test's own id, and the directory is
        # removed again when this test is what created it. A test that proves it leaves the real
        # logs/ alone must not be the thing that leaves a directory, or a file with a name someone
        # else might already be using, behind in it.
        real_logs_dir = _REPO_ROOT / "logs"
        created_the_directory = not real_logs_dir.exists()
        real_logs_dir.mkdir(exist_ok=True)
        decoy = real_logs_dir / f"container-decoy-{uuid4().hex}.ndjson"
        decoy.write_text('{"event_id":"someone-elses-write"}\n', encoding="utf-8")
        try:
            isolated_logs_dir = tmp_path / "logs"
            env = {
                **_with_docker_shim(tmp_path, exit_code=0, stdout='{"event_id":"probe"}\n'),
                "LOGS_DIR": str(isolated_logs_dir),
            }

            returncode, stdout = _make("logs-raw", env)

            assert returncode == 0
            assert Path(stdout.strip()).parent == isolated_logs_dir
            # The decoy is untouched — this recipe run never looked at the real logs/ at all.
            assert decoy.read_text(encoding="utf-8") == '{"event_id":"someone-elses-write"}\n'
        finally:
            decoy.unlink(missing_ok=True)
            if created_the_directory and not any(real_logs_dir.iterdir()):
                real_logs_dir.rmdir()

    # Verify the fix did not reach for the option dash does not have.
    @pytest.mark.unit
    @pytest.mark.parametrize("target", ["logs", "logs-raw"])
    def test_neither_recipe_relies_on_pipefail(self, target: str) -> None:
        assert "pipefail" not in "\n".join(_recipe(target))


@pytest.mark.parametrize("target", ["logs", "logs-raw"])
def test_a_missing_app_is_reported_as_a_failure(target: str, tmp_path: Path) -> None:
    env = {
        **_with_docker_shim(tmp_path, exit_code=0, container=""),
        "LOGS_PROJECT": "custom-project",
        "LOGS_DIR": str(tmp_path / "logs"),
    }
    result = run(["make", "-s", target], cwd=_REPO_ROOT, env=env, capture_output=True, text=True)

    assert result.returncode != 0
    assert "No app container for Compose project custom-project" in result.stderr


# The local gate formats and safe-fixes the Python a checkout changed before it checks, and names
# what it rewrote; STRICT_RUFF=1 turns that into a failure — ADR-012. bench2: ruff or mypy turned
# 79–86% of full gates red, and every format or lint failure had one fix.
class TestTheGateFixesLocallyAndFailsStrictly:
    @pytest.mark.unit
    def test_the_fast_gate_is_the_five_checks_after_the_fix(self) -> None:
        assert _recipe("gate-fast") == [
            "$(MAKE) --no-print-directory ruff-fix-unless-strict",
            "$(MAKE) --no-print-directory gate-format",
            "$(MAKE) --no-print-directory gate-lint",
            "$(MAKE) --no-print-directory gate-types",
            "$(UV) run python scripts/validate_architecture.py",
            "$(UV) run python scripts/validate_module_sizes.py",
        ]

    @pytest.mark.unit
    def test_the_full_gate_fixes_before_it_checks(self) -> None:
        recipe = _recipe("quality-gates")
        fix_at = next(i for i, line in enumerate(recipe) if "ruff-fix-unless-strict" in line)
        steps_at = next(i for i, line in enumerate(recipe) if "--run-quality-gates" in line)

        assert fix_at < steps_at

    @pytest.mark.unit
    def test_the_pipeline_and_the_hook_are_strict(self) -> None:
        workflow = (_REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        hook = (_REPO_ROOT / ".githooks" / "pre-commit").read_text(encoding="utf-8")

        assert workflow.count('STRICT_RUFF: "1"') == 1
        assert "STRICT_RUFF=1 make quality-gates" in hook

    @staticmethod
    def _repository(root: Path) -> Path:
        (root / "src").mkdir(parents=True)
        (root / "src" / "untouched.py").write_text("x  =  1\n", encoding="utf-8")
        (root / "src" / "edited.py").write_text("y = 1\n", encoding="utf-8")
        for command in (
            ["git", "init", "-q"],
            ["git", "add", "-A"],
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                "commit",
                "-qm",
                "0",
            ],
        ):
            run(command, cwd=root, env=hermetic_env(), check=True, capture_output=True)
        (root / "src" / "edited.py").write_text("import os\ny  =  2\n", encoding="utf-8")
        (root / "src" / "new.py").write_text("z  =  3\n", encoding="utf-8")
        # A space and a non-ASCII letter in one new path: split into words, or quoted by git, it
        # was never fixed — the independent check of step 8 found the first.
        (root / "src" / "with space").mkdir()
        (root / "src" / "with space" / "ёж.py").write_text("w  =  4\n", encoding="utf-8")
        return root

    # `uv run <tool>` answered by this environment's own tool, so the recipe runs in a throwaway
    # repository without uv building an environment for it there. STRICT_RUFF comes only from
    # `env`: CI's gate job and ci-local export it, and inherited it turned the local case into the
    # strict one — the recipe fixed nothing and this test failed there and nowhere else. The outer
    # make's own variables go for the same reason: `make quality-gates STRICT_RUFF=1` hands the flag
    # down in MAKEFLAGS, and the make started here takes it back from there.
    _MAKE_STATE = frozenset({"STRICT_RUFF", "MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "MAKELEVEL"})

    @classmethod
    def _fix(cls, repo: Path, shim_dir: Path, **env: str) -> CompletedProcess[str]:
        inherited = {
            key: value for key, value in hermetic_env().items() if key not in cls._MAKE_STATE
        }
        shim = shim_dir / "uv"
        shim.write_text(
            f'#!/bin/sh\n[ "$1" = run ] && shift\ntool=$1\nshift\n'
            f'exec "{Path(sys.executable).parent}/$tool" "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(0o755)
        return run(
            [
                "make",
                "-s",
                "-f",
                str(_REPO_ROOT / "Makefile"),
                "ruff-fix-unless-strict",
                f"UV={shim}",
                "PYTHON_SOURCES=src",
            ],
            cwd=repo,
            env={**inherited, **env},
            capture_output=True,
            text=True,
        )

    @pytest.mark.unit
    def test_changed_python_is_fixed_and_named_and_untouched_python_is_left(
        self, tmp_path: Path
    ) -> None:
        repo = self._repository(tmp_path / "repo")

        first = self._fix(repo, tmp_path)
        again = self._fix(repo, tmp_path)

        assert first.returncode == 0, first.stderr
        assert first.stderr == ""
        assert "src/edited.py" in first.stdout and "src/new.py" in first.stdout
        assert "src/with space/ёж.py" in first.stdout
        assert "untouched" not in first.stdout
        assert (repo / "src" / "edited.py").read_text(encoding="utf-8") == "y = 2\n"
        assert (repo / "src" / "new.py").read_text(encoding="utf-8") == "z = 3\n"
        assert (repo / "src" / "with space" / "ёж.py").read_text(encoding="utf-8") == "w = 4\n"
        assert (repo / "src" / "untouched.py").read_text(encoding="utf-8") == "x  =  1\n"
        assert again.stdout == ""

    # `make quality-gates STRICT_RUFF=1` puts the flag in MAKEFLAGS, not in the environment, and a
    # make started under it takes the flag back from there: this test ran strict and failed, the
    # independent check of 2026-09-25 found, while CI — which exports the flag — stayed green.
    @pytest.mark.unit
    def test_a_strict_flag_the_outer_make_was_given_does_not_reach_the_local_case(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MAKEFLAGS", " -- STRICT_RUFF=1")
        monkeypatch.setenv("MAKEOVERRIDES", "${-*-command-variables-*-}")
        repo = self._repository(tmp_path / "repo")

        result = self._fix(repo, tmp_path)

        assert result.returncode == 0, result.stderr
        assert "src/edited.py" in result.stdout
        assert (repo / "src" / "edited.py").read_text(encoding="utf-8") == "y = 2\n"

    @pytest.mark.unit
    def test_strict_changes_nothing(self, tmp_path: Path) -> None:
        repo = self._repository(tmp_path / "repo")

        result = self._fix(repo, tmp_path, STRICT_RUFF="1")

        assert result.returncode == 0 and result.stdout == ""
        assert (repo / "src" / "edited.py").read_text(encoding="utf-8") == "import os\ny  =  2\n"
        assert (repo / "src" / "new.py").read_text(encoding="utf-8") == "z  =  3\n"

    # The hook checks the working tree and git commits the index; a Python file staged and then
    # edited again is two files, and the check would pass one while the commit carried the other.
    @pytest.mark.unit
    @pytest.mark.parametrize("edited_again", [True, False])
    def test_the_hook_refuses_python_staged_and_then_edited_again(
        self, tmp_path: Path, edited_again: bool
    ) -> None:
        repo = self._repository(tmp_path / "repo")
        run(["git", "add", "src/edited.py"], cwd=repo, env=hermetic_env(), check=True)
        if edited_again:
            (repo / "src" / "edited.py").write_text("y = 3\n", encoding="utf-8")

        result = run(
            ["sh", str(_REPO_ROOT / ".githooks" / "pre-commit")],
            cwd=repo,
            env=hermetic_env(),
            capture_output=True,
            text=True,
        )

        refused = "stage all of it or none" in result.stdout
        assert refused is edited_again, result.stdout
        if edited_again:
            assert result.returncode == 1 and "src/edited.py" in result.stdout
        else:
            # Past the refusal the hook runs the gate, which this throwaway repository has not got.
            assert "running quality gates" in result.stdout


# A fake `uv` in place of the real one: behavioural, like the shims above. `set +e` let the recipe
# run pip-audit over whatever a failed `uv export` had left, and an unpinned `--with pip-audit`
# resolved a new release on any run — two ways for the audit to answer about a list or a tool
# nobody chose.
class TestAuditDepsAuditsOnlyAnExportThatSucceeded:
    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("export_status", "audit_status", "audited", "passes"),
        [(1, 0, False, False), (0, 1, True, False), (0, 0, True, True)],
    )
    def test_audit_runs_a_pinned_tool_on_a_whole_export(
        self, tmp_path: Path, export_status: int, audit_status: int, audited: bool, passes: bool
    ) -> None:
        calls = tmp_path / "calls"
        fake_uv = tmp_path / "uv"
        fake_uv.write_text(
            f'#!/bin/sh\necho "$*" >> {shlex.quote(str(calls))}\n'
            f'case "$1" in export) echo "idna==3.10"; exit {export_status};; '
            f"run) exit {audit_status};; esac\n",
            encoding="utf-8",
        )
        fake_uv.chmod(0o755)

        result = run(
            ["make", "-s", "audit-deps", f"UV={fake_uv}"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
        )

        runs = [
            line
            for line in calls.read_text(encoding="utf-8").splitlines()
            if line.startswith("run ")
        ]
        assert (result.returncode == 0) is passes, result.stdout + result.stderr
        assert bool(runs) is audited
        assert all("--with pip-audit==" in line for line in runs), runs


@pytest.mark.unit
@pytest.mark.parametrize(
    ("day", "version", "active"),
    [
        ("20261211", "3.11.9", False),
        ("20261212", "3.11.9", True),
        ("20261218", "3.11.9", True),
        ("20261219", "3.11.9", False),
        ("20261212", "3.11.90", False),
        ("20261212", "3.13.0", False),
    ],
)
def test_audit_exception_is_limited_to_the_approved_window_and_pin(
    tmp_path: Path, day: str, version: str, active: bool
) -> None:
    date = tmp_path / "date"
    date.write_text(f'#!/bin/sh\n[ "$*" = "-u +%Y%m%d" ] || exit 1\necho {day}\n')
    date.chmod(0o755)
    uv = tmp_path / "uv"
    uv.write_text(
        f'#!/bin/sh\nif [ "$1" = export ]; then echo "orjson=={version}"; exit 0; fi\n'
        'echo "args: $*"\nexit 1\n'
    )
    uv.chmod(0o755)
    result = run(
        ["make", "-s", "audit-deps", f"UV={uv}"],
        cwd=_REPO_ROOT,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )
    # A different finding or tool failure must still fail the job during the exception.
    assert result.returncode != 0
    args = next(line for line in result.stdout.splitlines() if line.startswith("args: "))
    allowed = ["PYSEC-2026-4403", "PYSEC-2026-4405", "PYSEC-2026-4406"]
    assert re.findall(r"--ignore-vuln (\S+)", args) == (allowed if active else [])
