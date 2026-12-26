# FILE: tests/conftest.py
# SUMMARY: Global test configuration and fixtures for the FastAPI backend test suite.

import json
from contextvars import ContextVar
from fastapi import routing
import pytest
import os
from pathlib import Path
from typing import Any, AsyncGenerator, Generator
from unittest.mock import patch
from httpx import AsyncClient, ASGITransport
from fastapi import FastAPI

from project.core.composition_root import CompositionRoot
from project.core.config import (
    Settings,
    clear_settings_override,
    get_settings,
    set_settings_override,
)
from pydantic import SecretStr

from project.core.logging import setup_logging, get_logger

# Functional tests run inside Docker only; exclude from local collection.
collect_ignore_glob = ["functional/*"]

# Setup logging for tests to ensure logs are captured but don't spam stdout unless failed
setup_logging(level="DEBUG", force=True)
logger = get_logger(__name__)


class _FixtureSettings(Settings):
    def __init__(self) -> None:
        # Set required env vars before base init to satisfy validation.
        os.environ.setdefault("OPENAI_COMPATIBLE_API_KEY", "test_api_key")
        # Initialize base settings.
        super().__init__()
        # Run tests on the production path. With debug=True, Starlette answers
        # unhandled exceptions from its own ServerErrorMiddleware and the app's registered
        # Exception handler is never reached — so the whole suite silently exercised a code path
        # that production does not use, and validate_runtime()'s CORS/password guards were off too.
        self.project.debug = False

        # Server config
        self.server.host = "127.0.0.1"
        self.server.port = 8000
        self.server.workers = 1
        # A concrete origin, because validate_runtime() rejects the wildcard
        # once debug is off — which is exactly the guard this suite should be running under.
        self.server.cors_origins = ["http://127.0.0.1:8000"]

        # LLM config
        self.llm.api_key = SecretStr("test_api_key")
        self.llm.model = "test-model"
        self.agent.llm_mode = "mock"
        self.agent.llm_readiness_check_mode = "init"
        # The shipped prompts, whatever AGENT_PROMPTS_DIR a developer's .env or shell names: a
        # suite that read it failed a database test on a missing prompt (round-4 finding K12).
        self.agent.prompts_dir = Path(__file__).resolve().parents[1] / "project" / "prompts"
        self.agent.system_prompt_name = "example_assistant_prompt.txt"

        # Database config
        # Pin the toggle explicitly. Settings read the developer's own .env, so
        # without this line a checkout running with POSTGRES_ENABLED=false makes every test that
        # exercises the database-enabled path silently assert the opposite of what it claims.
        self.postgres.enabled = True
        self.postgres.user = "test_user"
        self.postgres.password = SecretStr("test_password")
        self.postgres.db = "test_db"
        self.postgres.host = "localhost"
        self.postgres.port = 5432


@pytest.fixture(scope="session")
def test_settings() -> _FixtureSettings:
    # Return test settings instance.
    return _FixtureSettings()


@pytest.fixture(scope="function")
def fastapi_app(test_settings: _FixtureSettings) -> Generator[FastAPI, None, None]:
    # Install one canonical settings override used by all runtime modules.
    set_settings_override(test_settings)
    try:
        # Build FastAPI application with test settings.
        composition_root = CompositionRoot()
        app = composition_root.build_application()

        # Also override dependency injection for endpoints.
        app.dependency_overrides[get_settings] = lambda: test_settings

        yield app
    finally:
        clear_settings_override()


# Here rather than in a vertical's own test file, which is where it used to live —
# in two files at once, in two shapes. Every storage-backed vertical needs it to prove its half of
# ADR-006 (routes absent, service key present and None), so a project's second vertical copied it
# and the day the shipped vertical was deleted its copy went with it. Takes no arguments and builds
# its own application, so it neither collides with `fastapi_app` nor depends on it.
@pytest.fixture(scope="function")
def app_without_postgres() -> Generator[FastAPI, None, None]:
    settings = _FixtureSettings()
    settings.postgres.enabled = False
    set_settings_override(settings)
    try:
        yield CompositionRoot().build_application()
    finally:
        clear_settings_override()


