# FILE: tests/template/test_functional_cleanup.py
# SUMMARY: Unit tests pinning the batched pre-test E2E cleanup contract in tests/functional/conftest.py.

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from psycopg import sql
from psycopg.errors import DeadlockDetected, LockNotAvailable

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FUNCTIONAL_DIR = _REPO_ROOT / "tests" / "functional"


def _load_functional_conftest() -> ModuleType:
    added = [path for path in (str(_REPO_ROOT), str(_FUNCTIONAL_DIR)) if path not in sys.path]
    sys.path[0:0] = added
    try:
        return importlib.import_module("tests.functional.conftest")
    finally:
        for path in added:
            sys.path.remove(path)


def _render_sql(query: Any) -> str:
    if isinstance(query, sql.Composable):
        return query.as_string(None)
    return str(query)


class _FakeCursor:
    def __init__(self, conn: _FakeConnection) -> None:
        self._conn = conn

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self, query: Any) -> None:
        self._conn.events.append(("cursor.execute", _render_sql(query)))

    async def fetchall(self) -> list[tuple[str]]:
        return [(name,) for name in self._conn.tables]


class _FakeConnection:
    def __init__(
        self,
        tables: list[str],
        *,
        fail_truncates: list[BaseException] | None = None,
        closed: bool = False,
    ) -> None:
        self.tables = tables
        self.fail_truncates = list(fail_truncates or [])
        self.closed = closed
        self.events: list[tuple[str, str]] = []

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    async def execute(self, query: Any) -> None:
        rendered = _render_sql(query)
        self.events.append(("execute", rendered))
        if rendered.startswith("TRUNCATE TABLE ") and self.fail_truncates:
            raise self.fail_truncates.pop(0)

    async def commit(self) -> None:
        self.events.append(("commit", ""))

    async def rollback(self) -> None:
        self.events.append(("rollback", ""))


@pytest.mark.unit
@pytest.mark.asyncio
async def test_batched_cleanup_uses_qualified_identifiers_runs_seed_before_commit_and_rereads_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conftest = _load_functional_conftest()
    conn = _FakeConnection(["alembic_version", "items", "lots"])

    async def _fake_seed(connection: _FakeConnection) -> None:
        connection.events.append(("seed", "MAIN"))

    monkeypatch.setattr(conftest, "_seed_after_truncate", _fake_seed)

    gen = conftest.clean_database.__wrapped__(conn)
    await anext(gen)

    assert conn.events == [
        ("rollback", ""),
        ("execute", "SET LOCAL lock_timeout = '400ms'"),
        (
            "cursor.execute",
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename",
        ),
        ("execute", 'TRUNCATE TABLE "public"."items", "public"."lots" RESTART IDENTITY CASCADE'),
        ("seed", "MAIN"),
        ("commit", ""),
    ]

    # Teardown rolls back without issuing a second TRUNCATE.
    with pytest.raises(StopAsyncIteration):
        await anext(gen)
    assert conn.events[-1] == ("rollback", "")
    assert sum(1 for kind, text in conn.events if kind == "execute" and "TRUNCATE" in text) == 1

    # A new table added later in the session is picked up because pg_tables is read each setup.
    conn.tables = ["alembic_version", "items", "lots", "shipments"]
    conn.events.clear()
    gen2 = conftest.clean_database.__wrapped__(conn)
    await anext(gen2)
    assert (
        "execute",
        'TRUNCATE TABLE "public"."items", "public"."lots", "public"."shipments" RESTART IDENTITY CASCADE',
    ) in conn.events
    with pytest.raises(StopAsyncIteration):
        await anext(gen2)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cleanup_skips_truncate_when_only_bookkeeping_tables_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conftest = _load_functional_conftest()
    conn = _FakeConnection(["alembic_version"])
    seeded: list[str] = []

    async def _fake_seed(_connection: _FakeConnection) -> None:
        seeded.append("ok")

    monkeypatch.setattr(conftest, "_seed_after_truncate", _fake_seed)

    await conftest._reset_tables(conn)

    assert seeded == ["ok"]
    assert not any("TRUNCATE" in text for _kind, text in conn.events)
    assert conn.events[-1] == ("commit", "")


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transient_error",
    [DeadlockDetected("deadlock"), LockNotAvailable("lock timeout")],
    ids=["deadlock", "lock-not-available"],
)
async def test_cleanup_retries_only_transient_lock_errors_and_raises_when_exhausted(
    monkeypatch: pytest.MonkeyPatch,
    transient_error: BaseException,
) -> None:
    conftest = _load_functional_conftest()
    sleeps: list[float] = []

    async def _no_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(conftest.asyncio, "sleep", _no_sleep)

    # Recovers after two transient errors.
    conn = _FakeConnection(["items"], fail_truncates=[transient_error, transient_error])
    await conftest._reset_tables(conn)
    assert len(sleeps) == 2
    assert conn.events[-1] == ("commit", "")

    # Exhausting _CLEANUP_ATTEMPTS re-raises immediately.
    sleeps.clear()
    exhausted = _FakeConnection(
        ["items"], fail_truncates=[transient_error] * conftest._CLEANUP_ATTEMPTS
    )
    with pytest.raises(type(transient_error)):
        await conftest._reset_tables(exhausted)
    assert len(sleeps) == conftest._CLEANUP_ATTEMPTS - 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cleanup_does_not_retry_non_lock_errors() -> None:
    conftest = _load_functional_conftest()
    conn = _FakeConnection(["items"], fail_truncates=[RuntimeError("boom")])

    with pytest.raises(RuntimeError, match="boom"):
        await conftest._reset_tables(conn)

    assert sum(1 for kind, text in conn.events if kind == "execute" and "TRUNCATE" in text) == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_clean_database_rolls_back_on_test_failure_and_skips_closed_connection() -> None:
    conftest = _load_functional_conftest()

    conn = _FakeConnection(["items"])
    gen = conftest.clean_database.__wrapped__(conn)
    await anext(gen)
    with pytest.raises(AssertionError, match="test failed"):
        await gen.athrow(AssertionError("test failed"))
    assert conn.events[-1] == ("rollback", "")
    assert sum(1 for kind, text in conn.events if kind == "execute" and "TRUNCATE" in text) == 1

    closed_conn = _FakeConnection(["items"])
    gen_closed = conftest.clean_database.__wrapped__(closed_conn)
    await anext(gen_closed)
    closed_conn.events.clear()
    closed_conn.closed = True
    with pytest.raises(StopAsyncIteration):
        await anext(gen_closed)
    assert closed_conn.events == []


@pytest.mark.unit
def test_enable_database_cleanup_respects_postgres_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conftest = _load_functional_conftest()
    requested: list[str] = []

    class _FakeRequest:
        def getfixturevalue(self, name: str) -> None:
            requested.append(name)

    monkeypatch.setenv("POSTGRES_ENABLED", "false")
    conftest.enable_database_cleanup.__wrapped__(_FakeRequest())
    assert requested == []

    monkeypatch.setenv("POSTGRES_ENABLED", "true")
    conftest.enable_database_cleanup.__wrapped__(_FakeRequest())
    assert requested == ["clean_database"]
