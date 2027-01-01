# FILE: contract.py
# SUMMARY: Project only the JSON operations and parameters consumed by the browser.
import hashlib
import json
import re
from typing import Any

Node = dict[str, Any]
SCALARS = {"integer": "number", "number": "number", "string": "string", "boolean": "boolean"}
LIMITS = "type format pattern minLength maxLength minimum maximum exclusiveMinimum exclusiveMaximum minItems maxItems uniqueItems multipleOf".split()


def names(value: Any) -> list[str]:
    if (
        not isinstance(value, list)
        or not all(isinstance(k, str) and k for k in value)
        or len(value) != len(set(value))
    ):
        raise ValueError("expected a list of unique field names")
    return value


class Projection:
    def __init__(self, schema: Node):
        self.schema = schema
        self.constraints: list[tuple[str, str]] = []

    def shape(
        self,
        node: Node,
        fields: list[str],
        where: str,
        *,
        writing: bool = False,
        param: str = "",
        refs: tuple[str, ...] = (),
    ) -> str:
        def child(value: Node, keys: list[str], at: str, kind: str = param) -> str:
            return self.shape(value, keys, at, writing=writing, param=kind, refs=refs)

        if "$ref" in node:
            ref = node["$ref"]
            prefix = "#/components/schemas/"
            if (
                not ref.startswith(prefix)
                or ref in refs
                or set(node) - {"$ref", "title", "description", "default", "examples"}
            ):
                raise ValueError(f"{where}: unsupported external, recursive or composite reference")
            refs = (*refs, ref)
            try:
                target = self.schema["components"]["schemas"][ref[len(prefix) :]]
            except KeyError:
                raise ValueError(f"{where}: missing referenced schema") from None
            return child(target, fields, where)
        for key in (
            "oneOf",
            "allOf",
            "not",
            "discriminator",
            "prefixItems",
            "nullable",
            "patternProperties",
            "contains",
            "if",
            "unevaluatedProperties",
        ):
            if key in node:
                raise ValueError(f"{where}: unsupported {key}")
        if node.get("additionalProperties", False) is not False:
            raise ValueError(f"{where}: unsupported additionalProperties dictionary")
        values = {key: node[key] for key in LIMITS + ["const", "enum"] if key in node}
        if "enum" in values:
            values["enum"] = sorted(map(json.dumps, values["enum"]))
        fingerprint = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:16]
        self.constraints.append((where, fingerprint))
        if "anyOf" in node:
            if param not in ("", "query"):
                raise ValueError(f"{where}: unsupported nullable parameter")
            options = node["anyOf"]
            if (
                len(options) != 2
                or sum(x.get("type") == "null" for x in options) != 1
                or "type" in node
            ):
                raise ValueError(f"{where}: only nullable anyOf supported")
            projected = child(next(x for x in options if x.get("type") != "null"), fields, where)
            return projected if param == "query" else projected + " | null"
        kind = node.get("type")
        if kind in ("array", "object") and ("enum" in node or "const" in node):
            raise ValueError(f"{where}: unsupported structured enum or const")
        if kind == "array" and param in ("", "query"):
            if not node.get("items"):
                raise ValueError(f"{where}: expected typed array items")
            return (
                "Array<" + child(node["items"], fields, where + "[]", "item" if param else "") + ">"
            )
        if kind == "object" and not param:
            selected: dict[str, list[str]] = {}
            for field in fields:
                name, _, tail = field.partition(".")
                sub = selected.setdefault(name, [])
                if tail:
                    sub.append(tail)
            if not selected:
                raise ValueError(f"{where}: select explicit object fields")
            required = set(node.get("required", []))
            if writing and required - selected.keys():
                raise ValueError(
                    f"{where}: unprovided required request fields: {sorted(required - selected.keys())}"
                )
            parts = []
            for name, sub in sorted(selected.items()):
                if name not in node.get("properties", {}):
                    raise ValueError(f"{where}.{name}: missing field")
                value = child(node["properties"][name], sub, f"{where}.{name}")
                parts.append(json.dumps(name) + ("" if name in required else "?") + ": " + value)
            return "{ " + ", ".join(parts) + " }"
        if fields or kind not in SCALARS:
            raise ValueError(f"{where}: unsupported type or field selection")
        if "enum" in node:
            return " | ".join(sorted(map(json.dumps, node["enum"])))
        if "const" in node:
            return json.dumps(node["const"])
        return SCALARS[kind]

    def content(self, message: Node, fields: Any, where: str) -> str:
        model = message.get("content", {}).get("application/json", {}).get("schema")
        if not model:
            raise ValueError(f"{where}: expected application/json schema")
        return self.shape(model, names(fields), where, writing=where == "body")

    def operation(self, name: str, use: Node) -> list[str]:
        method, path = use["method"], use["path"]
        if (
            not re.fullmatch(r"[a-zA-Z]\w*", name)
            or name in {"ApiHttpError", "fetch", "URLSearchParams", "String", "encodeURIComponent"}
            or not use["responses"]
        ):
            raise ValueError("invalid operation name or empty responses")
        if set(use) - {"path", "method", "query", "body", "responses"} or method not in {
            "GET",
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
        }:
            raise ValueError("unsupported operation keys or method")
        route = self.schema["paths"][path]
        op = route[method.lower()]
        if op.get("security", self.schema.get("security")):
            raise ValueError("unsupported security requirements")
        declared = sorted(names(use.get("query", [])))
        query = set(declared)
        parameters = {
            (p["in"], p["name"]): p for p in route.get("parameters", []) + op.get("parameters", [])
        }
        slots = set(re.findall(r"\{([a-zA-Z0-9_-]+)\}", path))
        if (
            not path.startswith("/")
            or re.search(r"[{}?#]", re.sub(r"\{[\w-]+\}", "", path))
            or any(slot in ("", ".", "..") for slot in path.split("/")[1:-1])
            or slots != {k for loc, k in parameters if loc == "path"}
        ):
            raise ValueError("path placeholders disagree with parameters")
        args, fields, filters = [], [], []
        required = False
        for (loc, key), p in sorted(parameters.items()):
            if loc != "path" and not (loc == "query" and key in query):
                if p.get("required"):
                    raise ValueError(f"unprovided required {loc} parameter {key}")
                continue
            if (
                p.get("style", "simple" if loc == "path" else "form")
                != ("simple" if loc == "path" else "form")
                or p.get("allowReserved")
                or (loc == "query" and not p.get("explode", True))
            ):
                raise ValueError(f"{loc}.{key}: unsupported serialization")
            value = self.shape(p.get("schema", {}), [], f"{loc}.{key}", param=loc)
            if loc == "path":
                fields.append(json.dumps(key) + ": " + value)
            else:
                query.remove(key)
                required |= bool(p.get("required"))
                filters.append(json.dumps(key) + (": " if p.get("required") else "?: ") + value)
        if query:
            raise ValueError("missing query parameter " + sorted(query)[0])
        url = json.dumps("/api" + path)
        if fields:
            args.append("params: { " + ", ".join(fields) + " }")
            url += r".replace(/\{([\w-]+)\}/g, (_, key: keyof typeof params) => {"
            url += ' const part = String(params[key]); if (!part || part === "." || part === ".." || part.includes("/")) throw new Error("Invalid path segment"); return encodeURIComponent(part) })'
        output = []
        init = "method: " + json.dumps(method)
        if "body" in use:
            if method == "GET":
                raise ValueError("GET body unsupported")
            body = self.content(op.get("requestBody", {}), use["body"], "body")
            output.append(f"export type {name}Body = {body}")
            args.append(f"body: {name}Body")
            init += ', headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)'
        elif op.get("requestBody", {}).get("required"):
            raise ValueError("required body missing")
        if filters:
            args.append("query: { " + ", ".join(filters) + " }" + ("" if required else " = {}"))
        variants, empty = [], []
        for status, keys in sorted(use["responses"].items()):
            if not re.fullmatch("[2-5][0-9]{2}", status) or status not in op["responses"]:
                raise ValueError(f"missing or invalid status {status}")
            if keys is None:
                data = "null"
                empty.append(int(status))
            elif status in ("204", "205"):
                raise ValueError(f"status {status} requires null")
            else:
                data = self.content(op["responses"][status], keys, "status " + status)
            variants.append(f"{{ status: {status}, data: {data} }}")
        result = " | ".join(variants)
        output.append(f"export type {name}Result = ({result}) & {{ requestId: string }}")
        output.append(f"export async function {name}({', '.join(args)}): Promise<{name}Result> {{")
        if filters:
            output.extend(
                [
                    "  const search = new URLSearchParams()",
                    f"  for (const key of {json.dumps(declared)} as const) {{",
                    "    const value = query[key]",
                    "    if (value === undefined) continue",
                    "    for (const item of Array.isArray(value) ? value : [value]) search.append(key, String(item))",
                    "  }",
                ]
            )
            url += ' + (search.size ? "?" + search : "")'
        output.extend(
            [
                f"  const response = await fetch({url}, {{ {init} }})",
                '  const requestId = response.headers.get("X-Request-ID") ?? ""',
                "  const status = response.status",
                f"  if (!{json.dumps(sorted(map(int, use['responses'])))}.includes(status))",
                "    throw new ApiHttpError(status, requestId)",
                f"  if ({json.dumps(empty)}.includes(status)) return {{ status, requestId, data: null }} as {name}Result"
                if empty
                else "",
                "  try {",
                f"    return {{ status, requestId, data: await response.json() }} as {name}Result",
                '  } catch { throw new ApiHttpError(status, requestId, "Invalid JSON") }',
                "}",
            ]
        )
        return output


