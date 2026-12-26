# ADR-007: Autocommit Pool, Explicit Transactions for Multi-Statement Writes

## Status

Accepted (2026-08-24)

## Decision

The shared psycopg pool built in `composition_root.py` opens with `"autocommit": True`. Every
`execute()` on a borrowed connection commits on its own. A repository method that issues exactly one
statement needs nothing further. A method that must land two or more statements together — an
aggregate and its outbox row, an order and its line items — opts in to atomicity explicitly, inside
the connection block it already has:

```python
async with self._pool.connection() as connection:
    async with connection.transaction():
        await connection.execute(INSERT_AGGREGATE, (...))
        await connection.execute(INSERT_OUTBOX_ROW, (...))
```

## Rationale

Autocommit is right for the shape this template actually ships: every method in the reference
vertical's repository opens a connection, issues exactly one `execute()` or `cursor.execute()`, and
returns. There is no second statement to fall out of step with the first. Autocommit also closes a
real footgun that a manually-committed pool has and this one does not: without it, a method that
forgets `connection.commit()` leaves the connection sitting inside an open transaction when it goes
back to the pool, and the next unrelated request that borrows it inherits that open transaction,
blind to why.

It stops being right the moment a vertical needs two statements to land together. With autocommit on,
each `execute()` commits independently, so a crash or an exception between the two leaves the first
permanently written and the second never attempted — a partial write, not an atomic one.

Historical context before ADR-010 follows. Today the db tier executes SQL. A test must still exercise the failing second statement to prove rollback.

No gate at the time caught that failure mode:

- `make quality-gates` runs none of your SQL (AGENTS.md, "It runs none of your queries" — the gate
  runs no query, so it cannot see that two of them needed to be one transaction).
- The shipped `reference_task_repository.py` cannot demonstrate the fix either. Every one of its
  methods issues exactly one `execute()`, so `async with connection.transaction():` does not appear
  anywhere in the worked example, and a vertical author has nothing to copy from when their own
  repository grows a second statement.

## Read-modify-write across requests (added 2026-09-02)

A transaction makes two statements land together. It does not make a *read* and a later *write*
agree, and that is the second failure this pool shape invites — the one an agent hits first, because
it is the shape of every update.

`PATCH /reference-tasks/{id}` reads the task, changes one field and writes it back. Between the read
and the write another request can do the same. With the obvious statement:

```sql
UPDATE reference_tasks SET title = %s, details = %s WHERE id = %s
```

both requests report success and the later write erases the earlier one. Nothing raises, both
clients are told their change was stored, and the data is simply gone. Wrapping the update in
`connection.transaction()` does not help: each request's read and write are already atomic, they are
just atomic over stale data.

The reference vertical therefore ships the conditional form, and a vertical that needs an update
copies it rather than the obvious one:

```python
_UPDATE_BY_ID = (
    "UPDATE reference_tasks SET title = %s, details = %s, status = %s, updated_at = %s "
    "WHERE id = %s AND updated_at = %s RETURNING id, title, details, status, created_at, updated_at"
)
```

`updated_at` is the optimistic token: the service passes the value it *read* as the condition and a
fresh one as data, so a row somebody else has written since matches nothing, the repository returns
`None`, and the service raises `ConflictError` — 409, which the caller retries after re-reading. The
`RETURNING` clause keeps the write and the read of the stored state one statement, so the answer
cannot be a row that changed again in between, and the method stays at a single `execute()` where
autocommit is correct.

One field of the same method is not about concurrency at all and is included because a first
attempt gets it wrong the same way: a patch has three states per field — absent, set to a value,
set to null — and `None` can only carry two of them. `details: str | None = None` therefore makes
`{"details": null}` indistinguishable from a body that never mentioned details, so a nullable
column can never be emptied and the request still answers 200. The service takes an `UNCHANGED`
sentinel instead, and the endpoint decides between them with `payload.model_fields_set`.

