# FILE: tests/db/test_reference_task_repository.py
# SUMMARY: The reference repository's SQL, run against a real PostgreSQL and judged by what it returns.
# Only the real driver shows that a uuid column arrives as uuid.UUID, and only a real query that its
# filter, order, page bound and write condition do what the text says — ADR-010.

import asyncio
import logging
import multiprocessing
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from project.application.reference_task_service import ReferenceTaskService
from project.core.logging.logger import get_logger
from project.domain.exceptions import ConflictError, NotFoundError
from project.domain.reference_task import ReferenceTask
from project.infrastructure.persistence.reference_task_repository import ReferenceTaskRepository

_NOW = datetime.now(timezone.utc)


@pytest.fixture
def repository(db_pool: AsyncConnectionPool) -> ReferenceTaskRepository:
    return ReferenceTaskRepository(db_pool)


# A fresh id and a unique title (two open tasks may not share one); title and details differ so an
# exchanged pair of columns shows. The stamps are equal, as at every real insert, so a mapper that
# swaps them is caught by the update test, where they differ.
def _task(status: str = "pending", minutes_ago: int = 0, title: str | None = None) -> ReferenceTask:
    stamp = _NOW - timedelta(minutes=minutes_ago)
    task_id = str(uuid4())
    return ReferenceTask(
        id=task_id,
        title=title or f"Reference task {task_id[:8]}",
        details="What the reference task is about",
        status=status,
        created_at=stamp,
        updated_at=stamp,
    )


# The whole object, because an INSERT or a mapper that exchanged two columns of one type passes any
# check that skips one of them; the id as a str, because psycopg hands back uuid.UUID. Then the
# spellings: PostgreSQL rejects `urn:uuid:...` that Python accepts, and a malformed literal is a
# driver error — normalize_task_id turns both into what they are, the same task or no task.
async def test_a_stored_task_reads_back_whole_under_any_spelling_of_its_id(
    repository: ReferenceTaskRepository,
) -> None:
    task = _task()
    await repository.add(task)

    loaded = await repository.get(task.id)

    assert loaded == task and isinstance(loaded.id, str)
    assert await repository.get(f"urn:uuid:{task.id}") == task
    assert await repository.get(UUID(task.id).hex.upper()) == task
    assert await repository.get("does-not-exist") is None
    assert await repository.get(str(uuid4())) is None


async def test_list_filters_by_status_newest_first_within_the_page(
    repository: ReferenceTaskRepository,
) -> None:
    # Inserted oldest first, the reverse of the expected answer, so a query that
    # lost its ORDER BY returns them in insertion order and fails; the `done` row is the newest of
    # all, so a filter that let it through changes the first element.
    pending = [_task(minutes_ago=minutes) for minutes in (3, 2, 1)]
    for task in [*pending, _task(status="done")]:
        await repository.add(task)

    assert await repository.list_by_status("pending") == pending[::-1]
    assert await repository.list_by_status("pending", limit=2) == pending[:0:-1]


async def test_an_update_lands_only_while_the_row_is_the_one_that_was_read(
    repository: ReferenceTaskRepository,
) -> None:
    task = _task()
    await repository.add(task)
    first = replace(
        task, title="First", details=None, status="done", updated_at=_NOW + timedelta(seconds=1)
    )

    assert await repository.update(first, expected_updated_at=task.updated_at) == first
    assert await repository.get(task.id) == first
    # The same stale read again — the deterministic version of a lost update. A
    # condition that matched the id alone, or `>=` the token, would overwrite `first` here.
    stale = replace(task, title="Stale", updated_at=_NOW + timedelta(seconds=2))
    assert await repository.update(stale, expected_updated_at=task.updated_at) is None
    assert await repository.get(task.id) == first
    assert await repository.update(_task(), expected_updated_at=_NOW) is None


async def test_two_tasks_cannot_share_an_id(repository: ReferenceTaskRepository) -> None:
    task = _task()
    await repository.add(task)

    with pytest.raises(psycopg.errors.UniqueViolation):
        await repository.add(replace(task, title="Another task"))


