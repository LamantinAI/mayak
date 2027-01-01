# Shared Agent Wrapper Source

This file is the shared source generating `AGENTS.md`, the one operational contract, and the
`CLAUDE.md` that imports it. Codex reads `AGENTS.md` directly; Claude Code reads `CLAUDE.md` and
expands its `@AGENTS.md` import at session start, because Claude Code does not read `AGENTS.md`
itself. One document holds the rules either way — ADR-011.

Start here:
- **New service.** Create a repository with GitHub’s template action, then run `make bootstrap NAME="Service Name" DOMAIN="What it does" DB=postgres` (or `DB=none`). Bootstrap checks readiness and leaves the result for review.
- **Browser UI.** For a screen, website, redesign or visual fix, start with `docs/recipes/web.md`. When attached, use the project skill `mayak-web`. API-only work needs no client.
- **New feature.** Start with `.agents/skills/add-vertical`. For PostgreSQL, copy the twelve files and shared wiring of the reference vertical. For smaller changes, use the stateless or mock LLM recipe.
- **Fix or continue a service.** Read `PROJECT.md`, run `make init-project` if needed, then `make db-up-worktree` when the service uses PostgreSQL. Use `make gate-fast` while editing and `make verify` before handoff.

Task process:
- When the same cause fails a third time — the same error, whatever flags or command you changed around it — stop editing: write down the assumption you now doubt; if a gate named a rule ID, ask `uv run python scripts/doctor_ai_context.py --rule <rule_id>` for its playbook and read only the files it names; change one thing before rerunning.
- Never claim task completion without fresh `make verify` evidence. Quote its `verify: scope:` line and its final line verbatim and report any blocked checks. A final line that says `uncommitted paths only` or `project only` does not cover committed work: rerun with `DIFF_COMPARE_BRANCH=<starting commit>`.
- Hand off behavior, not a summary. For changed behavior state what the user does, what was expected and what you observed, and the command or test that shows it. For a removal also state what is gone and what still works. An existing check may be that evidence. A documentation-only change needs none of this.
- Before publishing, confirm that the user requested it and that the remote is the intended destination. Use an independent reviewer when the task calls for one.
- Prove a defect fix with a test that fails on the old behavior and passes with the fix. A new blocking validator rule ships with one failing example and several correct ones it must pass — earned by a real defect, not symmetry.