@pytest.fixture(scope="function")
async def async_client(fastapi_app: FastAPI) -> AsyncGenerator[AsyncClient, None]:
    # Create AsyncClient with ASGITransport.
    transport = ASGITransport(app=fastapi_app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.fixture(autouse=True)
def pin_postgres_toggle(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    # Settings and the migration gate both read POSTGRES_ENABLED from the
    # environment and from .env. Without pinning it here, a checkout that declares no relational
    # store makes every test of the database-enabled path assert the opposite of its own name —
    # and the CI leg that runs the suite with the database off fails for the wrong reason.
    # Tests that want the disabled path override this with their own monkeypatch.setenv.
    monkeypatch.setenv("POSTGRES_ENABLED", "true")
    yield


@pytest.fixture(autouse=True)
def pin_llm_mode_toggle(monkeypatch: pytest.MonkeyPatch) -> Generator[None, None, None]:
    # Symmetric to pin_postgres_toggle above, for the same reason.
    # `_FixtureSettings.__init__` forces `self.agent.llm_mode = "mock"` on the object it builds,
    # but that only helps a test that goes through the `test_settings`/`fastapi_app` fixtures. A
    # test that constructs `LLMService()` directly reads the process-wide `get_settings()`, whose
    # `AgentSettings` (env_prefix="AGENT_") is built straight from the environment and the
    # operator's own .env — unpinned, AGENT_LLM_MODE=live there makes `_initialize_llm()` build a
    # real provider client instead of the deterministic mock, and the mock-mode assertions the
    # test is actually checking never run. Tests that want the live path override this with their
    # own monkeypatch.setenv, the same escape hatch pin_postgres_toggle documents above.
    monkeypatch.setenv("AGENT_LLM_MODE", "mock")
    yield


@pytest.fixture
def log_capture() -> Generator[list, None, None]:
    # Create list to capture log messages.
    captured_logs = []

    # Mock the underlying logger methods.
    with patch("project.core.logging.logger.SemanticLogger.log_event") as mock_log:

        def side_effect(event_type: str, msg: str, *args: Any, **kwargs: Any) -> None:
            captured_logs.append(
                {"event_type": event_type, "msg": msg, "args": args, "kwargs": kwargs}
            )

        mock_log.side_effect = side_effect
        yield captured_logs


# Returns path templates, e.g. {"/health/", "/reference-tasks/{task_id}"}.
# Tests used to read `app.routes` directly. Starlette 1.x stopped flattening included
# routers into that list — `include_router` now leaves an opaque `_IncludedRouter` entry with no
# `path`, so the same comprehension silently returned only the docs routes and an assertion that
# a vertical is registered started failing while the endpoint served fine. The OpenAPI document
# is the application's own answer to "what do I serve" and is public API, so it cannot drift the
# same way. Routes hidden with include_in_schema=False are invisible here; the kernel ships none.
def registered_paths(app: FastAPI) -> set[str]:
    return set(app.openapi()["paths"])


# Consume the verification destinations before collection can spawn a child pytest.
def pytest_configure(config: pytest.Config) -> None:
    config.option.mayak_db_summary = os.environ.pop("MAYAK_DB_TEST_SUMMARY_FILE", None)
    destination = os.environ.pop("MAYAK_HTTP_CALLS", None)
    if not destination:
        return
    method = ContextVar("http_method", default="")
    calls: set[tuple[str, int, str, str]] = set()
    dispatch, handle = routing.run_endpoint_function, routing.APIRoute.handle

    async def request(route: routing.APIRoute, scope: Any, receive: Any, send: Any) -> None:
        token = method.set(scope["method"])
        try:
            await handle(route, scope, receive, send)
        finally:
            method.reset(token)

    async def invoke(**kwargs: Any) -> Any:
        dep = kwargs["dependant"]
        code = getattr(dep.call, "__code__", None)
        if code and method.get():
            calls.add((code.co_filename, code.co_firstlineno, method.get(), dep.path))
        return await dispatch(**kwargs)

    patches = pytest.MonkeyPatch()
    patches.setattr(routing, "run_endpoint_function", invoke)
    patches.setattr(routing.APIRoute, "handle", request)
    config.add_cleanup(patches.undo)

    def save() -> None:
        Path(destination).write_text(json.dumps(sorted(calls)))

    config.add_cleanup(save)