def client(schema: Node, uses: Node) -> str:
    projection = Projection(schema)
    output = [
        "// Generated by python -m web.check generate. Edit operations.json instead.",
        "export class ApiHttpError extends Error {",
        "  readonly status: number",
        "  readonly requestId: string",
        '  constructor(status: number, requestId: string, reason = "") {',
        '    super([`HTTP ${status}`, requestId, reason].filter(Boolean).join(" · "))',
        "    this.status = status",
        "    this.requestId = requestId",
        "  }",
        "}",
    ]
    if not isinstance(uses, dict):
        raise ValueError("expected an operation map")
    for name, use in sorted(uses.items()):
        if not isinstance(use, dict) or not isinstance(use.get("responses"), dict):
            raise ValueError(f"{name}: expected operation with response map")
        context = f"{name} ({use.get('method')} {use.get('path')})"
        try:
            projection.constraints.clear()
            lines = projection.operation(name, use)
            output.extend(
                f"// API {context} {field} {digest}" for field, digest in projection.constraints
            )
            output.extend(lines)
        except KeyError as e:
            raise ValueError(f"{context}: missing {e.args[0]}") from None
        except ValueError as e:
            raise ValueError(f"{context}: {e}") from None
        except (TypeError, AttributeError):
            raise ValueError(f"{context}: invalid schema or declaration") from None
    return "\n".join(output + [""])
