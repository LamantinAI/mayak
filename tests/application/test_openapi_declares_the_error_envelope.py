# FILE: tests/application/test_openapi_declares_the_error_envelope.py
# SUMMARY: A 422 on the wire is the body the OpenAPI schema declares for it.

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, create_model

from project.infrastructure.api.exception_handlers import (
    ErrorEnvelope as KernelErrorEnvelope,
    setup_exception_handlers,
)


class _OwnReason(BaseModel):
    reason: str


# A value against an OpenAPI schema, as far as these schemas go: objects with no key beyond their
# properties, arrays, strings, integers, anything, $ref and anyOf.
def _conforms(value: Any, schema: dict[str, Any], components: dict[str, Any]) -> bool:
    if "$ref" in schema:
        return _conforms(value, components[schema["$ref"].rsplit("/", 1)[-1]], components)
    if "anyOf" in schema:
        return any(_conforms(value, option, components) for option in schema["anyOf"])
    kind = schema.get("type")
    if kind == "object":
        fields = schema.get("properties", {})
        return (
            isinstance(value, dict)
            and set(schema.get("required", [])) <= value.keys() <= fields.keys()
            and all(_conforms(item, fields[key], components) for key, item in value.items())
        )
    if kind == "array":
        items = schema.get("items", {})
        return isinstance(value, list) and all(_conforms(item, items, components) for item in value)
    return kind is None or isinstance(
        value, {"string": str, "integer": int, "null": type(None)}[kind]
    )


# FastAPI declared every 422 as its own `{"detail": [...]}` while the handler answers
# `{"error": {...}}`: a client generated from the schema parsed a body it never received
# (GPT-6 Astra, 2026-09-27). The body is checked against what the schema declares, and a 422 a
# route declared itself keeps its own schema.
async def test_a_real_422_is_the_body_the_schema_declares(
    fastapi_app: FastAPI, async_client: AsyncClient
) -> None:
    @fastapi_app.get("/__probe_422")
    async def _probe(count: int) -> dict[str, int]:
        return {"count": count}

    @fastapi_app.get("/__probe_own_422", responses={422: {"model": _OwnReason}})
    async def _own(count: int) -> dict[str, int]:
        return {"count": count}

    response = await async_client.get("/__probe_422", params={"count": "many"})

    schema = fastapi_app.openapi()
    paths, components = schema["paths"], schema["components"]["schemas"]
    declared = paths["/__probe_422"]["get"]["responses"]["422"]["content"]["application/json"]
    own = paths["/__probe_own_422"]["get"]["responses"]["422"]["content"]["application/json"]
    assert response.status_code == 422
    assert _conforms(response.json(), declared["schema"], components), declared
    assert own["schema"] == {"$ref": "#/components/schemas/_OwnReason"}


def _assert_all_local_refs_resolve(document: dict[str, Any]) -> None:
    components = document.get("components", {}).get("schemas", {})
    visited: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
                name = ref.removeprefix("#/components/schemas/")
                assert name in components, f"dangling $ref: {ref}"
                if name not in visited:
                    visited.add(name)
                    walk(components[name])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(document)


def _make_collision_model(class_name: str) -> type[BaseModel]:
    return create_model(class_name, code=(str, ...), ok=(bool, ...))