A project that cannot accept a timestamp as the token — because it writes the same row more than
once per microsecond, or because it wants the version visible to clients — uses an integer `version`
column with `SET version = version + 1 ... WHERE id = %s AND version = %s` instead. The mechanism is
identical; only the token changes.

Measured on 2026-09-02: an agent given "add a vertical with PATCH" and following
`.agents/skills/add-vertical/SKILL.md` wrote the blind form, because the reference vertical had no
update to copy and this ADR said nothing about the case. All 876 tests passed.

## Where the single-row token does not reach (added 2026-09-08)

The `updated_at` token above answers one question: did somebody else touch *this* row between my
read and my write. It says nothing about a second row. Two requests that each read zero matching
rows, each conclude a slot is free, and each `INSERT` their own report a conflict-free 200 apiece —
the token never runs, because neither request's write disagreed with anything it had itself read.

Measured in a project built from this template: a berth-booking vertical took reservations with
exactly the shape this ADR already ships — read, decide, single-row `INSERT`, one `execute()` per
method, autocommit correct by the Decision above. 24 concurrent `POST /reservations` requests
against one berth produced two overlapping reservations for the same berth in 10 of 20 runs. Nothing
in this ADR was violated; a set-level invariant — no two overlapping intervals on one resource, no
second active reservation, no item sold twice — was never something the single-row token promised to
hold, and this ADR said nothing about the case until now.

Two mechanisms reach it, and neither is a bigger version of the token above:

- **A constraint the database enforces**, when the invariant is expressible as one. A partial
  exclusion constraint rejects the second overlapping row at `INSERT` time, no prior read needed —
  the equality term on `berth_id` needs the `btree_gist` extension, `CREATE EXTENSION IF NOT EXISTS
  btree_gist;` once per database, before this migration runs:

  ```sql
  ALTER TABLE reservations ADD CONSTRAINT no_overlapping_berth_reservations
      EXCLUDE USING gist (berth_id WITH =, daterange(arrival, departure) WITH &&)
      WHERE (status = 'active');
  ```

- **`SELECT ... FOR UPDATE` on the parent row**, when the invariant spans rows a constraint cannot
  name. The repository locks the parent inside the transaction it already opens for a
  multi-statement write, then checks, **reads the answer**, and inserts only if it is still free:

  ```python
  async with self._pool.connection() as connection:
      async with connection.transaction():
          await connection.execute(_LOCK_BERTH_FOR_UPDATE, (berth_id,))
          cursor = await connection.execute(_CHECK_NO_OVERLAP, (berth_id, arrival, departure))
          if await cursor.fetchone() is not None:
              raise ConflictError("berth already reserved for those dates")
          await connection.execute(_INSERT_RESERVATION, (...))
  ```

  The `fetchone()` is the whole mechanism, and it is the line that is easy to leave out: the lock
  only makes the check trustworthy, it does not make it happen. A version that runs
  `_CHECK_NO_OVERLAP` and inserts regardless serialises the two writers and then produces exactly
  the two overlapping rows it was added to prevent — slower, and no safer.

Concurrent exclusion inserts can also deadlock while PostgreSQL checks the index. That transient
error does not establish an overlap. The [concurrent write recipe](../recipes/postgres-concurrency.md)
shows a transaction that serializes cooperating writers by parent row and tests both HTTP outcomes.
It also covers ownership of the shared extension.

The two mechanisms fail differently, and the repository has to expect the right one. With the
constraint, the database rejects the second writer and psycopg raises `errors.ExclusionViolation`
or `errors.UniqueViolation`, which the repository catches and re-raises as a domain
`ConflictError`. With `FOR UPDATE` there is no constraint to violate — nothing raises unless your
own code does, which is what the `fetchone()` branch above is for. Either way the exception the
application layer sees is `ConflictError`, the same shape as the zero-row `RETURNING` above, so the
API answers 409 rather than showing the client a driver exception as a 500.

