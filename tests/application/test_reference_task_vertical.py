# FILE: tests/application/test_reference_task_vertical.py
# SUMMARY: The reference vertical's rules decided before anything is written, and its wiring — no database.
# What needs a write — the stored row, the update token, a conflict, a filter — is proved
# against PostgreSQL in tests/db/, not here against an imitation of it. What stays here is what the
# domain's checks and the service decide on their own: bounds, closed sets, an empty or null patch.

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, cast
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import String, Table

from project.application.reference_task_dtos import (
    ReferenceTaskResponse,
    ReferenceTaskUpdateRequest,
)
from project.application.reference_task_service import MAX_LIST_LIMIT, ReferenceTaskService
from project.domain.exceptions import ValidationError
from project.domain.ports import ReferenceTaskRepositoryPort
from project.domain.reference_task import (
    DEFAULT_STATUS,
    MAX_DETAILS_LENGTH,
    MAX_TITLE_LENGTH,
    ReferenceTask,
    check_details,
    check_title,
)
from project.infrastructure.persistence.orm_models import ReferenceTaskORM
from tests.conftest import registered_paths


# NUL is legal Python text but PostgreSQL rejects 0x00 in text columns with a 500; catching it here
# turns that into a 422 instead of letting any client trigger a CRITICAL alert at will.
@pytest.mark.unit
@pytest.mark.parametrize(
    ("check", "value"), [(check_title, "bad\x00title"), (check_details, "bad\x00details")]
)
def test_nul_is_rejected_before_postgres(check: Any, value: str) -> None:
    with pytest.raises(ValidationError):
        check(value)


# The port for rules decided before a write: one stored task to read, every write recorded.
# Not a repository — it stores nothing and filters nothing, so no test here can pass on
# storage behaviour the real one does not have. A write it receives is echoed back unchanged.
class _Port:
    def __init__(self, task: ReferenceTask | None = None) -> None:
        self.task = task
        self.writes: list[tuple[ReferenceTask, datetime | None]] = []

    async def add(self, task: ReferenceTask) -> None:
        self.writes.append((task, None))

    async def get(self, task_id: str) -> ReferenceTask | None:
        return self.task

    async def list_by_status(self, status: str, limit: int = 50) -> list[ReferenceTask]:
        return []

    async def update(self, task: ReferenceTask, expected_updated_at: datetime) -> ReferenceTask:
        self.writes.append((task, expected_updated_at))
        return task


_STORED = ReferenceTask(
    id="00000000-0000-0000-0000-000000000001",
    title="Original",
    details="Keep me",
    status=DEFAULT_STATUS,
    created_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
    updated_at=datetime(2026, 9, 1, tzinfo=timezone.utc),
)


# The service over a _Port holding the stored task; the annotation is checked by mypy.
def _service(port: _Port) -> ReferenceTaskService:
    checked: ReferenceTaskRepositoryPort = port
    return ReferenceTaskService(repository=checked)


@pytest.mark.unit
@pytest.mark.parametrize("title", ["", " \t\n", "x" * (MAX_TITLE_LENGTH + 1)])
async def test_create_refuses_a_blank_or_overlong_title_before_writing(title: str) -> None:
    port = _Port()

    with pytest.raises(ValidationError):
        await _service(port).create_task(title=title)

    assert port.writes == []


@pytest.mark.unit
async def test_create_accepts_a_title_of_exactly_the_maximum_length() -> None:
    port = _Port()

    task = await _service(port).create_task(title="x" * MAX_TITLE_LENGTH)

    assert port.writes == [(task, None)]
    assert task.status == DEFAULT_STATUS and task.created_at == task.updated_at


