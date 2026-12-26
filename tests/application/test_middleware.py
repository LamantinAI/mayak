# FILE: tests/application/test_middleware.py
# SUMMARY: Tests for the logging middleware — query-parameter masking and inbound request-id resolution.

from __future__ import annotations

import uuid
from typing import Any, Iterator
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from httpx import ASGITransport, AsyncClient

from project.core.logging.context import get_trace_id
from project.infrastructure.api.middleware import (
    _SENSITIVE_PARAM_PATTERN,
    _extract_or_generate_request_id,
    _sanitize_params,
)

MASK = "***"

# Read from the pattern rather than restated here. A hand-copied list is a second
# source of truth that goes stale the first time someone adds a word to the regex and no test
# notices; deriving it means a new word arrives already covered.
SENSITIVE_WORDS = tuple(_SENSITIVE_PARAM_PATTERN.pattern.strip("()").split("|"))

# A spec-shaped W3C traceparent whose middle segment is the trace id.
TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"

# The 32-hex segment the middleware must lift out of TRACEPARENT.
TRACEPARENT_TRACE_ID = "0af7651916cd43dd8448eb211c80319c"


# Build the smallest object `_extract_or_generate_request_id` accepts — one that answers
# case-insensitive `.headers.get`.
# Returns a stand-in for fastapi.Request exposing only the attribute under test.
def _request_carrying(headers: dict[str, str]) -> Any:
    folded = {name.lower(): value for name, value in headers.items()}
    return type(
        "_StubRequest",
        (),
        {"headers": type("_StubHeaders", (), {"get": staticmethod(folded.get)})()},
    )()


class TestQueryParameterMasking:
    @pytest.mark.unit
    @pytest.mark.parametrize("word", SENSITIVE_WORDS)
    def test_every_declared_sensitive_word_is_masked(self, word: str) -> None:
        masked = _sanitize_params({word: "value-that-must-not-survive"})

        assert masked == {word: MASK}

    @pytest.mark.unit
    @pytest.mark.parametrize("name", ["api_key", "access_token", "auth_code", "x-secret-header"])
    def test_the_word_is_matched_anywhere_in_the_name(self, name: str) -> None:
        assert _sanitize_params({name: "value"})[name] == MASK

    @pytest.mark.unit
    @pytest.mark.parametrize("name", ["API_TOKEN", "Secret_Key", "PassWord"])
    def test_matching_ignores_case(self, name: str) -> None:
        assert _sanitize_params({name: "value"})[name] == MASK

    @pytest.mark.unit
    def test_ordinary_parameters_pass_through_untouched(self) -> None:
        ordinary = {"page": "1", "limit": "10", "query": "hello", "sort": "asc"}

        assert _sanitize_params(ordinary) == ordinary

    @pytest.mark.unit
    def test_masking_is_per_key_not_all_or_nothing(self) -> None:
        assert _sanitize_params({"api_key": "s3cr3t", "page": "1"}) == {
            "api_key": MASK,
            "page": "1",
        }

    @pytest.mark.unit
    def test_empty_mapping_stays_empty(self) -> None:
        assert _sanitize_params({}) == {}