Working notes:
- Every Python file opens with `# SUMMARY:`, so `git grep -n '^# SUMMARY:' -- project` lists what each module is for; `git grep -n <name>` finds a symbol and who uses it — run it before naming a test, command or symbol in an answer; a name recalled rather than found is a guess.
- `PROJECT.md` is the current description of the product; update it when behavior changes. `README.md` covers running the service and points there. `docs/project_context.json` is required metadata — identity, integrations, template provenance: keep it valid, do not restate the product in it. This file covers only the kernel.
- `make db-up-worktree` remembers its loopback port; `make smoke-local` is a disposable HTTP probe. `make run-local` migrates then serves on loopback for local work. A start command you ship (`run_service.sh`, a process manager, the container's `APP_STARTUP_MODE=serve`) only serves — `make serve`; migrations are their own step (`make migrate`, `APP_STARTUP_MODE=migrate`), because an image that migrates on start cannot restart once the next release has migrated. See `docs/recipes/release-and-rollback.md`.
- `make gate-fast` formats changed Python, then checks lint, types, layers and module size. Full `make quality-gates` also refreshes agent docs and runs tests. `make verify` checks without auto-fixes, reports its scope, blocks `database="postgres"` projects when PostgreSQL is disabled, runs a read-only Alembic graph and PostgreSQL preflight before the quality gates, reports actual pytest counts for `tests/db` and Docker E2E, adds diff coverage and selects Docker E2E for runtime changes. Pass `DIFF_COMPARE_BRANCH` to verify a committed change against its prior snapshot. After a full test run, `make diff-coverage-report DIFF_COMPARE_BRANCH=<start>` gives the coverage verdict at once; the final evidence is still `make verify`.
- A query is verified by a test that runs it: repository tests go in `tests/db`, which `make test` runs against a real PostgreSQL database created for the session and migrated from nothing (`alembic upgrade head`, then `alembic check`), emptying every table before each test. A mocked pool proves only what its author imagined. See ADR-010.
- A write to a generated path is refused by `.agents/hooks/pre-edit-guard.sh`, naming the file — the list is `make print-generated-paths`, shared with the pre-commit hook and both agents.
- Read a trace with `make format-trace ARGS="<logfile>"` or `make logs` (a running container); see `docs/tracing.md` for span names, outcome filtering, and two silent-failure traps.
- Repeatable workflows belong in a versioned skill under `.agents/skills/`, not in this file.

How the kernel is shaped:
- Dependency direction is `domain -> application -> infrastructure`, enforced by `scripts/validate_architecture.py`: the domain is an allowlist (stdlib plus `project.domain`); application and infrastructure are blacklists. `get_layer_rules()` there gives each rule one of three levels — `runtime_enforced`, `guidance_only`, `not_enforced_in_validator` (unchecked outside the domain) — check which.
- Four files carry every wiring edit: `project/core/composition_root.py`, `project/core/service_registration.py`, `project/infrastructure/api/router_registration.py`, `project/infrastructure/api/dependencies.py`.
- The template ships exactly one worked vertical, `reference_task`, meant to be copied — a second would be a duplicate or a guess about your domain. In a project made from the template, `make init-project` has moved it out of `project/` into `.agents/skills/add-vertical/scaffold/`.
- The kernel ships no business pipeline. LLM access is `project/infrastructure/agents/llm_service.py`; `bind_tools` returns a bound copy — keep the return value. Mock mode replays every bound tool once before the summary — ADR-003. A provider failure becomes a domain error at the adapter boundary; a request the provider refused stays its own error, a 500 — ADR-009. Prompts live in `project/prompts/`; the kernel only checks at startup that the directory and the named file exist — loading them is the vertical's job.
- Heavy async resources open in the FastAPI lifespan and close via `cleanup_services()`; `scripts/validate_runtime_ownership.py` guards resource ownership, assignments to `app.state.services`, and env access.
- `/health/ready` reports every dependency but only some decide the verdict: services always, the database when used (ADR-006), LLM readiness only when `AGENT_LLM_READINESS_CRITICAL=true` (ADR-008, off by default). Container startup is controlled by `APP_STARTUP_MODE` (env only: `migrate-and-serve` default, `migrate`, `serve`; positional arguments are refused). `/health/ready` keeps unknown Alembic revisions green for rolling deploys and does not prove database compatibility — gate traffic on an independent domain probe, or enforce strict product schema checks when rolling out solely on `/health/ready`.
- The Python version policy is ADR-002, its numbers in `pyproject.toml` and `.python-version`. Concurrency across rows and a foreign key's deletion policy are ADR-007.

Where a fact goes — one fact, one place:
- Ask when the fact will be needed and write it there once — two copies drift and nothing notices.
- Needed while editing this file → a comment beside the code explaining the non-obvious constraint and why it matters.
- Needed while editing several files under one convention → `docs/adr/`, one dated decision per document, not repeated in every file it governs.
- When a decision rests on dated, bulky evidence, keep the conclusion and the number, and say how to reproduce the measurement rather than pasting the table.
- Documentation costs nothing against the size budget — `scripts/validate_module_sizes.py` charges only executable lines. A Python file opens with its header, `# FILE:` and `# SUMMARY:`. Avoid restating names and signatures — ADR-001.
- The template ships no external memory integration; a project that wants one keeps it in that project, not the kernel.

Validator authoring conventions:
- A `validate_*.py` shipping `--json` exposes `def main(argv: Sequence[str] | None = None) -> int`, parsed with `args = parser.parse_args([] if argv is None else argv)` so pytest's argv cannot leak in; its test calls `main()` directly. Otherwise, a bare `def main() -> int` with `parser.parse_args()` is footgun-immune too.
- Each new validator must: define stable `RULE_ID` constants; give its Issue dataclass a `severity` field (`"info"` for non-blocking); provide `get_<X>_rule_playbook(rule_id)`; join `failure_playbook` in `scripts/doctor_ai_context.py`.