@pytest.mark.unit
async def test_create_refuses_overlong_details_before_writing() -> None:
    port = _Port()

    with pytest.raises(ValidationError):
        await _service(port).create_task(title="t", details="x" * (MAX_DETAILS_LENGTH + 1))
    task = await _service(port).create_task(title="t", details="x" * MAX_DETAILS_LENGTH)

    assert port.writes == [(task, None)]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status", "limit"),
    [("archived", 50), (DEFAULT_STATUS, 0), (DEFAULT_STATUS, MAX_LIST_LIMIT + 1)],
)
async def test_list_refuses_an_unknown_status_or_a_page_out_of_bounds(
    status: str, limit: int
) -> None:
    with pytest.raises(ValidationError):
        await _service(_Port()).list_tasks(status=status, limit=limit)


@pytest.mark.unit
@pytest.mark.parametrize(
    "patch",
    [
        {},
        {"title": None},
        {"status": None},
        {"status": "archived"},
        {"title": "x" * (MAX_TITLE_LENGTH + 1)},
        {"details": "x" * (MAX_DETAILS_LENGTH + 1)},
    ],
)
async def test_update_refuses_an_empty_null_or_out_of_bounds_patch_before_writing(
    patch: dict[str, Any],
) -> None:
    port = _Port(_STORED)

    with pytest.raises(ValidationError):
        await _service(port).update_task(_STORED.id, **patch)

    assert port.writes == []


# The last two lines are the lost-update guard as the service sees it: passing the new
# timestamp as the condition, or not moving it, still stores the row and returns it. tests/db shows
# what either does to a second writer; this names the argument that decides it.
@pytest.mark.unit
async def test_update_writes_the_patch_conditioned_on_the_timestamp_it_read() -> None:
    port = _Port(_STORED)

    cleared = await _service(port).update_task(_STORED.id, details=None)
    kept = await _service(port).update_task(_STORED.id, title="x" * MAX_TITLE_LENGTH)

    assert cleared.details is None and cleared.title == "Original" and kept.details == "Keep me"
    assert [condition for _, condition in port.writes] == [_STORED.updated_at] * 2
    assert all(written.updated_at > _STORED.updated_at for written, _ in port.writes)


# 200 as a literal, once: every other test builds its strings from the constant. The column is read
# off the metadata, so `String(200)` written in place of `String(MAX_TITLE_LENGTH)` is caught the day
# the constant moves and the column does not; `alembic check` in tests/db holds the migration to it.
@pytest.mark.unit
def test_the_title_bound_is_the_width_of_the_column() -> None:
    column = cast(Table, ReferenceTaskORM.__table__).columns["title"].type

    assert MAX_TITLE_LENGTH == 200
    assert isinstance(column, String) and column.length == MAX_TITLE_LENGTH


# Exercise HTTP mapping without a database. The port records requests but never
# persists anything. Only the PostgreSQL suite can prove the committed effect.
async def test_reference_http_contract_without_storage(fastapi_app: FastAPI) -> None:
    port = _Port(_STORED)
    fastapi_app.state.services["reference_task_service"] = _service(port)
    path = f"/reference-tasks/{_STORED.id}"
    async with AsyncClient(transport=ASGITransport(app=fastapi_app), base_url="http://test") as api:
        created = await api.post("/reference-tasks", json={"title": "New"})
        assert created.status_code == 201
        assert created.json()["id"] == port.writes[0][0].id
        assert port.writes[0][0].title == "New"
        item = await api.get(path)
        assert item.status_code == 200 and item.json()["details"] == _STORED.details
        cleared = await api.patch(path, json={"details": None})
        assert cleared.status_code == 200 and cleared.json()["details"] is None
        assert cleared.json()["title"] == _STORED.title
        assert port.writes[1][0].details is None and port.writes[1][1] == _STORED.updated_at
        listing = await api.get("/reference-tasks")
        assert listing.status_code == 200 and listing.json() == {"count": 0, "items": []}


async def test_disabled_reference_routes_are_unavailable(app_without_postgres: FastAPI) -> None:
    transport = ASGITransport(app=app_without_postgres)
    async with AsyncClient(transport=transport, base_url="http://test") as api:
        path = f"/reference-tasks/{_STORED.id}"
        assert (await api.get("/reference-tasks")).status_code == 404
        assert (await api.post("/reference-tasks", json={"title": "New"})).status_code == 404
        assert (await api.get(path)).status_code == 404
        assert (await api.patch(path, json={"details": None})).status_code == 404