class TestInboundRequestIdResolution:
    # Verify a caller's own id survives so a trace spans both services.
    @pytest.mark.unit
    def test_a_well_formed_inbound_id_is_kept(self) -> None:
        caller_id = "abcdef12-3456-7890-abcd-ef1234567890"

        assert _extract_or_generate_request_id(_request_carrying({"X-Request-ID": caller_id})) == (
            caller_id
        )

    # The header is attacker-controlled. Asserting only "a fresh id came back"
    # would pass even if the payload were concatenated into it, so the assertion is that the
    # supplied text appears nowhere in the result.
    @pytest.mark.unit
    @pytest.mark.parametrize(
        "hostile",
        ["<script>alert(1)</script>", "short", "with spaces inside", "a" * 65],
    )
    def test_an_unusable_inbound_id_is_replaced_not_echoed(self, hostile: str) -> None:
        resolved = _extract_or_generate_request_id(_request_carrying({"X-Request-ID": hostile}))

        assert hostile not in resolved
        assert uuid.UUID(resolved).version == 4

    # Kept out of the parametrised case above: `"" in anything` is always true, so
    # the "not echoed" assertion cannot fail for it and would have been a passing no-op.
    @pytest.mark.unit
    def test_an_empty_header_is_treated_as_absent(self) -> None:
        assert (
            uuid.UUID(
                _extract_or_generate_request_id(_request_carrying({"X-Request-ID": ""}))
            ).version
            == 4
        )

    @pytest.mark.unit
    def test_traceparent_supplies_the_id_when_no_request_id_header(self) -> None:
        resolved = _extract_or_generate_request_id(_request_carrying({"traceparent": TRACEPARENT}))

        assert resolved == TRACEPARENT_TRACE_ID

    # Verify a header that does not match the spec yields a fresh id, not a partial parse.
    @pytest.mark.unit
    def test_a_malformed_traceparent_falls_through(self) -> None:
        resolved = _extract_or_generate_request_id(_request_carrying({"traceparent": "00-zz-01"}))

        assert uuid.UUID(resolved).version == 4

    @pytest.mark.unit
    def test_an_explicit_request_id_outranks_traceparent(self) -> None:
        caller_id = "abcdef12-3456-7890-abcd-ef1234567890"

        resolved = _extract_or_generate_request_id(
            _request_carrying({"X-Request-ID": caller_id, "traceparent": TRACEPARENT})
        )

        assert resolved == caller_id

    @pytest.mark.unit
    def test_no_headers_at_all_yields_a_fresh_uuid(self) -> None:
        assert uuid.UUID(_extract_or_generate_request_id(_request_carrying({}))).version == 4


class TestRequestIdReachesTheResponse:
    # Pin health-check sampling on so the middleware runs its full path in these tests.
    @pytest.fixture(autouse=True)
    def _never_sample_out_health(self) -> Iterator[None]:
        with patch(
            "project.infrastructure.api.middleware.should_sample_health_check",
            return_value=True,
        ):
            yield

    @pytest.mark.unit
    async def test_a_successful_response_carries_a_parseable_id(
        self, async_client: AsyncClient
    ) -> None:
        response = await async_client.get("/health/")

        assert uuid.UUID(response.headers["X-Request-ID"]).version == 4

    # Verify a 404 is still traceable — the path most worth correlating is the broken one.
    @pytest.mark.unit
    async def test_a_failing_response_carries_one_too(self, async_client: AsyncClient) -> None:
        response = await async_client.get("/nonexistent")

        assert response.status_code == 404
        assert uuid.UUID(response.headers["X-Request-ID"]).version == 4

    @pytest.mark.unit
    async def test_two_requests_are_told_apart(self, async_client: AsyncClient) -> None:
        first = await async_client.get("/health/")
        second = await async_client.get("/health/")

        assert first.headers["X-Request-ID"] != second.headers["X-Request-ID"]


# Every span.finish `output` payload recorded for the `http_request` span, in order.
# The response shape lives in span.finish's `output`, not in request.summary —
# `_ResponseObserver.as_span_output` is what feeds `span_ctx.output` in
# project/infrastructure/api/middleware.py.
def _http_request_span_outputs(captured: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        (entry["kwargs"].get("data") or {}).get("output") or {}
        for entry in captured
        if entry["kwargs"].get("event_id") == "span.finish"
        and entry["kwargs"].get("name") == "http_request"
    ]


