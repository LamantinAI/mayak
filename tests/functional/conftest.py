# FILE: tests/functional/conftest.py
# SUMMARY: Pytest fixtures for functional E2E tests providing database connections, HTTP clients, and request helpers.

import asyncio
import json
import os
from pathlib import Path
from typing import Any, AsyncGenerator

import httpx
import pytest
import pytest_asyncio
from psycopg import AsyncConnection, sql
from psycopg.errors import DeadlockDetected, LockNotAvailable
from psycopg.rows import TupleRow

from settings import test_settings, postgres_settings
from utils.helpers import ApiResponse, LoadTestData, SendRequest


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def postgres_connection() -> AsyncGenerator[AsyncConnection[TupleRow], None]:
    conn = await AsyncConnection.connect(
        host=postgres_settings.host,
        port=postgres_settings.port,
        user=postgres_settings.user,
        password=postgres_settings.password.get_secret_value(),
        dbname=postgres_settings.db,
    )
    yield conn
    await conn.close()


# Tables that belong to the migration tool, not to the application under test.
# alembic_version was being truncated with everything else, which erases the record of
# which migrations ran. The application does not notice — its schema is still there — so this
# stayed invisible until something asked Alembic what state the database was in, and got
# "nothing applied" followed by CREATE TABLE against tables that already exist.
_BOOKKEEPING_TABLES = frozenset({"alembic_version"})

# Background workers (outbox, job pumps) may hold a row lock while a new test resets the
# database. A short lock_timeout with bounded retries clears transient contention without
# hanging the suite or hiding unrelated failures.
_CLEANUP_ATTEMPTS = 8


# Hook for services whose migrations plant lookup rows that truncation removes.
# Override in a product's conftest.py; runs inside the cleanup transaction after TRUNCATE
# and strictly before commit(), so seeded rows are visible before any HTTP request runs.
async def _seed_after_truncate(connection: AsyncConnection[TupleRow]) -> None:
    _ = connection


async def _reset_tables(connection: AsyncConnection[TupleRow]) -> None:
    await connection.rollback()
    for attempt in range(_CLEANUP_ATTEMPTS):
        try:
            await connection.execute("SET LOCAL lock_timeout = '400ms'")
            async with connection.cursor() as cur:
                await cur.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
                )
                tables = [
                    row[0] for row in await cur.fetchall() if row[0] not in _BOOKKEEPING_TABLES
                ]
            if tables:
                statement = sql.SQL("TRUNCATE TABLE {} RESTART IDENTITY CASCADE").format(
                    sql.SQL(", ").join(sql.Identifier("public", table) for table in tables)
                )
                await connection.execute(statement)
            await _seed_after_truncate(connection)
            await connection.commit()
            return
        except (DeadlockDetected, LockNotAvailable):
            await connection.rollback()
            if attempt + 1 == _CLEANUP_ATTEMPTS:
                raise
            await asyncio.sleep(0.15 * (attempt + 1))


@pytest.fixture(autouse=True)
def enable_database_cleanup(request: pytest.FixtureRequest) -> None:
    # A stateless image has no database container. Select the async fixture from the
    # synchronous setup phase so pytest can initialize its session loop before the test.
    if os.environ.get("POSTGRES_ENABLED") != "false":
        request.getfixturevalue("clean_database")


@pytest_asyncio.fixture(scope="function", loop_scope="session")
async def clean_database(
    postgres_connection: AsyncConnection[TupleRow],
) -> AsyncGenerator[None, None]:
    await _reset_tables(postgres_connection)
    try:
        yield
    finally:
        if not postgres_connection.closed:
            await postgres_connection.rollback()


@pytest_asyncio.fixture(scope="function", loop_scope="function")
async def http_client() -> AsyncGenerator[httpx.AsyncClient, None]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        yield client


# `response.content` is checked before the content-type sniff for all five helpers below.
# FastAPI answers a 204 route — a handler returning `None` with `status_code=204`, which is
# what a DELETE endpoint usually is — with an EMPTY body and a `Content-Type: application/json`
# header, and `response.json()` on zero bytes raises `json.decoder.JSONDecodeError: Expecting
# value`, which reads like the caller's bug rather than this helper's.
def _api_response(response: httpx.Response) -> ApiResponse:
    body = (
        response.json()
        if response.content
        and response.headers.get("content-type", "").startswith("application/json")
        else response.text
    )
    return {"status": response.status_code, "body": body}


@pytest_asyncio.fixture(scope="function", loop_scope="function")
async def make_post_request(http_client: httpx.AsyncClient) -> SendRequest:
    async def inner(
        path: str,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        *,
        json: dict[str, Any] | None = None,
    ) -> ApiResponse:
        url = test_settings.service_url + path
        if data is not None and json is not None:
            raise TypeError("pass either data or json")
        payload = json if json is not None else data
        response = await http_client.post(
            url, json={} if payload is None else payload, headers=headers
        )
        return _api_response(response)

    return inner