class TestWiring:
    @pytest.mark.unit
    def test_routes_exist_only_when_the_store_is_enabled(
        self, fastapi_app: FastAPI, app_without_postgres: FastAPI
    ) -> None:
        assert {"/reference-tasks", "/reference-tasks/{task_id}"} <= registered_paths(fastapi_app)
        assert not any(
            p.startswith("/reference-tasks") for p in registered_paths(app_without_postgres)
        )
        assert app_without_postgres.state.services["reference_task_service"] is None


@pytest.mark.unit
def test_reference_task_dates_do_not_depend_on_the_database_timezone() -> None:
    east = timezone(timedelta(hours=3))
    row = replace(
        _STORED,
        created_at=_STORED.created_at.astimezone(east),
        updated_at=_STORED.updated_at.astimezone(east),
    )
    assert (
        ReferenceTaskResponse.from_domain(row).model_dump_json()
        == ReferenceTaskResponse.from_domain(_STORED).model_dump_json()
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("previous", "clock_shift_us"),
    [
        (datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc), 0),
        (datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc), -1000),
        (datetime(2026, 9, 1, 12, 0, 0, tzinfo=timezone.utc), 1000),
        (datetime(2026, 9, 1, 15, 0, 0, tzinfo=timezone(timedelta(hours=3))), 0),
        (datetime(2026, 10, 25, 2, 30, 0, tzinfo=ZoneInfo("Europe/Berlin"), fold=0), -500),
        (datetime(2026, 10, 25, 2, 30, 0, tzinfo=ZoneInfo("Europe/Berlin"), fold=1), 0),
    ],
)
async def test_update_timestamp_strictly_advances_in_utc_across_clock_shifts_and_tz(
    previous: datetime, clock_shift_us: int
) -> None:
    import project.application.reference_task_service as service_mod

    stored = replace(_STORED, updated_at=previous)
    port = _Port(stored)
    frozen_utc = previous.astimezone(timezone.utc) + timedelta(microseconds=clock_shift_us)

    class _FrozenClock:
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return frozen_utc if tz is None else frozen_utc.astimezone(tz)

    with patch.object(service_mod, "datetime", _FrozenClock):
        updated = await _service(port).update_task(stored.id, details="next")

    assert updated.updated_at.tzinfo == timezone.utc
    assert updated.updated_at > previous.astimezone(timezone.utc)


@pytest.mark.unit
def test_update_dto_exclude_unset_preserves_patch_semantics() -> None:
    assert ReferenceTaskUpdateRequest(title="Only title").model_dump(exclude_unset=True) == {
        "title": "Only title"
    }
    assert ReferenceTaskUpdateRequest(details=None).model_dump(exclude_unset=True) == {
        "details": None
    }
    assert ReferenceTaskUpdateRequest(details="new").model_dump(exclude_unset=True) == {
        "details": "new"
    }
    assert ReferenceTaskUpdateRequest().model_dump(exclude_unset=True) == {}
    assert ReferenceTaskUpdateRequest(title=None, status=None).model_dump(exclude_unset=True) == {
        "title": None,
        "status": None,
    }


def test_patch_schema_matches_nullability_and_failures(fastapi_app: FastAPI) -> None:
    api = fastapi_app.openapi()
    patch = api["components"]["schemas"]["ReferenceTaskUpdateRequest"]
    assert not patch.get("required")
    for field in ("title", "status"):
        assert patch["properties"][field]["type"] == "string"
    assert {"type": "null"} in patch["properties"]["details"]["anyOf"]
    responses = api["paths"]["/reference-tasks/{task_id}"]["patch"]["responses"]
    assert {"404", "409", "422"} <= responses.keys()