Either mechanism holds only on the paths that use it. A constraint sees every statement, but each
one must translate its violation — an update that meets it untranslated answers 500. `FOR UPDATE`
sees only the writers that take the lock: a PATCH lengthening a booking moves a weekly total as
surely as an INSERT adds one, and without the lock and the re-check two concurrent lengthenings each
read the old total and both pass. A total across rows is exactly the rule no constraint names, so an
`EXCLUDE` on overlaps beside it does not hold it. Three layers, three jobs: the domain check gives
the clear error for what one row can know (a start before its end); the constraint, or the check
under the lock, is the guarantee; a `SELECT` outside the lock before the write is a third copy that
guarantees nothing the second does not.

Since 2026-09-24 the reference vertical carries the first mechanism, so copying it carries the
pattern. Its rule — at most one open task per title, compared case-insensitively — is the partial
unique index `uq_reference_tasks_open_title` (`ON reference_tasks (lower(title)) WHERE status <>
'done'`, migration `b5e2c1a9d4f0`, declared in `orm_models.py` so `alembic check` compares the two);
`ReferenceTaskRepository` turns a violation of that index, by constraint name, into `ConflictError`
and lets any other unique violation through. No service-side check runs first and none is needed:
the index sees the row, not the request, so a create, a rename and a reopen by status alone are all
refused by the same rule. `tests/db/test_reference_task_repository.py` proves it across two OS
processes that have both read the title as free before either writes.

**Not an in-process lock.** `asyncio.Lock` or `threading.Lock` around a read-check-write does not
hold a rule between requests: a second worker process, a second replica or a background job never
takes it. Measured in bench2 (2026-09): a service that held its no-overlap rule that way let 28 of
30 duplicates through with two processes, and let a status-only PATCH and a row past the first page
of its own check through with one. The lock is not forbidden by a validator — a lock guarding local
state is legitimate, and syntax cannot tell the two apart — so this sentence is the rule: a rule
between rows lives in the database, as a constraint or as `FOR UPDATE` in the writing transaction.

## A foreign key's deletion policy is a domain decision, not a schema detail (added 2026-09-08)

`alembic revision --autogenerate` writes exactly the `ForeignKey(...)` the ORM model declares. A
model that names no `ondelete` produces a migration that names none either, and PostgreSQL's own
default takes over silently — behaviourally `RESTRICT`: deleting a parent with a child still
attached raises `IntegrityError`, which reaches the client as a 500 from the driver, not as the
domain's own answer.

Measured in two projects built from this template: a parent delete against a child holding an active
reference failed exactly this way in `make test-e2e`, where the domain wanted "cannot delete while a
booking is still active" — a 409 or a 403 the project already had in prose and nowhere in the
schema.

`ondelete` is not a fact autogenerate can infer, because it is not a fact about the schema — it is
what the domain wants done to the child when the parent goes away, and the right answer differs by
relationship even inside one project: `CASCADE` when the child has no meaning without the parent, a
domain check plus `RESTRICT` when the rule needs its own error message instead of the database's,
`SET NULL` when the child is meant to survive as an orphan. Choose it where the `ForeignKey(...)` is
written, before autogeneration ever runs — a migration written from a bare declaration has to be
edited by hand or regenerated, not patched around:

```python
customer_id: Mapped[str] = mapped_column(
    ForeignKey("customers.id", ondelete="RESTRICT"), nullable=False
)
```

Nothing in `make quality-gates` catches a bare `ForeignKey` — it is a syntactically valid column, not
a malformed one — and `make test-e2e` only catches it if some test actually deletes a parent with a
child present and asserts the domain's answer rather than accepting whatever the driver happens to
raise.

## Two fields of the same type, side by side

