# FILE: tests/application/test_llm_service_retry.py
# SUMMARY: Tests for the retry policy and token accounting of live LLM calls.

import asyncio
import email.utils
import json
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_openai import ChatOpenAI
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError as OpenAIAuthenticationError,
    BadRequestError,
    ConflictError as OpenAIConflictError,
    InternalServerError,
    NotFoundError as OpenAINotFoundError,
    PermissionDeniedError,
    RateLimitError,
    UnprocessableEntityError,
)
from pydantic import SecretStr, ValidationError
from tenacity import RetryCallState, wait_none

from project.domain.exceptions import ExternalServiceError, UpstreamAuthenticationError
from project.infrastructure.agents import llm_service_live as live_module
from project.infrastructure.agents.llm_service_live import LLMServiceLiveMixin
from tests.conftest import _FixtureSettings as FixtureSettings


# Build the provider timeout the retry policy is supposed to treat as retryable.
def _timeout_error() -> APITimeoutError:
    return APITimeoutError(request=httpx.Request("POST", "https://provider.invalid/v1"))


# Build a provider rate-limit error, the second retryable shape; optionally with the
# Retry-After headers a wait-strategy test wants to check.
def _rate_limit_error(headers: dict[str, str] | None = None) -> RateLimitError:
    request = httpx.Request("POST", "https://provider.invalid/v1")
    response = httpx.Response(status_code=429, request=request, headers=headers)
    return RateLimitError("slow down", response=response, body=None)


# Build any openai status error, so one helper covers the whole translation matrix.
def _status_error(error_class: type[APIStatusError], status_code: int) -> APIStatusError:
    request = httpx.Request("POST", "https://provider.invalid/v1")
    response = httpx.Response(status_code=status_code, request=request)
    return error_class("provider said no", response=response, body=None)


# A RetryCallState whose last attempt failed with `error` — enough for a wait strategy to read.
def _retry_state_for(error: BaseException) -> RetryCallState:
    state = RetryCallState(retry_object=MagicMock(), fn=None, args=(), kwargs={})
    state.set_exception((type(error), error, None))
    return state


# Live mixin plus the two contract attributes LLMService.__init__ normally supplies.
class _RetryHarness(LLMServiceLiveMixin):
    # Any: both are MagicMock stubs here, not the real Settings/SemanticLogger.
    _settings: Any

    _logger: Any


_HI: list[BaseMessage] = [HumanMessage(content="hi")]


def _logged_successes(instance: _RetryHarness) -> list[bool]:
    return [call.kwargs["success"] for call in instance._logger.log_llm_call.call_args_list]


def _build_instance(
    test_settings: FixtureSettings,
    *,
    side_effect: Any = None,
    return_value: Any = None,
) -> _RetryHarness:
    instance = _RetryHarness.__new__(_RetryHarness)
    runnable = AsyncMock()
    runnable.ainvoke = AsyncMock(side_effect=side_effect, return_value=return_value)
    instance._bound_llm = runnable
    instance._settings = test_settings
    instance._logger = MagicMock()
    return instance


# Strip the exponential wait so the retry tests measure behaviour, not wall-clock sleep.
@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    # wait_exponential is resolved from the module namespace at call time, so
    # replacing the name is enough — the real policy keeps its min=2s backoff in production.
    monkeypatch.setattr(live_module, "wait_exponential", lambda **_: wait_none())


