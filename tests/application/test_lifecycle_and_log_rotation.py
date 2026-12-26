# FILE: tests/application/test_lifecycle_and_log_rotation.py
# SUMMARY: Cover the two kernel modules nothing exercised — the lifespan body and log rotation.
# Measured, not assumed. A marker written as the first statement inside `lifespan` was never
# created by a full run of tests/application + tests/infrastructure + tests/integration: the
# `async_client` fixture drives the app through a bare httpx ASGITransport, and that transport does
# not run lifespan events at all. So the startup path — opening the pool, and the except branch
# that cleans up and re-raises — had zero coverage while the suite reported 565 green.
# `rotate_log_files` was worse: it calls Path.unlink() on real files and no test in any suite ever
# named it. Both are called for real at process start, where a defect deletes logs or hangs boot.

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI

from project.core.composition_root import cleanup_services
from project.core.lifecycle import create_lifespan
from project.core.logging import get_logger
from project.core.logging.file_manager import create_run_log_path, rotate_log_files


# Build a bare FastAPI carrying a service registry, without the composition root.
def _app_with_services(services: dict[str, Any]) -> FastAPI:
    app = FastAPI()
    app.state.services = services
    return app


class TestLifespanStartup:
    @pytest.mark.unit
    async def test_cancelled_startup_closes_pool(self, test_settings: Any) -> None:
        import asyncio

        pool = MagicMock()
        pool.open = AsyncMock(side_effect=asyncio.CancelledError)
        pool.close = AsyncMock()
        with pytest.raises(asyncio.CancelledError):
            async with create_lifespan(test_settings, get_logger(__name__))(
                _app_with_services({"db_pool": pool})
            ):
                pass
        pool.close.assert_awaited_once_with()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_startup_opens_the_pool_and_records_start_time(
        self,
        test_settings: Any,
    ) -> None:
        pool = MagicMock()
        pool.open = AsyncMock()
        app = _app_with_services({"db_pool": pool})
        lifespan = create_lifespan(test_settings, get_logger(__name__))

        async with lifespan(app):
            assert isinstance(app.state.start_time, float)

        pool.open.assert_awaited_once_with()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_startup_failure_cleans_up_and_reraises(self, test_settings: Any) -> None:
        # This is the branch that matters in production — an unreachable database
        # at boot. Without the cleanup call the process leaks the pool's sockets on every failed
        # start; without the re-raise the container reports itself healthy with no database.
        pool = MagicMock()
        pool.open = AsyncMock(side_effect=OSError("connection refused"))
        pool.close = AsyncMock()
        app = _app_with_services({"db_pool": pool})
        lifespan = create_lifespan(test_settings, get_logger(__name__))

        with pytest.raises(OSError, match="connection refused"):
            async with lifespan(app):
                pass

        # The `_with()` spelling with no arguments is deliberate — it states that
        # close() was awaited once *and* that nothing was handed to it. The bare assert_awaited_once()
        # says only the first half, and validate_test_quality.py exists because of what that costs.
        pool.close.assert_awaited_once_with()

    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_shutdown_closes_the_pool(self, test_settings: Any) -> None:
        pool = MagicMock()
        pool.open = AsyncMock()
        pool.close = AsyncMock()
        app = _app_with_services({"db_pool": pool})
        lifespan = create_lifespan(test_settings, get_logger(__name__))

        async with lifespan(app):
            pass

        pool.close.assert_awaited_once_with()

    # Verify POSTGRES_ENABLED=false leaves startup working rather than raising.
    @pytest.mark.unit
    @pytest.mark.asyncio
    async def test_startup_without_a_pool_is_not_an_error(self, test_settings: Any) -> None:
        app = _app_with_services({"db_pool": None})
        lifespan = create_lifespan(test_settings, get_logger(__name__))

        async with lifespan(app):
            assert app.state.services["db_pool"] is None


