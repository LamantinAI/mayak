# Reading a Trace

The service logs semantic NDJSON with trace trees. This is the reference for reading one — what a
span name means, which log level a given outcome gets, and how to tell a routine rejection from a
real crash. `AGENTS.md` points here and states only the one command an agent reaches for at the
keyboard: `make format-trace ARGS="<logfile>"` (a local file) or `make logs` (a running container).

## Rendering a trace

- `make format-trace ARGS="<logfile>"` renders a local NDJSON file as a compact LLM-friendly text
  tree — only the **last** HTTP trace in it unless given `--all` (every one) or `--trace <ID>`
  (one trace). When multiple HTTP requests share one `trace_id` (for example via `traceparent`),
  each root `http_request` renders in start order with its own method, path, children, and
  `request.summary` matched consistently by `root_span_id` and its span ancestry; an unfinished
  start renders `INCOMPLETE` (including alongside `✗` when inner errors occurred), and conflicting,
  duplicate, or unknown-root summaries and orphan events appear under `[Unbound events]`.
  A missing intermediate finish preserves the ancestry recorded by its start. When the HTTP
  summary is missing, a recorded 5xx still marks the request as failed with the source
  `(span.finish)`. The reader never fabricates a summary. Trace
  summaries are prepended to the log file on application shutdown when deep trace is enabled.
- `make logs` renders the running container's semantic log as a trace tree; `make logs-raw` dumps
  the raw NDJSON under `logs/`. Both read the default Compose project for this directory.
  For a custom `docker compose -p NAME`, pass `LOGS_PROJECT=NAME` to Make.
  `db-up-worktree` starts the database only. `LINES=N` limits how far back to read;
  `ARGS="--trace <ID>"` narrows to one request.

## Reading the request you just made

Whatever ran after it — the `GET` checking what it created — is the last trace now, and the default
render shows that one; a line under the tree counting the hidden traces is the only sign. So:

1. Record: the service logs NDJSON to stdout, `mkdir -p logs && make run-local | tee
   logs/run.ndjson`; for a container, `make logs-raw` once the request is done.
2. Make the one request you want to read — your own endpoint; the kernel has none to stand in.
3. `make format-trace ARGS="logs/run.ndjson --all"`, then `--trace <ID>` with the full id or its unique prefix — the
   response's `x-request-id` header or the `trace_id` of its NDJSON lines; the tree prints eight
   characters of it. Supply more characters if the prefix matches multiple traces.

`ENABLE_FULL_TRACE=true` writes prompts and completions only to the per-run file
`logs/<timestamp>_pid<PID>_<nonce>.ndjson`. Console events keep timing and counters.
If opening the file fails, check stderr. The service can continue with console logs alone.
On POSIX the retention limit counts closed Mayak files. Current writers hold an advisory lock;
without POSIX locking, arrange external retention. Treat the files as user data (ADR-013).

## Filtering to real failures

Filter with `"outcome":"server_error"` in `request.summary`. `client_error` is 4xx and routine;
`ok` is 2xx/3xx; `cancelled` is a span cut short by something that is not an `Exception` — for an
HTTP request, uvicorn's graceful-shutdown timeout cancelling its task; `KeyboardInterrupt` and
`SystemExit` take the same path, logged at WARNING. Narrow to HTTP traffic with
`"span_name":"http_request"` — those summaries carry `status_code`. The summary emitted for
`application_lifecycle` at shutdown has no HTTP status. Check its outcome, `error_count` and
the worker cleanup event. A hard shutdown may leave no summary.

## Span names

Span names are read by the renderer, not only by people: `db.<vertical>.<operation>` for one
repository call, `agent.tool.<tool_name>` for one tool call inside an agent loop. The compact view
shows the tool name and, for that `agent.tool.` prefix only, the span's `input_params` inline.

An agent loop calls its tools through `run_tool(tool, arguments, shown=(...))` from
`project/infrastructure/agents/tool_runner.py`, which opens that span at INFO and records how many
characters came back. An argument named in `shown` — an id, an enum — is recorded as it is; every
other one as its type and size, since a tool argument is routinely what a user typed. Arguments that
miss the tool's schema raise `ToolArgumentsError`, naming each field and the problem — the text a
loop hands back to the model. Pydantic's message is kept only when it names no value
(`project/core/pydantic_errors.py`); any other error, a check of the tool's own included, is named by
field and type (ADR-013). That is the one error it rewrites, and it checks the schema before the
call to know it is one: an exception the tool's own body raises — a `ValidationError` on its own
data included — reaches the span as it is, message and traceback, so a tool must not put what the
user typed into one.
`tests/application/test_mock_agent_multi_tool_loop.py` is a loop to copy.

## A database call is a span an operator can see

Every repository method opens `db.<vertical>.<operation>` with `level=logging.INFO` and puts its
outcome in `span.output` — a row count, a found/not-found flag, rows written. Both halves were
measured on a live container:

- Without the spans, a request whose query returned the wrong rows rendered as `OK 200, 0 spans`,
  the same as a correct one. A span that records only its duration hides the same thing: a query
  that matched nothing and one that found the row read alike.
- A child span defaults to DEBUG and production runs at INFO, so a span left at its default exists
  and shows nothing — the same `0 spans` again.

The price, measured with a handler that writes nothing: 3 639 ns per span filtered against 21 682 ns
written — three spans per request at 1 000 rps is 1.1% of one core against 6.5%.

## A routine rejection is not a crash

A `ProjectError` caught inside a `logger.span(...)` is judged the way `exception_handlers.py` judges
it a moment later: `project.domain.exceptions.is_client_rejection` separates ERROR with a traceback
from WARNING without one. A routine 409 raised inside a `db.*` span used to read exactly like a
crash, and in both projects of a duel the real errors drowned in those tracebacks. The compact
renderer marks it `⚠`, distinct from `⊘` (cancelled) and `✗` (a genuine error). It shows the
rejection's type and the field it names — never its text, which is the client's (ADR-013); a 422
shows each failed field with pydantic's error type.

## A truncated LLM reply still reports success

`llm.call` carries the provider's `finish_reason` beside `success`. `length` means the reply was cut
off by an output-token or tool-schema limit, so it is logged at WARNING and marked `⚠` even though
`success` stayed `true` — a truncated tool argument otherwise reads as an ordinary successful call,
which cost one duel agent its whole live-run stage. Check `finish_reason` before trusting a green
`llm.call`, not just `success`.

## Operationalization

- `project/core/logging/trace_formatter.py` — the compact renderer: outcome coloring, the `⚠`/`⊘`/`✗`
  markers, and the `agent.tool.` `input_params` inline rendering.
- `project/domain/exceptions.py` — `is_client_rejection`.
- `Makefile` — `format-trace`, `logs`, `logs-raw`.
