# FILE: test_contract.py
# SUMMARY: Check consumed query drift, loss of schema and unsupported input without Node.
from unittest import TestCase
from .check import matches
from typing import Any
from .contract import client


class ProjectionTests(TestCase):
    def setUp(self) -> None:
        self.limit: dict[str, Any] = {"type": "integer", "maximum": 20}
        self.param: dict[str, Any] = {"name": "limit", "in": "query", "schema": self.limit}
        self.node: dict[str, Any] = {"type": "object", "properties": {"label": {"type": "string"}}}
        self.op: dict[str, Any] = {
            "parameters": [self.param],
            "responses": {
                "200": {"content": {"application/json": {"schema": self.node}}},
                "204": {},
            },
        }
        self.api = {"paths": {"/items": {"post": self.op}}}
        self.use: dict[str, Any] = {
            "path": "/items",
            "method": "POST",
            "query": ["limit"],
            "responses": {"200": ["label"], "204": None},
        }

    def project(self) -> str:
        return client(self.api, {"items": self.use})

    def test_exact_template(self) -> None:
        template = "/notes.v1/{item-id}"
        self.assertTrue(matches(template, "/notes.v1/34"))
        for path in ["/notesXv1/34", "/notes.v1", "/notes.v1/", "/notes.v1/34/info", "/other/34"]:
            self.assertFalse(matches(template, path))

    def test_query(self) -> None:
        original = self.project()
        self.assertIn('"limit"?: number', original)
        self.assertIn("status: 204, data: null", original)
        self.assertIn("[204].includes(status)", original)
        self.op["parameters"].append(
            {"in": "query", "name": "ignored", "schema": {"type": "string"}}
        )
        self.assertEqual(self.project(), original)
        self.limit["maximum"] = 10
        self.assertNotEqual(self.project(), original)
        self.limit["maximum"] = 20
        self.limit["type"] = "number"
        self.assertNotEqual(self.project(), original)
        self.param["required"] = True
        self.assertIn('"limit": number', self.project())
        del self.use["query"]
        with self.assertRaisesRegex(ValueError, "required query parameter limit"):
            self.project()
        self.use["query"] = ["limit"]
        self.param["required"] = False
        self.param["name"] = "changed"
        with self.assertRaisesRegex(ValueError, "missing query parameter limit"):
            self.project()

    def test_unsupported(self) -> None:
        for key in ["oneOf", "allOf", "prefixItems", "not", "additionalProperties"]:
            with self.subTest(key=key):
                self.node["properties"]["label"] = {key: {}}
                with self.assertRaisesRegex(
                    ValueError, rf"items .*POST /items.*200.label: unsupported {key}"
                ):
                    self.project()
        self.use["body"] = ["file"]
        self.op["requestBody"] = {"content": {"multipart/form-data": {}}}
        with self.assertRaisesRegex(ValueError, "POST /items.*body: expected application/json"):
            self.project()