@pytest_asyncio.fixture(scope="function", loop_scope="function")
async def make_get_request(http_client: httpx.AsyncClient) -> SendRequest:
    async def inner(path: str, params: dict[str, Any] | None = None) -> ApiResponse:
        # Merged into the URL rather than passed as `params=`. httpx replaces a
        # query string already in the URL with `params` — an empty dict included, which was this
        # helper's default — so `inner("/sessions?hall_id=7")` fetched the unfiltered list and a
        # filter test passed against it. Found by the bench2 measurement (2026-09-24); guarded by
        # tests/application/test_functional_request_helpers.py. A key in both places takes `params`.
        url = httpx.URL(test_settings.service_url + path).copy_merge_params(params or {})
        return _api_response(await http_client.get(url))

    return inner


@pytest_asyncio.fixture(scope="function", loop_scope="function")
async def make_put_request(http_client: httpx.AsyncClient) -> SendRequest:
    async def inner(
        path: str, data: dict[str, Any] = {}, headers: dict[str, str] = {}
    ) -> ApiResponse:
        url = test_settings.service_url + path
        return _api_response(await http_client.put(url, json=data, headers=headers))

    return inner


# The kernel shipped POST, GET, PUT and DELETE helpers but no PATCH, so a vertical whose
# edit route is a partial update had nothing to call and wrote its own client by hand. It lives
# here rather than in one vertical's test module: the next partial-update route would repeat it.
@pytest_asyncio.fixture(scope="function", loop_scope="function")
async def make_patch_request(http_client: httpx.AsyncClient) -> SendRequest:
    async def inner(
        path: str, data: dict[str, Any] = {}, headers: dict[str, str] = {}
    ) -> ApiResponse:
        url = test_settings.service_url + path
        return _api_response(await http_client.patch(url, json=data, headers=headers))

    return inner


@pytest_asyncio.fixture(scope="function", loop_scope="function")
async def make_delete_request(http_client: httpx.AsyncClient) -> SendRequest:
    async def inner(path: str) -> ApiResponse:
        url = test_settings.service_url + path
        return _api_response(await http_client.delete(url))

    return inner


@pytest_asyncio.fixture(scope="function", loop_scope="session")
async def load_test_data(postgres_connection: AsyncConnection[TupleRow]) -> LoadTestData:
    async def inner(table_name: str, data: list[dict[str, Any]]) -> None:
        if not data:
            return

        columns = list(data[0].keys())
        placeholders = ", ".join([f"%({col})s" for col in columns])
        columns_str = ", ".join(columns)

        query = f"""
            INSERT INTO {table_name} ({columns_str})
            VALUES ({placeholders})
        """

        async with postgres_connection.cursor() as cur:
            await cur.executemany(query, data)
        await postgres_connection.commit()

    return inner


_CORE_E2E_FILES = frozenset({"test_health_api.py", "test_migration_lock.py"})
_E2E_SUMMARY_PREFIX = "MAYAK_E2E_SUMMARY: "


def _functional_rel_file(rootpath: Path, nodeid: str) -> str:
    raw = nodeid.split("::", 1)[0]
    path = Path(raw)
    if not path.is_absolute():
        path = (rootpath / path).resolve()
    src_dir = (Path(__file__).resolve().parent / "src").resolve()
    try:
        return path.relative_to(src_dir).as_posix()
    except ValueError:
        return path.name


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    rootpath = Path(terminalreporter.config.rootpath)
    stats = terminalreporter.stats
    passed = {
        r.nodeid for key in ("passed", "xpassed") for r in stats.get(key, ()) if r.when == "call"
    }
    failed = {r.nodeid for key in ("failed", "error") for r in stats.get(key, ())}
    skipped = (
        {r.nodeid for key in ("skipped", "xfailed") for r in stats.get(key, ())} - passed - failed
    )
    deselected = [item.nodeid for item in stats.get("deselected", ())]
    executed = passed | {r.nodeid for r in stats.get("failed", ()) if r.when == "call"}
    prod_exec = {n for n in executed if _functional_rel_file(rootpath, n) not in _CORE_E2E_FILES}
    prod_skip = {n for n in skipped if _functional_rel_file(rootpath, n) not in _CORE_E2E_FILES}
    prod_desel = [n for n in deselected if _functional_rel_file(rootpath, n) not in _CORE_E2E_FILES]
    payload = {
        "executed": len(executed),
        "passed": len(passed),
        "failed": len(failed),
        "skipped": len(skipped),
        "deselected": len(deselected),
        "product_executed": len(prod_exec),
        "product_skipped": len(prod_skip),
        "product_deselected": len(prod_desel),
        "executed_product_files": sorted({_functional_rel_file(rootpath, n) for n in prod_exec}),
    }
    terminalreporter.write_line(f"{_E2E_SUMMARY_PREFIX}{json.dumps(payload, sort_keys=True)}")