# response_type/response_size now come from the ASGI messages the pure-ASGI middleware
# forwards, not from inspecting a Response object — see the NOTE on _ResponseObserver in
# project/infrastructure/api/middleware.py for why the previous BaseHTTPMiddleware version of this
# branch never actually matched anything.
class TestResponseShapeIsObservedFromTheRealAsgiMessages:
    # A real StreamingResponse — one that sends more than one `http.response.body` message
    # — is reported as response_type "streaming" with response_size "streaming", not a byte count.
    @pytest.mark.unit
    async def test_streaming_response_still_reports_streaming(
        self,
        fastapi_app: FastAPI,
        async_client: AsyncClient,
        log_capture: list[dict[str, Any]],
    ) -> None:
        async def _chunks() -> Any:
            yield b"chunk-one-"
            yield b"chunk-two"

        async def _stream() -> StreamingResponse:
            return StreamingResponse(_chunks(), media_type="text/plain")

        fastapi_app.add_api_route("/__stream_probe", _stream, methods=["GET"])

        response = await async_client.get("/__stream_probe")

        assert response.status_code == 200
        assert response.text == "chunk-one-chunk-two"
        outputs = _http_request_span_outputs(log_capture)
        assert outputs, "no span.finish was recorded for http_request"
        assert outputs[-1]["response_type"] == "streaming"
        assert outputs[-1]["response_size"] == "streaming"

    # A single-message response is "standard", sized by the bytes actually sent — not the
    # None every request got before this rewrite (see the class NOTE in middleware.py).
    @pytest.mark.unit
    async def test_an_ordinary_response_is_sized_by_its_real_bytes(
        self,
        fastapi_app: FastAPI,
        async_client: AsyncClient,
        log_capture: list[dict[str, Any]],
    ) -> None:
        async def _ordinary() -> dict[str, str]:
            return {"status": "ok"}

        fastapi_app.add_api_route("/__ordinary_probe", _ordinary, methods=["GET"])

        response = await async_client.get("/__ordinary_probe")

        assert response.status_code == 200
        outputs = _http_request_span_outputs(log_capture)
        assert outputs, "no span.finish was recorded for http_request"
        assert outputs[-1]["response_type"] == "standard"
        assert outputs[-1]["response_size"] == len(response.content)


# The `finally: reset_trace_id(...)` in AILoggingMiddleware.__call__ has to run whether the
# downstream app returns or raises — pure ASGI has no `except` clause around the awaited call to
# fall back on the way BaseHTTPMiddleware's Response return value implicitly did.
class TestAnUnhandledExceptionStillUnwindsCleanly:
    # After a crashing request completes, the trace ContextVar is back to its unset
    # default — proving the `finally` ran on the exception path, not only the success path.
    # tests/application/test_critical_event_trace_id.py already proves the
    # exception handler receives a *usable* trace_id restored from request.state; this proves the
    # middleware's own ContextVar was actually reset rather than left dangling, which that test
    # does not check.
    @pytest.mark.unit
    async def test_the_trace_context_var_is_reset_and_the_response_is_a_500(
        self, fastapi_app: FastAPI
    ) -> None:
        async def _boom() -> dict[str, str]:
            raise RuntimeError("kaboom")

        fastapi_app.add_api_route("/__boom_probe", _boom, methods=["GET"])
        transport = ASGITransport(app=fastapi_app, raise_app_exceptions=False)

        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/__boom_probe")

        assert response.status_code == 500
        assert get_trace_id() is None


@pytest.mark.parametrize("sampled", [True, False])
@pytest.mark.parametrize(("size", "status"), [(0, 200), (9, 413)])
async def test_liveness_sampling_only_controls_logging(
    sampled: bool, size: int, status: int
) -> None:
    from project.infrastructure.api.middleware import AILoggingMiddleware

    app = FastAPI()

    @app.get("/health/")
    def live() -> bool:
        return True

    transport = ASGITransport(app=AILoggingMiddleware(app, max_body_bytes=8))
    with patch(
        "project.infrastructure.api.middleware.should_sample_health_check", return_value=sampled
    ):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.request(
                "GET", "/health/", content=b"x" * size, headers={"X-Request-ID": "0123456789abcdef"}
            )
    assert response.status_code == status
    assert response.headers["x-request-id"] == "0123456789abcdef"