# What the retry loop does with retryable failures, permanent failures, and success.
class TestRetryPolicy:
    # max_retries=0 is what stops the SDK's own retries from multiplying Tenacity's;
    # max_tokens and timeout were never checked reaching the client either.
    @pytest.mark.unit
    def test_llm_client_kwargs_reach_chat_openai(
        self, test_settings: FixtureSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import patch

        # test_settings is session-scoped: a plain assignment would leak "live" mode onward.
        monkeypatch.setattr(test_settings.agent, "llm_mode", "live")
        instance = _RetryHarness.__new__(_RetryHarness)
        instance._settings = test_settings
        instance._logger = MagicMock()
        with patch("langchain_openai.ChatOpenAI") as client:
            instance._initialize_llm()
        kwargs = client.call_args.kwargs
        assert kwargs["max_retries"] == 0
        assert kwargs["max_tokens"] == test_settings.agent.max_tokens
        assert kwargs["timeout"] == test_settings.llm.request_timeout

    @pytest.mark.unit
    async def test_transient_failure_is_retried_until_success(
        self, test_settings: FixtureSettings
    ) -> None:
        instance = _build_instance(
            test_settings,
            side_effect=[_timeout_error(), _rate_limit_error(), AIMessage(content="ok")],
        )

        result = await instance._call_llm_with_retry([HumanMessage(content="hi")])

        assert result.content == "ok"
        assert instance._bound_llm.ainvoke.await_count == 3
        # Each failed attempt logs its own success=False before the retry; only the last is True.
        calls = instance._logger.log_llm_call.call_args_list
        assert [call.kwargs["success"] for call in calls] == [False, False, True]
        assert calls[0].kwargs["error"] == "Request timed out."
        assert calls[1].kwargs["error"] == "slow down"
        assert "error" not in calls[2].kwargs
        retry_errors = [
            call.kwargs["error_type"] for call in instance._logger.log_error.call_args_list
        ]
        assert retry_errors == ["llm_call_retryable_error", "llm_call_retryable_error"]

    @pytest.mark.unit
    async def test_attempts_stop_at_the_configured_limit(
        self, test_settings: FixtureSettings
    ) -> None:
        limit = test_settings.agent.max_llm_call_retries
        provider_error = _timeout_error()
        instance = _build_instance(test_settings, side_effect=provider_error)

        # Exhausted retries leave as a domain error, like every other provider failure.
        with pytest.raises(ExternalServiceError) as raised:
            await instance._call_llm_with_retry([HumanMessage(content="hi")])

        assert instance._bound_llm.ainvoke.await_count == limit
        assert raised.value.__cause__ is provider_error
        calls = instance._logger.log_llm_call.call_args_list
        assert [c.kwargs["success"] for c in calls] == [False] * limit
        assert all(c.kwargs["duration_ms"] >= 0 for c in calls)

    # Only the provider's transient shapes are retryable; a bug must surface immediately.
    @pytest.mark.unit
    async def test_unexpected_error_is_not_retried(self, test_settings: FixtureSettings) -> None:
        instance = _build_instance(test_settings, side_effect=ValueError("bad argument"))

        with pytest.raises(ValueError):
            await instance._call_llm_with_retry([HumanMessage(content="hi")])

        assert instance._bound_llm.ainvoke.await_count == 1
        assert _logged_successes(instance) == [False]

    @pytest.mark.unit
    async def test_uninitialised_provider_is_named(self, test_settings: FixtureSettings) -> None:
        instance = _build_instance(test_settings, return_value=AIMessage(content="ok"))
        instance._bound_llm = None

        with pytest.raises(Exception, match="not initialized"):
            await instance._call_llm_with_retry(_HI)

        assert instance._logger.log_llm_call.call_count == 0

    # A malformed 200 raises one of these; a raw parsing exception otherwise reached the caller.
    @pytest.mark.unit
    @pytest.mark.parametrize(
        "error",
        [
            KeyError("choices"),
            IndexError(),
            TypeError(),
            AttributeError(),
            json.JSONDecodeError("Expecting value", "not json", 0),
        ],
    )
    async def test_malformed_provider_reply_maps_to_domain_error(
        self, test_settings: FixtureSettings, error: Exception
    ) -> None:
        instance = _build_instance(test_settings, side_effect=error)

        with pytest.raises(ExternalServiceError):
            await instance._call_llm_with_retry([HumanMessage(content="hi")])

        assert instance._bound_llm.ainvoke.await_count == 1
        kwargs = instance._logger.log_llm_call.call_args.kwargs
        assert kwargs["success"] is False
        assert kwargs["error"] == "invalid_provider_reply"
        assert kwargs["duration_ms"] >= 0

    # Through the real client, not a raised stand-in: ChatOpenAI turns a 200 whose content is an
    # object into pydantic's ValidationError while building the AIMessage. That was a 500 until
    # 2026-09-28; it is the provider's broken reply, a 502, and not retried.
    @pytest.mark.unit
    async def test_a_reply_whose_content_is_not_text_is_the_providers_error(
        self, test_settings: FixtureSettings
    ) -> None:
        requests: list[httpx.Request] = []

        def reply(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            message = {"role": "assistant", "content": {"text": "hi"}}
            choice = {"index": 0, "finish_reason": "stop", "message": message}
            return httpx.Response(200, json={"id": "r", "model": "m", "choices": [choice]})

        instance = _build_instance(test_settings)
        instance._bound_llm = ChatOpenAI(
            model="m",
            api_key=SecretStr("not-a-key"),
            base_url="https://provider.invalid/v1",
            max_retries=0,
            http_async_client=httpx.AsyncClient(transport=httpx.MockTransport(reply)),
        )

        with pytest.raises(ExternalServiceError) as caught:
            await instance._call_llm_with_retry([HumanMessage(content="hi")])

        assert isinstance(caught.value.__cause__, ValidationError)
        assert len(requests) == 1
        kwargs = instance._logger.log_llm_call.call_args.kwargs
        assert kwargs["success"] is False
        assert kwargs["error"] == "invalid_provider_reply"
        assert "not-a-key" not in str(kwargs)

    @pytest.mark.unit
    async def test_cancel_during_wait_logs_only_started_attempt_and_preserves_identity(
        self, test_settings: FixtureSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cancel_in_call = asyncio.CancelledError()
        in_call = _build_instance(test_settings, side_effect=cancel_in_call)
        with pytest.raises(asyncio.CancelledError) as caught:
            await in_call._call_llm_with_retry([HumanMessage(content="hi")])
        assert caught.value is cancel_in_call
        assert in_call._bound_llm.ainvoke.await_count == 1
        assert in_call._logger.log_llm_call.call_args.kwargs["error"] == "cancelled"

        # Wait between attempts is not an attempt: cancel while sleeping after a 429 Retry-After.
        started_wait = asyncio.Event()
        monkeypatch.setattr(live_module, "_wait_after_retry_header", lambda _s: 10.0)
        waiting = _build_instance(
            test_settings,
            side_effect=[_rate_limit_error(headers={"retry-after": "10"}), AIMessage(content="ok")],
        )
        orig_log = waiting._logger.log_llm_call

        def on_log(*a: Any, **kw: Any) -> None:
            started_wait.set()
            orig_log(*a, **kw)

        waiting._logger.log_llm_call = MagicMock(side_effect=on_log)
        task = asyncio.create_task(waiting._call_llm_with_retry([HumanMessage(content="hi")]))
        await started_wait.wait()
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert waiting._bound_llm.ainvoke.await_count == 1
        assert waiting._logger.log_llm_call.call_count == 1

    @pytest.mark.unit
    @pytest.mark.parametrize("broken_method", ["log_error", "log_llm_call", "both"])
    @pytest.mark.parametrize("kind", ["ok", "retry", "auth", "parse"])
    async def test_broken_telemetry_preserves_outcome(
        self, test_settings: FixtureSettings, broken_method: str, kind: str
    ) -> None:
        good = AIMessage(content="ok")
        auth = _status_error(OpenAIAuthenticationError, 401)
        parse_err = KeyError("choices")
        side_effect = {
            "ok": [good],
            "retry": [_timeout_error(), good],
            "auth": [auth],
            "parse": [parse_err],
        }[kind]
        instance = _build_instance(test_settings, side_effect=side_effect)
        if broken_method in {"log_error", "both"}:
            instance._logger.log_error.side_effect = RuntimeError("error sink failed")
        if broken_method in {"log_llm_call", "both"}:
            instance._logger.log_llm_call.side_effect = RuntimeError("llm sink failed")

        if kind in {"ok", "retry"}:
            result = await instance._call_llm_with_retry(_HI)
            assert result is good
        elif kind == "auth":
            with pytest.raises(UpstreamAuthenticationError) as auth_raised:
                await instance._call_llm_with_retry(_HI)
            assert auth_raised.value.__cause__ is auth
        else:
            with pytest.raises(ExternalServiceError) as parse_raised:
                await instance._call_llm_with_retry(_HI)
            assert parse_raised.value.__cause__ is parse_err
        assert instance._bound_llm.ainvoke.await_count == (2 if kind == "retry" else 1)

    @pytest.mark.unit
    async def test_task_cancel_survives_log_llm_call_failure(
        self, test_settings: FixtureSettings
    ) -> None:
        started = asyncio.Event()

        async def hold(_messages: list[BaseMessage]) -> BaseMessage:
            started.set()
            await asyncio.Event().wait()
            return AIMessage(content="unreachable")

        instance = _build_instance(test_settings, side_effect=hold)
        instance._logger.log_llm_call.side_effect = RuntimeError("sink unavailable")
        task = asyncio.create_task(instance._call_llm_with_retry(_HI))
        await asyncio.wait_for(started.wait(), timeout=3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()


# Mirrors the SDK's own 120s cap and its three header shapes (ms, seconds, HTTP-date).
# no_backoff (fixture) patches wait_exponential to wait_none(), so a fallback reads as 0.
class TestRetryAfterWait:
    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("headers", "expected"),
        [
            ({"retry-after": "7"}, 7.0),
            ({"retry-after-ms": "250"}, 0.25),
            ({}, 0),
            ({"retry-after": "90"}, 90.0),
            ({"retry-after": "150"}, 0),  # over the 120s cap: falls back
            ({"retry-after": "not-a-date"}, 0),  # unparsable: falls back
        ],
    )
    def test_retry_after_header_or_fallback(self, headers: dict[str, str], expected: Any) -> None:
        state = _retry_state_for(_rate_limit_error(headers=headers))

        assert live_module._wait_after_retry_header(state) == expected

    # Built at call time: a value baked into the parametrize table drifts past `abs=2`.
    @pytest.mark.unit
    def test_http_date_retry_after_is_honoured(self) -> None:
        soon = email.utils.formatdate(time.time() + 30, usegmt=True)
        state = _retry_state_for(_rate_limit_error(headers={"retry-after": soon}))

        assert live_module._wait_after_retry_header(state) == pytest.approx(30, abs=2)


# Every shape of provider failure, and the domain error the caller is given instead.
class TestProviderErrorsBecomeDomainErrors:
    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("error_class", "status_code"),
        [(OpenAIAuthenticationError, 401), (PermissionDeniedError, 403)],
    )
    async def test_rejected_credentials_are_named_as_the_upstream_side(
        self,
        test_settings: FixtureSettings,
        error_class: type[APIStatusError],
        status_code: int,
    ) -> None:
        provider_error = _status_error(error_class, status_code)
        instance = _build_instance(test_settings, side_effect=provider_error)

        with pytest.raises(UpstreamAuthenticationError) as raised:
            await instance._call_llm_with_retry([HumanMessage(content="hi")])

        assert raised.value.__cause__ is provider_error
        # A subclass of ExternalServiceError: the caller's own credentials were never in question.
        assert isinstance(raised.value, ExternalServiceError)
        assert instance._bound_llm.ainvoke.await_count == 1
        assert _logged_successes(instance) == [False]

    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("error_class", "status_code"),
        [(RateLimitError, 429), (InternalServerError, 503), (APIStatusError, 418)],
    )
    async def test_other_provider_failures_become_the_upstream_error(
        self,
        test_settings: FixtureSettings,
        error_class: type[APIStatusError],
        status_code: int,
    ) -> None:
        provider_error = _status_error(error_class, status_code)
        instance = _build_instance(test_settings, side_effect=provider_error)

        with pytest.raises(ExternalServiceError) as raised:
            await instance._call_llm_with_retry([HumanMessage(content="hi")])

        assert not isinstance(raised.value, UpstreamAuthenticationError)
        assert raised.value.__cause__ is provider_error

    # The non-status provider failures translate too, once their retries are spent.
    @pytest.mark.unit
    async def test_a_dropped_connection_becomes_the_upstream_error(
        self, test_settings: FixtureSettings
    ) -> None:
        provider_error = APIConnectionError(
            request=httpx.Request("POST", "https://provider.invalid/v1")
        )
        instance = _build_instance(test_settings, side_effect=provider_error)

        with pytest.raises(ExternalServiceError) as raised:
            await instance._call_llm_with_retry([HumanMessage(content="hi")])

        assert raised.value.__cause__ is provider_error

    # The deliberate hole in the translation: the provider understood and refused the
    # request, so the identical retry fails identically forever — reported as 500, not 502.
    @pytest.mark.unit
    @pytest.mark.parametrize(
        ("error_class", "status_code"),
        [
            (BadRequestError, 400),
            (OpenAINotFoundError, 404),
            (OpenAIConflictError, 409),
            (UnprocessableEntityError, 422),
        ],
    )
    async def test_a_request_the_provider_refuses_is_left_untranslated(
        self,
        test_settings: FixtureSettings,
        error_class: type[APIStatusError],
        status_code: int,
    ) -> None:
        provider_error = _status_error(error_class, status_code)
        instance = _build_instance(test_settings, side_effect=provider_error)

        with pytest.raises(error_class) as raised:
            await instance._call_llm_with_retry([HumanMessage(content="hi")])

        assert raised.value is provider_error
        assert not isinstance(raised.value, ExternalServiceError)
        assert _logged_successes(instance) == [False]

    @pytest.mark.unit
    async def test_the_permanent_failure_is_still_logged_before_it_is_translated(
        self, test_settings: FixtureSettings
    ) -> None:
        instance = _build_instance(
            test_settings, side_effect=_status_error(OpenAIAuthenticationError, 401)
        )

        with pytest.raises(UpstreamAuthenticationError):
            await instance._call_llm_with_retry([HumanMessage(content="hi")])

        # Translating inside the loop's own except clauses would end retrying after one
        # attempt (tenacity re-reads the raised type) and skip the provider's own log message.
        assert instance._logger.log_llm_call.call_args.kwargs["success"] is False
        assert instance._logger.log_error.call_args.kwargs["error_type"] == "llm_call_failed"


class TestTokenAccounting:
    @pytest.mark.unit
    async def test_usage_metadata_reaches_the_log_event(
        self, test_settings: FixtureSettings
    ) -> None:
        reply = AIMessage(
            content="ok",
            usage_metadata={"input_tokens": 11, "output_tokens": 5, "total_tokens": 16},
        )
        instance = _build_instance(test_settings, side_effect=[_timeout_error(), reply])

        await instance._call_llm_with_retry([HumanMessage(content="hi")])

        first, second = [c.kwargs for c in instance._logger.log_llm_call.call_args_list]
        assert first["success"] is False and "input_tokens" not in first
        assert (second["input_tokens"], second["output_tokens"], second["total_tokens"]) == (
            11,
            5,
            16,
        )
        assert second["success"] is True

    @pytest.mark.unit
    async def test_missing_usage_metadata_logs_none_not_zero(
        self, test_settings: FixtureSettings
    ) -> None:
        instance = _build_instance(test_settings, return_value=AIMessage(content="ok"))

        await instance._call_llm_with_retry([HumanMessage(content="hi")])

        kwargs = instance._logger.log_llm_call.call_args.kwargs
        assert kwargs["input_tokens"] is None
        assert kwargs["total_tokens"] is None


# finish_reason must survive from the raw provider reply to the log_llm_call call site — a
# truncated reply (finish_reason="length") otherwise looks identical to a complete one.
class TestFinishReasonReachesTheLog:
    @pytest.mark.unit
    @pytest.mark.parametrize("finish_reason", ["length", "stop", None])
    async def test_finish_reason_reaches_the_log(
        self, test_settings: FixtureSettings, finish_reason: str | None
    ) -> None:
        meta = {"finish_reason": finish_reason} if finish_reason is not None else {}
        instance = _build_instance(
            test_settings, return_value=AIMessage(content="ok", response_metadata=meta)
        )
        await instance._call_llm_with_retry([HumanMessage(content="hi")])
        assert instance._logger.log_llm_call.call_args.kwargs["finish_reason"] == finish_reason


@pytest.mark.unit
@pytest.mark.parametrize("mode", ["mock", "live"])
def test_provider_sdk_loads_on_live_start_only(mode: str) -> None:
    import os
    import subprocess
    import sys

    code = """
import sys
from project.core import composition_root
from project.infrastructure.agents.llm_service import LLMService

assert "openai" not in sys.modules and "langchain_openai" not in sys.modules
LLMService()
expected = sys.argv[1] == "live"
assert ("openai" in sys.modules) is expected
assert ("langchain_openai" in sys.modules) is expected
"""
    result = subprocess.run(
        [sys.executable, "-c", code, mode],
        env=os.environ
        | {
            "AGENT_LLM_MODE": mode,
            "OPENAI_COMPATIBLE_API_KEY": "fixture",
            "OPENAI_COMPATIBLE_BASE_URL": "http://127.0.0.1:1/v1",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


class TestWireProviderResponseValidation:
    @pytest.mark.unit
    async def test_live_wire_responses_validate_error_payloads_roles_and_telemetry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient
        from project.infrastructure.agents.llm_service import LLMService
        from project.infrastructure.api.exception_handlers import setup_exception_handlers

        queue: list[tuple[int, dict[str, Any], dict[str, str]]] = []
        seen_requests = 0

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                pass

            def do_POST(self) -> None:
                nonlocal seen_requests
                seen_requests += 1
                self.rfile.read(int(self.headers.get("content-length", "0")))
                status_code, payload, extra_headers = queue.pop(0)
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for k, v in extra_headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        monkeypatch.setenv("AGENT_LLM_MODE", "live")
        monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", f"http://127.0.0.1:{port}/v1")
        monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "local-synthetic-key")
        monkeypatch.setenv("OPENAI_COMPATIBLE_MODEL", "gpt-4o-mini")
        monkeypatch.setenv("AGENT_MAX_LLM_CALL_RETRIES", "2")
        try:
            service = LLMService()
            logger_mock = MagicMock()
            service._logger = logger_mock

            def _chat(message: dict[str, Any], finish_reason: str = "stop") -> dict[str, Any]:
                return {
                    "id": "chatcmpl-local",
                    "created": 1,
                    "model": "gpt-4o-mini",
                    "object": "chat.completion",
                    "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
                }

            # 1. Valid assistant text reply + valid tool call with empty text.
            queue.append((200, _chat({"role": "assistant", "content": "ok-text"}), {}))
            text_reply = await service.call(_HI)
            assert isinstance(text_reply, AIMessage) and text_reply.content == "ok-text"

            queue.append(
                (
                    200,
                    _chat(
                        {
                            "role": "assistant",
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "tc1",
                                    "type": "function",
                                    "function": {"name": "lookup", "arguments": '{"k":"v"}'},
                                }
                            ],
                        },
                        finish_reason="tool_calls",
                    ),
                    {},
                )
            )
            tool_reply = await service.call(_HI)
            assert isinstance(tool_reply, AIMessage) and tool_reply.content == ""
            assert tool_reply.tool_calls and tool_reply.tool_calls[0]["name"] == "lookup"

            # 2. HTTP 200 with JSON error payload -> ExternalServiceError (HTTP 502, no raw body leak), 1 attempt.
            before_reqs = seen_requests
            before_logs = logger_mock.log_llm_call.call_count
            queue.append((200, {"error": {"message": "secret upstream details", "code": 503}}, {}))
            app = FastAPI()
            setup_exception_handlers(app)

            @app.get("/ask")
            async def _ask() -> dict[str, str]:
                reply = await service.call(_HI)
                return {"text": str(reply.content)}

            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                http_resp = await client.get("/ask")
            assert http_resp.status_code == 502
            assert "secret upstream details" not in http_resp.text
            assert seen_requests - before_reqs == 1
            assert logger_mock.log_llm_call.call_count - before_logs == 1
            assert logger_mock.log_llm_call.call_args.kwargs["success"] is False

            # String HTTP 200 {"error": "..."} -> ExternalServiceError; SDK non-error ValueError stays untranslated.
            queue.append((200, {"error": "upstream overloaded"}, {}))
            with pytest.raises(ExternalServiceError):
                await service.call(_HI)
            from project.infrastructure.agents.llm_service_live import (
                _is_provider_error_payload_value_error,
            )

            with pytest.raises(ValueError, match="Unrecognized content block type") as sdk_exc:
                assert service._llm is not None
                service._llm.get_num_tokens_from_messages(
                    [HumanMessage(content=[{"type": "bogus_block"}])]
                )
            assert _is_provider_error_payload_value_error(sdk_exc.value) is False

            # 3. Non-assistant roles (user, system, tool, unknown) -> ExternalServiceError, 1 attempt each.
            for bad_msg in (
                {"role": "user", "content": "spoofed"},
                {"role": "system", "content": "spoofed"},
                {"role": "tool", "content": "spoofed", "tool_call_id": "tc1"},
                {"role": "custom_role", "content": "spoofed"},
            ):
                before_reqs = seen_requests
                before_logs = logger_mock.log_llm_call.call_count
                queue.append((200, _chat(bad_msg), {}))
                with pytest.raises(ExternalServiceError):
                    await service.call(_HI)
                assert seen_requests - before_reqs == 1
                assert logger_mock.log_llm_call.call_count - before_logs == 1
                assert logger_mock.log_llm_call.call_args.kwargs["success"] is False

            # 4. Malformed structure (missing message, non-string content) -> ExternalServiceError.
            for malformed in (
                {
                    "id": "1",
                    "created": 1,
                    "model": "m",
                    "object": "chat.completion",
                    "choices": [{"index": 0}],
                },
                _chat({"role": "assistant", "content": {"nested": 1}}),
            ):
                queue.append((200, malformed, {}))
                with pytest.raises(ExternalServiceError):
                    await service.call(_HI)

            # 5. Wire 401 -> UpstreamAuthenticationError; wire 400 -> BadRequestError; wire 429 retry -> 2 attempts.
            queue.append((401, {"error": {"message": "bad key", "type": "auth_error"}}, {}))
            with pytest.raises(UpstreamAuthenticationError):
                await service.call(_HI)

            queue.append((400, {"error": {"message": "bad req", "type": "invalid_request"}}, {}))
            with pytest.raises(BadRequestError):
                await service.call(_HI)

            before_reqs = seen_requests
            before_logs = logger_mock.log_llm_call.call_count
            queue.append((429, {"error": {"message": "slow"}}, {"Retry-After": "0"}))
            queue.append((200, _chat({"role": "assistant", "content": "after-retry"}), {}))
            retried = await service.call(_HI)
            assert retried.content == "after-retry"
            assert seen_requests - before_reqs == 2
            assert logger_mock.log_llm_call.call_count - before_logs == 2

            # 6. Telemetry failure never masks a valid reply.
            logger_mock.log_llm_call.side_effect = RuntimeError("telemetry broken")
            queue.append((200, _chat({"role": "assistant", "content": "still-ok"}), {}))
            assert (await service.call(_HI)).content == "still-ok"
        finally:
            server.shutdown()
            server.server_close()