A fixture that sets `subject="Changed"` and `description="Changed"` cannot tell "bound in the column
order of the SET clause" from "bound the other way round": the tuple is identical either way, so
`assert_awaited_once_with` passes on both. Measured in a project built from this template: `PATCH
/tickets/{id}` wrote the description into the subject column and the subject into the description on
every edit where the two differed — 200 OK, persisted, visible on the next GET — and 1 150 unit tests
stayed green, because the one test covering that method used that fixture. Give neighbouring fields
of the same type values that cannot be swapped unnoticed, and assert the bound parameters at those
positions individually rather than comparing the whole tuple at once.

## Proving the fix

A unit test against a fake repository has no transaction to roll back, so it cannot see a partial
write — the fake either has both rows or neither, by construction. The only test that can observe
this bug is a functional test against the real database: make the second statement raise, then assert
the *first* row is absent afterward. That is the one check a missing `connection.transaction()` fails
and a wrapped one passes.

The same asymmetry applies to the lost update above, and for the same reason. A unit test can
check that the service passes the timestamp it read as the condition —
`tests/application/test_reference_task_vertical.py` does, over a stub of the port — but nothing
interleaves inside one process, so it proves only the argument, never that the database enforces it.
`tests/db/test_reference_task_repository.py` stages the interleaving against real PostgreSQL:
write, then write again from the first read and assert the row still holds the first writer's value;
`tests/db/test_reference_tasks_api.py` stages it under a PATCH — another writer lands between the
service's read and its write — and asserts the client gets 409 and the other writer's row survives.
An unstaged `asyncio.gather` of two requests over HTTP used to stand in for this and was dropped on
2026-09-24: the mutation baseline showed the two requests never overlapped, so it passed with the
update token frozen.

## Operationalization

- `project/core/composition_root.py` — the pool's `autocommit=True` kwarg, where this decision is
  made once for every connection the application borrows.
- `project/infrastructure/persistence/` — where a future repository method gains a second `execute()`
  and must wrap both in `async with connection.transaction():`; also where a set-level invariant gets
  its exclusion constraint or its `SELECT ... FOR UPDATE`, per "Where the single-row token does not
  reach" above.
- `project/infrastructure/persistence/orm_models.py` — where a `ForeignKey(...)` is written, and so
  where its `ondelete` is chosen, per "A foreign key's deletion policy is a domain decision" above.
  `tests/infrastructure/test_persistence_models.py` guards that no foreign key in the shipped
  metadata is missing one.
- `.agents/skills/add-vertical/SKILL.md` — the constraint list a vertical author reads before writing
  a repository; it points here rather than repeating the reasoning.

## Consequences

- A repository method with a single statement needs no transaction block; adding one would be inert
  ceremony, not a mistake, but it is also not required.
- A repository method that grows a second statement must add `async with connection.transaction():`
  in the same change, and prove it with a functional test that raises between the two statements —
  not a unit test, per "Proving the fix" above.
- Nothing in `make quality-gates` will flag a missing transaction wrapper; review and `make
  test-e2e` are what catch it, so a diff touching `project/infrastructure/persistence/` is finished
  by the functional lane, not the gate.
- A set-level invariant — no two overlapping rows, no double sale — is not covered by the
  `updated_at` token or by wrapping statements in a transaction; it needs a database constraint or a
  `SELECT ... FOR UPDATE` on the parent, per "Where the single-row token does not reach" above, and a
  concurrent functional test to prove it, not a unit test against a fake.
- A `ForeignKey` with no explicit `ondelete` autogenerates anyway, and the migration applies. Until
  2026-09-08 nothing said so either: it reached production and answered a domain delete rule with
  the driver's `IntegrityError` and a 500 the first time a project exercised it, instead of the 409
  or 403 the domain wanted. `tests/infrastructure/test_persistence_models.py::TestForeignKeysDeclareOnDelete`
  now reports it as part of the ordinary unit suite, so `make quality-gates` goes red on a bare key
  rather than waiting for a functional test to delete a parent row.
