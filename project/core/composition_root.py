# FILE: project/core/composition_root.py
# SUMMARY: Composition Root that creates and links all dependencies, creating adapters and injecting them into Core services for FastAPI application.

import asyncio
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
import sys
from typing import Any, Dict
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from psycopg_pool import AsyncConnectionPool

from project.core.config import APP_VERSION, GUARDS_RELAXED_BY_DEBUG, Settings, get_settings
from project.core.logging import get_logger, increment_span_stat
from project.core.service_registration import build_reference_services
from project.domain.exceptions import ProjectError
from project.infrastructure.agents.llm_service import LLMService
from project.infrastructure.api.exception_handlers import setup_exception_handlers
from project.infrastructure.api.middleware import AILoggingMiddleware
from project.infrastructure.api.router_registration import include_application_routers


class _CORSWrappedFastAPI(FastAPI):
    # ServerErrorMiddleware wraps every user middleware, CORS included, so a 500 it builds
    # never passes back through CORS. Wrapping the whole built stack puts CORS outside it.
    def __init__(self, *, origins: list[str], allow_credentials: bool, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._cors_origins = origins
        self._cors_credentials = allow_credentials

    def build_middleware_stack(self) -> Any:
        return CORSMiddleware(
            super().build_middleware_stack(),
            allow_origins=self._cors_origins,
            allow_credentials=self._cors_credentials,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["X-Request-ID"],
        )


class CompositionRoot:
    def __init__(self) -> None:
        # Initialize logger for dependency injection tracking.
        self._logger = get_logger(__name__)
        self._settings: Settings | None = None

    def build_dependencies(self) -> Dict[str, Any]:
        with self._logger.span("build_dependencies") as span_ctx:
            try:
                # Load and validate configuration.
                settings = get_settings()
                settings.validate_runtime()
                self._settings = settings

                self._logger.log_state_snapshot(
                    entity="app_config",
                    snapshot={
                        "model": settings.llm.model,
                        # URL userinfo and query can carry provider credentials.
                        "base_url_host": urlsplit(str(settings.llm.base_url)).hostname
                        if settings.llm.base_url
                        else None,
                        "db_host": settings.postgres.host,
                        "db_port": settings.postgres.port,
                        "db_connection_source": settings.postgres.connection_source,
                        "server_host": settings.server.host,
                        "server_port": settings.server.port,
                        "cors_origins": settings.server.cors_origins,
                    },
                    capture_reason="dependency_building",
                )

                # Initialize PostgreSQL connection pool (singleton), unless this
                # project declared it needs no relational store (POSTGRES_ENABLED=false).
                db_pool: AsyncConnectionPool | None = None
                if settings.postgres.enabled:
                    db_pool = AsyncConnectionPool(
                        str(settings.postgres.database_url),
                        open=False,
                        min_size=min(4, settings.postgres.pool_size),
                        max_size=settings.postgres.pool_size,
                        check=AsyncConnectionPool.check_connection,
                        kwargs={
                            # autocommit keeps single statements independent; multi-statement writes must use
                            # connection.transaction() to avoid partial aggregate/outbox writes (ADR-007).
                            "autocommit": True,
                            "connect_timeout": 5,
                            "prepare_threshold": None,
                            # Dead TCP sessions otherwise hold pool slots for minutes.
                            "keepalives": 1,
                            "keepalives_idle": 5,
                            "keepalives_interval": 2,
                            "keepalives_count": 3,
                            "tcp_user_timeout": 10_000,
                        },
                    )

                # Initialize the shared LLMService used by application verticals.
                llm_service = LLMService()

                # Assemble the service registry.
                services: Dict[str, Any] = {
                    "db_pool": db_pool,
                    "llm_service": llm_service,
                }
                services.update(build_reference_services(settings, llm_service, db_pool))
                span_ctx.output = {
                    "service_count": len(services),
                    "services": list(services.keys()),
                }
                return services

            except Exception as e:
                # Handle and log any errors during dependency building.
                error_message = f"Failed to build dependencies: {e}"
                self._logger.log_error(
                    error_type="dependency_building_failed",
                    message=error_message,
                    exception=e,
                    exc_info=True,
                )
                raise ProjectError(error_message) from e

    def build_application(self, lifespan: Any = None) -> FastAPI:

        with self._logger.span("build_application") as span_ctx:
            try:
                # Build dependencies first.
                dependencies = self.build_dependencies()
                settings = self._settings
                if settings is None:
                    raise ProjectError("Settings not initialized before app creation")

                # Use APP_NAME so extracted projects do not keep the template title.
                app = _CORSWrappedFastAPI(
                    origins=settings.server.cors_origins,
                    allow_credentials=settings.server.cors_allow_credentials,
                    title=f"{settings.project.name} API",
                    description="FastAPI application with semantic logging and hexagonal architecture",
                    version=APP_VERSION,
                    # Starlette debug publishes traceback details on 500; APP_DEBUG must affect
                    # logging only. Guarded by tests/application/test_secret_leak_guards.py.
                    debug=False,
                    lifespan=lifespan,
                )

                # Set up middleware.
                app.add_middleware(
                    AILoggingMiddleware, max_body_bytes=settings.server.max_body_bytes
                )

                # Set up exception handlers.
                setup_exception_handlers(app)

                # Include routers.
                include_application_routers(app, dependencies)

                # Store services in app.state for FastAPI dependency injection.
                self._logger.log_state_change(
                    entity="app.state",
                    changes={
                        "services": {
                            "old": None,
                            "new": "service registry built by CompositionRoot",
                        }
                    },
                    change_reason="fastapi_dependency_injection_setup",
                )

                app.state.services = dependencies
                app.state.settings = settings

                self._logger.log_state_snapshot(
                    entity="app.state.services",
                    snapshot={
                        "total_services": len(dependencies),
                    },
                    capture_reason="dependency_injection_verification",
                )

                # Log application startup event.
                self._logger.log_system_event(
                    event_name="fastapi_application_built",
                    category="application_lifecycle",
                    new_value={
                        # Report the configured product title, not the template title.
                        "title": app.title,
                        "version": APP_VERSION,
                        "debug": settings.project.debug,
                        # Make debug-relaxed guards visible in the startup log.
                        "guards_relaxed_by_debug": (
                            list(GUARDS_RELAXED_BY_DEBUG) if settings.project.debug else []
                        ),
                        "host": settings.server.host,
                        "port": settings.server.port,
                    },
                )

                span_ctx.output = {
                    "version": APP_VERSION,
                    "service_count": len(dependencies),
                    "debug": app.debug,
                }
                return app

            except Exception as e:
                # Handle and log any errors during application building.
                error_message = f"Failed to build FastAPI application: {e}"
                self._logger.log_error(
                    error_type="application_building_failed",
                    message=error_message,
                    exception=e,
                    exc_info=True,
                )
                raise ProjectError(error_message) from e


# Bounded shutdown budget for closing async dependencies.
# psycopg_pool.AsyncConnectionPool.close() defaults to timeout=5.0s; 10.0s gives active
# connections room to drain while staying inside Uvicorn's 30s graceful shutdown and Docker's 45s
# stop_grace_period.
SHUTDOWN_CLEANUP_TIMEOUT_SECONDS = 10.0


class _NullSpan:
    def __init__(self) -> None:
        self.output: dict[str, Any] = {}


@contextmanager
def _safe_cleanup_span(logger: Any, service_count: int) -> Iterator[Any]:
    span_cm: Any = None
    span_ctx: Any = _NullSpan()
    try:
        span_cm = logger.span("cleanup_services", input_params={"service_count": service_count})
        span_ctx = span_cm.__enter__()
    except Exception as log_err:
        span_cm = None
        with suppress(Exception):
            sys.stderr.write(f"[cleanup] failed to enter cleanup span: {type(log_err).__name__}\n")
    try:
        yield span_ctx
    finally:
        if span_cm is not None:
            try:
                span_cm.__exit__(None, None, None)
            except Exception as log_err:
                with suppress(Exception):
                    sys.stderr.write(
                        f"[cleanup] failed to exit cleanup span: {type(log_err).__name__}\n"
                    )


async def _close_pool(
    pool: AsyncConnectionPool, timeout: float
) -> tuple[Exception | None, asyncio.CancelledError | None]:
    # asyncio.wait leaves the child alone on caller cancellation and never
    # propagates a child cancellation into the caller.
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    async def close() -> None:
        await pool.close()

    task = asyncio.create_task(close())
    interrupted = None
    while not task.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            task.cancel()
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            try:
                await asyncio.wait({task}, timeout=0.05)
            except asyncio.CancelledError as exc:
                interrupted = interrupted or exc
            return TimeoutError(
                f"Database pool close exceeded {timeout:.2f}s shutdown budget"
            ), interrupted
        try:
            await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError as exc:
            interrupted = interrupted or exc
    if task.cancelled():
        return RuntimeError("Database pool close cancelled internally"), interrupted
    try:
        task.result()
    except Exception as error:
        return error, interrupted
    return None, interrupted


async def cleanup_services(
    services: Dict[str, Any],
    *,
    timeout: float | None = None,
    on_result: Callable[[bool], None] | None = None,
) -> bool:
    logger = get_logger(__name__)
    budget = SHUTDOWN_CLEANUP_TIMEOUT_SECONDS if timeout is None else timeout
    error = interrupted = None
    with _safe_cleanup_span(logger, len(services)) as span_ctx:
        pool = services.get("db_pool")
        if pool:
            error, interrupted = await _close_pool(pool, budget)
        if error is not None:
            increment_span_stat("error_count")
            increment_span_stat("cleanup_failed")
            span_ctx.output = {
                "status": "partial_failure",
                "error_count": 1,
                "failed_steps": ["db_pool"],
            }
        else:
            span_ctx.output = {"status": "cleaned"}
        try:
            if error is not None:
                logger.log_error(
                    error_type="cleanup_pool_timed_out"
                    if isinstance(error, TimeoutError)
                    else "cleanup_pool_failed",
                    message="Failed to close database pool",
                    exception=error,
                )
            else:
                logger.log_system_event(event_name="services_cleaned_up", category="cleanup")
        except Exception as log_err:
            with suppress(Exception):
                sys.stderr.write(
                    f"[cleanup] could not log cleanup result: {type(log_err).__name__}\n"
                )
    if on_result is not None:
        on_result(error is None)
    if interrupted is not None:
        raise interrupted
    return error is None
