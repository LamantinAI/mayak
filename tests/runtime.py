# SUMMARY: Execute generated client functions, including empty responses, against HTTP.
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from payload.web.contract import client

path = "/items/{item-id}"
query = {
    "active": "boolean",
    "limit": "integer",
    "q": "string",
    "tag": "array",
    "optional": "string",
}
params = [
    dict(
        name=k,
        schema={"type": t, "items": {"type": "string"}} if t == "array" else {"type": t},
        **{"in": "query"},
    )
    for k, t in query.items()
]
params.append({"in": "path", "name": "item-id", "schema": {"type": "integer"}, "required": True})
record = {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}
statuses = ["204", "205", "404", "422"]
schema = {
    "paths": {
        path: {
            "get": {
                "parameters": params,
                "responses": {"200": {"content": {"application/json": {"schema": record}}}},
            }
        },
        "/items": {"delete": {"responses": {s: {} for s in statuses}}},
    }
}
uses = {
    "list": {"method": "GET", "path": path, "query": list(query), "responses": {"200": ["id"]}},
    "remove": {"method": "DELETE", "path": "/items", "responses": dict.fromkeys(statuses)},
}
with tempfile.TemporaryDirectory() as d:
    p = Path(d) / "client.mts"
    p.write_text(client(schema, uses))
    subprocess.run(
        ["node", "--experimental-strip-types", Path(__file__).with_name("client.mjs"), p],
        check=True,
    )