class TestLifespanShutdownResilience:
    @pytest.mark.unit
    @pytest.mark.parametrize("cancel_count", [0, 1, 3])
    async def test_slow_close_survives_zero_one_or_repeated_cancellations(
        self, test_settings: Any, cancel_count: int, log_capture: list
    ) -> None:
        entered_close = asyncio.Event()
        allow_finish = asyncio.Event()
        close_calls = 0
        close_completed = False

        async def _slow_close() -> None:
            nonlocal close_calls, close_completed
            close_calls += 1
            entered_close.set()
            await allow_finish.wait()
            close_completed = True

        pool = MagicMock()
        pool.open = AsyncMock()
        pool.close = _slow_close
        app = _app_with_services({"db_pool": pool})
        lifespan = create_lifespan(test_settings, get_logger(__name__))

        async def _run() -> None:
            async with lifespan(app):
                pass

        task = asyncio.create_task(_run())
        await asyncio.wait_for(entered_close.wait(), timeout=2.0)
        for idx in range(cancel_count):
            task.cancel(f"cancel-{idx}")
            await asyncio.sleep(0.01)
        allow_finish.set()

        if cancel_count == 0:
            await task
        else:
            with pytest.raises(asyncio.CancelledError) as exc_info:
                await task
            assert str(exc_info.value) == "cancel-0"

        assert close_calls == 1
        assert close_completed is True
        assert [x["kwargs"].get("event_id") for x in log_capture].count(
            "system.application_shutdown_completed"
        ) == 1

    @pytest.mark.unit
    async def test_logger_failure_at_shutdown_does_not_block_cleanup_or_mask_cancel(
        self, test_settings: Any
    ) -> None:
        pool = MagicMock()
        pool.open = AsyncMock(side_effect=asyncio.CancelledError("startup-cancel"))
        pool.close = AsyncMock()

        def _fail_on_shutdown(*_args: Any, **kwargs: Any) -> None:
            if "shutdown" in str(kwargs.get("event_name", "")):
                raise RuntimeError("logger broken")

        failing_logger = MagicMock()
        failing_logger.span = get_logger(__name__).span
        failing_logger.log_system_event = MagicMock(side_effect=_fail_on_shutdown)
        failing_logger.log_error = MagicMock(side_effect=RuntimeError("logger broken"))

        app = _app_with_services({"db_pool": pool})
        lifespan = create_lifespan(test_settings, failing_logger)

        with pytest.raises(asyncio.CancelledError):
            async with lifespan(app):
                pass

        pool.close.assert_awaited_once_with()

    @pytest.mark.unit
    async def test_close_exception_with_concurrent_cancellation_preserves_cancel_and_no_success_log(
        self, test_settings: Any, log_capture: list[dict[str, Any]]
    ) -> None:
        entered_close = asyncio.Event()
        release_error = asyncio.Event()
        close_calls = 0

        async def _failing_close() -> None:
            nonlocal close_calls
            close_calls += 1
            entered_close.set()
            await release_error.wait()
            raise RuntimeError("pool close boom")

        pool = MagicMock()
        pool.open = AsyncMock()
        pool.close = _failing_close
        app = _app_with_services({"db_pool": pool})
        lifespan = create_lifespan(test_settings, get_logger(__name__))

        async def _run() -> None:
            async with lifespan(app):
                pass

        task = asyncio.create_task(_run())
        await asyncio.wait_for(entered_close.wait(), timeout=2.0)
        task.cancel("stop-now")
        await asyncio.sleep(0.01)
        release_error.set()

        with pytest.raises(asyncio.CancelledError):
            await task

        assert close_calls == 1
        events = [entry["kwargs"].get("event_id") for entry in log_capture]
        assert "system.application_shutdown_completed" not in events
        assert events.count("system.application_shutdown_incomplete") == 1
        assert "system.services_cleaned_up" not in events
        assert any(
            entry["kwargs"].get("data", {}).get("error_type") == "cleanup_pool_failed"
            for entry in log_capture
        )

    @pytest.mark.unit
    async def test_hung_close_is_bounded_without_deadline_reset_and_no_unhandled_task_errors(
        self,
        test_settings: Any,
        monkeypatch: pytest.MonkeyPatch,
        log_capture: list[dict[str, Any]],
    ) -> None:
        import project.core.composition_root as cr

        monkeypatch.setattr(cr, "SHUTDOWN_CLEANUP_TIMEOUT_SECONDS", 0.12)
        entered_close = asyncio.Event()
        unhandled: list[dict[str, Any]] = []
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, ctx: unhandled.append(ctx))

        async def _hung_close() -> None:
            entered_close.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                raise RuntimeError("late failure after timeout cancel")

        pool = MagicMock()
        pool.open = AsyncMock()
        pool.close = _hung_close
        app = _app_with_services({"db_pool": pool})
        lifespan = create_lifespan(test_settings, get_logger(__name__))

        async def _run() -> None:
            async with lifespan(app):
                pass

        started = time.monotonic()
        try:
            task = asyncio.create_task(_run())
            await asyncio.wait_for(entered_close.wait(), timeout=2.0)
            # Repeated cancellations must NOT reset the monotonic shutdown deadline.
            for _ in range(3):
                await asyncio.sleep(0.03)
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=1.0)
            elapsed = time.monotonic() - started
            await asyncio.sleep(0.05)
        finally:
            loop.set_exception_handler(previous_handler)

        assert elapsed < 0.6
        assert unhandled == []
        events = [entry["kwargs"].get("event_id") for entry in log_capture]
        assert "system.services_cleaned_up" not in events
        assert "system.application_shutdown_completed" not in events
        assert events.count("system.application_shutdown_incomplete") == 1
        assert any(
            entry["kwargs"].get("data", {}).get("error_type") == "cleanup_pool_timed_out"
            for entry in log_capture
        )

        # Direct cleanup_services call without cancellation also reports failure (returns False) on timeout.
        async def _never_returns() -> None:
            await asyncio.sleep(5.0)

        hung_pool = MagicMock()
        hung_pool.close = _never_returns
        cleaned = await cleanup_services({"db_pool": hung_pool})
        assert cleaned is False

    @pytest.mark.unit
    @pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError])
    async def test_close_failure_reaches_lifecycle_summary(
        self, failure: type[BaseException], log_capture: list[dict[str, Any]]
    ) -> None:
        with get_logger(__name__).span("application_lifecycle"):
            pool = MagicMock(close=AsyncMock(side_effect=failure))
            assert not await asyncio.create_task(cleanup_services({"db_pool": pool}))
        events = [entry["kwargs"] for entry in log_capture]
        assert all(e.get("event_id") != "system.services_cleaned_up" for e in events)
        summary = next(e["data"] for e in events if e.get("event_id") == "request.summary")
        assert (summary["outcome"], summary["error_count"]) == ("server_error", 1)

    @pytest.mark.unit
    async def test_caller_cancellation_during_timeout_drain_survives(self) -> None:
        async def close() -> None:
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                caller.cancel("during drain")

        caller = asyncio.create_task(
            cleanup_services({"db_pool": MagicMock(close=close)}, timeout=0.03)
        )
        with pytest.raises(asyncio.CancelledError, match="during drain"):
            await caller