# Verify each method's span is written at INFO inside a request and says what happened.
# Inside a request span, because a span with no parent is itself the root and a root is
# written at INFO whatever its own level — outside this block the level check passes with or
# without `level=logging.INFO`. The outcome, because a query that matched nothing and one that
# worked read the same in a trace that records only duration.
async def test_every_query_leaves_its_outcome_in_a_span_production_can_see(
    repository: ReferenceTaskRepository, log_capture: list[dict], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    task = _task()
    with get_logger("tests.db.request").span("http_request", root=True):
        await repository.add(task)
        await repository.get(task.id)
        await repository.get(str(uuid4()))
        await repository.list_by_status("pending")
        await repository.update(
            replace(task, updated_at=_NOW + timedelta(seconds=1)), task.updated_at
        )
        await repository.update(task, task.updated_at)

    finished = [
        (event["kwargs"]["name"], event["kwargs"]["level"], event["kwargs"]["data"].get("output"))
        for event in log_capture
        if event["kwargs"].get("event_id") == "span.finish"
        and event["kwargs"]["name"].startswith("db.")
    ]
    assert finished == [
        ("db.reference_task.add", logging.INFO, {"rows_written": 1}),
        ("db.reference_task.get", logging.INFO, {"row_found": True}),
        ("db.reference_task.get", logging.INFO, {"row_found": False}),
        ("db.reference_task.list_by_status", logging.INFO, {"row_count": 1}),
        ("db.reference_task.update", logging.INFO, {"row_written": True}),
        ("db.reference_task.update", logging.INFO, {"row_written": False}),
    ]


# Verify the open-title rule: a second open task conflicts, added or renamed onto the title, and a
# closed one frees it. Fifty newer tasks first, so the one that holds the title is far past the
# first page — bench2 measured a rule checked in the service against one page of the list, and it
# let this through. The rename is the path bench3's product left untranslated: a 500.
async def test_only_one_open_task_may_carry_a_title_whatever_its_case(
    repository: ReferenceTaskRepository,
) -> None:
    first = _task(title="Plan", minutes_ago=60)
    await repository.add(first)
    for _ in range(50):
        await repository.add(_task())

    for duplicate in (_task(title="plan"), _task(status="in_progress", title="PLAN")):
        with pytest.raises(ConflictError):
            await repository.add(duplicate)
    other = _task(title="Other")
    await repository.add(other)
    with pytest.raises(ConflictError):
        renamed = replace(other, title="PLAN", updated_at=_NOW)
        await repository.update(renamed, expected_updated_at=other.updated_at)
    assert await repository.get(other.id) == other
    closed = replace(first, status="done", updated_at=_NOW)
    await repository.update(closed, expected_updated_at=first.updated_at)
    await repository.add(_task(title="Plan"))


# In a process of its own: look for the title, wait until the other process has looked too, then write.
# The window a check-then-write implementation leaves open, held open on purpose by the
# barrier: both processes have read "free" before either writes. Only something outside the two
# processes can refuse one of the writes — an in-process lock cannot, which is how bench2's
# asyncio.Lock let 28 of 30 duplicates through.
def _add_once_both_saw_the_title_free(url: str, title: str, barrier: Any, results: Any) -> None:
    async def run() -> tuple[str, int, bool]:
        pool = AsyncConnectionPool(
            url, min_size=1, max_size=1, open=False, kwargs={"autocommit": True}
        )
        await pool.open(wait=True, timeout=30.0)
        try:
            repository = ReferenceTaskRepository(pool)
            free = all(task.title != title for task in await repository.list_by_status("pending"))
            barrier.wait(timeout=30)
            try:
                await repository.add(_task(title=title))
            except ConflictError:
                return ("conflict", os.getpid(), free)
            return ("added", os.getpid(), free)
        finally:
            await pool.close()

    results.put(asyncio.run(run()))


async def test_two_processes_that_both_saw_a_title_free_cannot_both_open_it(
    database_url: str, repository: ReferenceTaskRepository
) -> None:
    context = multiprocessing.get_context("spawn")
    barrier, results = context.Barrier(2), context.Queue()
    workers = [
        context.Process(
            target=_add_once_both_saw_the_title_free,
            args=(database_url, "Shared", barrier, results),
        )
        for _ in range(2)
    ]
    for worker in workers:
        worker.start()
    outcomes = [await asyncio.to_thread(results.get, True, 60) for _ in workers]
    for worker in workers:
        await asyncio.to_thread(worker.join, 60)

    assert sorted(outcome for outcome, _, _ in outcomes) == ["added", "conflict"]
    assert all(saw_free for _, _, saw_free in outcomes)
    assert len({pid for _, pid, _ in outcomes} - {os.getpid()}) == 2
    assert [task.title for task in await repository.list_by_status("pending")] == ["Shared"]


@pytest.mark.parametrize(("shift_us", "writers"), [(0, 2), (0, 8), (-1000, 8), (1000, 8)])
async def test_concurrent_updates_keep_one_winner_and_reject_stale_writes(
    database_url: str,
    db_pool: AsyncConnectionPool,
    shift_us: int,
    writers: int,
) -> None:
    import project.application.reference_task_service as service_mod

    _ = db_pool
    async with AsyncConnectionPool(
        database_url, min_size=2, max_size=10, open=False, kwargs={"autocommit": True}
    ) as pool:
        repo = ReferenceTaskRepository(pool)
        service = ReferenceTaskService(repo)
        initial = await service.create_task(f"race-{writers}-{shift_us}")
        barrier = asyncio.Barrier(writers)

        class _BarrierRepo(ReferenceTaskRepository):
            async def get(self, task_id: str) -> ReferenceTask | None:
                val = await super().get(task_id)
                # Synchronize only the first-phase read; conflict re-reads must not wait.
                if val is not None and val.updated_at == initial.updated_at:
                    await asyncio.wait_for(barrier.wait(), timeout=10)
                return val

        class _ShiftedClock:
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                target = initial.updated_at + timedelta(microseconds=shift_us)
                return target if tz is None else target.astimezone(tz)

        with patch.object(service_mod, "datetime", _ShiftedClock):
            racing = ReferenceTaskService(_BarrierRepo(pool))
            results = await asyncio.gather(
                *(racing.update_task(initial.id, details=f"w-{i}") for i in range(writers)),
                return_exceptions=True,
            )

        winners = [r for r in results if isinstance(r, ReferenceTask)]
        conflicts = [r for r in results if isinstance(r, ConflictError)]
        unexpected = [
            r for r in results if isinstance(r, BaseException) and not isinstance(r, ConflictError)
        ]
        assert unexpected == []
        assert len(winners) == 1
        assert len(conflicts) == writers - 1
        latest = await service.get_task(initial.id)
        assert latest == winners[0]
        assert latest.updated_at > initial.updated_at

        # Clock returning to old initial stamp still rejects stale write and accepts sequential update.
        class _RevertedClock:
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return initial.updated_at if tz is None else initial.updated_at.astimezone(tz)

        with patch.object(service_mod, "datetime", _RevertedClock):
            stale = replace(initial, details="stale", updated_at=latest.updated_at)
            assert await repo.update(stale, expected_updated_at=initial.updated_at) is None
            follow_up = await service.update_task(initial.id, details="after-race")
        assert follow_up.details == "after-race" and follow_up.updated_at > latest.updated_at

        # Deleting the row still reports NotFoundError rather than ConflictError.
        async with pool.connection() as conn:
            await conn.execute("DELETE FROM reference_tasks WHERE id = %s", (initial.id,))
        with pytest.raises(NotFoundError):
            await service.update_task(initial.id, details="gone")


async def test_list_by_status_uses_deterministic_id_tiebreak_for_equal_timestamps(
    repository: ReferenceTaskRepository,
) -> None:
    same_ts = _NOW - timedelta(minutes=5)
    # Unsorted insertion order with 120 equal-timestamp pending rows plus mixed statuses and distinct dates.
    ids = [3, 5, 1, 4, 2, *reversed(range(6, 121))]
    for n in ids:
        await repository.add(
            ReferenceTask(
                id=str(UUID(int=n)),
                title=f"eq-{n}",
                details=None,
                status="pending",
                created_at=same_ts,
                updated_at=same_ts,
            )
        )
    for status, offset in (("done", 1), ("in_progress", 2)):
        await repository.add(_task(status=status, minutes_ago=offset))
    newer = _task(status="pending", minutes_ago=1)
    older = _task(status="pending", minutes_ago=10)
    await repository.add(older)
    await repository.add(newer)

    expected_order = [newer.id, *(str(UUID(int=n)) for n in range(120, 0, -1)), older.id]
    pages = {
        k: [t.id for t in await repository.list_by_status("pending", limit=k)]
        for k in (1, 2, 5, 50, 100)
    }
    for k, page in pages.items():
        assert page == expected_order[:k]
    for small, large in ((1, 2), (5, 100), (50, 100)):
        assert pages[large][:small] == pages[small]