@pytest.mark.unit
@pytest.mark.parametrize(
    "model_name",
    ["ProductResult", "ErrorEnvelope", "ErrorEnvelopeBody", "ErrorEnvelopeDetail"],
)
async def test_user_models_with_colliding_names_stay_intact_on_200_and_422(
    model_name: str,
) -> None:
    Model = _make_collision_model(model_name)

    class _Body(BaseModel):
        count: int

    app = FastAPI()

    @app.post("/items/{item_id}", response_model=Model)
    async def _create(item_id: int, limit: int, body: _Body) -> Any:
        return Model(code=f"{item_id}:{limit}:{body.count}", ok=True)

    before = app.openapi()["components"]["schemas"][model_name]
    app.openapi_schema = None
    setup_exception_handlers(app)
    after_doc = app.openapi()
    components = after_doc["components"]["schemas"]

    assert components[model_name] == before
    _assert_all_local_refs_resolve(after_doc)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        ok_resp = await client.post("/items/7", params={"limit": 3}, json={"count": 2})
        bad_path = await client.post("/items/nope", params={"limit": 3}, json={"count": 2})
        bad_query = await client.post("/items/7", params={"limit": "bad"}, json={"count": 2})
        bad_body = await client.post("/items/7", params={"limit": 3}, json={"count": "bad"})

    assert ok_resp.status_code == 200
    assert ok_resp.json() == {"code": "7:3:2", "ok": True}
    resp_200_schema = after_doc["paths"]["/items/{item_id}"]["post"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert resp_200_schema == {"$ref": f"#/components/schemas/{model_name}"}
    assert set(components[model_name]["required"]) == {"code", "ok"}

    resp_422_schema = after_doc["paths"]["/items/{item_id}"]["post"]["responses"]["422"]["content"][
        "application/json"
    ]["schema"]
    for bad in (bad_path, bad_query, bad_body):
        assert bad.status_code == 422
        assert _conforms(bad.json(), resp_422_schema, components)


@pytest.mark.unit
def test_multiple_collisions_taken_fallback_recursive_schema_and_regeneration() -> None:
    UserEnv = _make_collision_model("ErrorEnvelope")
    UserBody = _make_collision_model("ErrorEnvelopeBody")
    UserDetail = _make_collision_model("ErrorEnvelopeDetail")
    UserFallback = _make_collision_model("MayakErrorEnvelope")

    class _RecursiveNode(BaseModel):
        label: str
        child: "_RecursiveNode | None" = None

    _RecursiveNode.model_rebuild()

    def _build() -> FastAPI:
        app = FastAPI()

        @app.get("/all")
        async def _all(
            q: int,
        ) -> tuple[UserEnv, UserBody, UserDetail, UserFallback, _RecursiveNode]:  # type: ignore[valid-type]
            raise AssertionError("not called")

        @app.get(
            "/custom-422",
            responses={422: {"model": _OwnReason, "description": "Custom domain rejection"}},
        )
        async def _custom(q: int) -> dict[str, int]:
            return {"q": q}

        setup_exception_handlers(app)
        return app

    app1 = _build()
    doc1 = app1.openapi()
    _assert_all_local_refs_resolve(doc1)
    schemas = doc1["components"]["schemas"]
    for name in ("ErrorEnvelope", "ErrorEnvelopeBody", "ErrorEnvelopeDetail", "MayakErrorEnvelope"):
        assert set(schemas[name]["required"]) == {"code", "ok"}
    ref_422 = doc1["paths"]["/all"]["get"]["responses"]["422"]["content"]["application/json"][
        "schema"
    ]["$ref"]
    assert ref_422 == "#/components/schemas/MayakErrorEnvelope_2"
    custom_422 = doc1["paths"]["/custom-422"]["get"]["responses"]["422"]
    assert custom_422["description"] == "Custom domain rejection"
    assert custom_422["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/_OwnReason"
    }

    # Cache clear + second app in same interpreter produce identical document, no suffix drift.
    app1.openapi_schema = None
    assert app1.openapi() == doc1
    assert _build().openapi() == doc1


@pytest.mark.unit
def test_identical_kernel_schema_is_reused_without_duplicates() -> None:
    app = FastAPI()

    @app.get("/mirror", response_model=KernelErrorEnvelope)
    async def _mirror(q: int) -> KernelErrorEnvelope:
        raise AssertionError("not called")

    setup_exception_handlers(app)
    doc = app.openapi()
    schemas = doc["components"]["schemas"]

    assert "ErrorEnvelope" in schemas
    assert not any(name.startswith("MayakErrorEnvelope") for name in schemas)
    assert doc["paths"]["/mirror"]["get"]["responses"]["422"]["content"]["application/json"][
        "schema"
    ] == {"$ref": "#/components/schemas/ErrorEnvelope"}


def test_explicit_validation_model_owns_its_name() -> None:
    own = create_model("HTTPValidationError", code=(str, ...))
    app = FastAPI()
    setup_exception_handlers(app)

    @app.get("/slot", responses={422: {"model": own}})
    def slot() -> int:
        return 1

    response = app.openapi()["paths"]["/slot"]["get"]["responses"]["422"]
    assert response["content"]["application/json"]["schema"]["$ref"].endswith(
        "/HTTPValidationError"
    )