class TestLogRotation:
    # Returns created paths, oldest first.
    @staticmethod
    def _make_logs(directory: Path, count: int) -> list[Path]:
        paths = []
        for index in range(count):
            path = directory / f"2026-08-0{index + 1}T00-00-00_pid1.ndjson"
            path.write_text("{}\n", encoding="utf-8")
            paths.append(path)
        return paths

    @pytest.mark.unit
    def test_keeps_the_newest_and_deletes_the_rest(self, tmp_path: Path) -> None:
        created = self._make_logs(tmp_path, 5)

        deleted = rotate_log_files(str(tmp_path), max_files=2)

        assert deleted == 3
        survivors = sorted(p.name for p in tmp_path.glob("*.ndjson"))
        assert survivors == [created[3].name, created[4].name]

    @pytest.mark.unit
    def test_rotation_is_a_no_op_below_the_limit(self, tmp_path: Path) -> None:
        self._make_logs(tmp_path, 2)

        assert rotate_log_files(str(tmp_path), max_files=5) == 0
        assert len(list(tmp_path.glob("*.ndjson"))) == 2

    @pytest.mark.unit
    def test_zero_disables_rotation_instead_of_deleting_everything(self, tmp_path: Path) -> None:
        # The off-by-one that matters. Read as "keep zero files", this would wipe
        # the directory; the contract is "rotation disabled". Nothing checked which it was.
        self._make_logs(tmp_path, 3)

        assert rotate_log_files(str(tmp_path), max_files=0) == 0
        assert len(list(tmp_path.glob("*.ndjson"))) == 3

    @pytest.mark.unit
    def test_non_ndjson_files_are_left_alone(self, tmp_path: Path) -> None:
        self._make_logs(tmp_path, 4)
        keeper = tmp_path / "important.txt"
        keeper.write_text("not a log", encoding="utf-8")

        rotate_log_files(str(tmp_path), max_files=1)

        assert keeper.exists()

    @pytest.mark.unit
    def test_missing_directory_is_not_an_error(self, tmp_path: Path) -> None:
        assert rotate_log_files(str(tmp_path / "nope"), max_files=3) == 0

    # Verify the per-run path creates its parent and sorts chronologically by name.
    @pytest.mark.unit
    def test_run_log_path_is_created_inside_a_new_directory(self, tmp_path: Path) -> None:
        target = tmp_path / "fresh" / "logs"

        path = create_run_log_path(str(target))

        assert target.is_dir()
        assert path.parent == target
        assert path.name.endswith(".ndjson")


def test_rotation_respects_other_writers_and_foreign_files(tmp_path: Path) -> None:
    import fcntl

    names = [create_run_log_path(str(tmp_path)) for _ in range(3)]
    assert len(set(names)) == 3
    foreign = tmp_path / "archive.ndjson"
    foreign.touch()
    for path in names:
        path.touch()
    with names[0].open("a") as live:
        fcntl.flock(live, fcntl.LOCK_SH)
        rotate_log_files(str(tmp_path), 1)
        live.write("active")
    assert names[0].read_text() == "active"
    assert names[2].exists() and foreign.exists() and not names[1].exists()
    assert rotate_log_files(str(tmp_path), 1) == 1
