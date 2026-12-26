# FILE: validation_support/dynamic_imports.py
# SUMMARY: Recognise dynamic import calls so the import-boundary validators are not blind to them.
# Both validators that police imports — scripts/validate_architecture.py (the domain
# allowlist) and scripts/validate_dependencies.py (the undeclared-dependency check) — walk the AST
# looking only at ast.Import and ast.ImportFrom. `importlib.import_module("psycopg")` is neither: it
# is an ordinary ast.Call, so one line can lift a forbidden driver into project/domain/ and pull in
# an undeclared distribution with `make quality-gates` fully green — three lines added to
# project/domain/reference_task.py are enough, with both validators reporting "passed". One trick
# disables two gates at once, which is why the detection lives here once rather than in each of
# them.
#
# The names are resolved per FILE rather than per call. Matching on the attribute name alone would
# flag `registry.import_module("psycopg")` on an unrelated object and would miss
# `from importlib import import_module as pull`, because the call no longer spells the name this
# module knows. Reading the file's own import statements first fixes both: a call counts only when
# the name it uses is bound to importlib in that file.

from __future__ import annotations

import ast
from importlib.util import resolve_name

_IMPORT_FUNCTIONS = {"import_module", "__import__"}


def _literal(node: ast.Call, index: int, key: str) -> str:
    arg = (
        node.args[index]
        if len(node.args) > index
        else next((k.value for k in node.keywords if k.arg == key), None)
    )
    return arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else ""


# Return every module this file imports through a call rather than an import statement.
# tree: Parsed module, walked twice — once for bindings, once for calls.
# Returns: Dotted module name and the line of the call that imports it.
# What still escapes, listed so nobody has to rediscover it: a name reached indirectly
# (`getattr(importlib, "import_module")(...)`, a function passed as an argument and called
# elsewhere), a module name that is not a literal, and `exec("import x")`. Each needs data-flow
# analysis rather than a name lookup, and each is a deliberate act rather than the ordinary
# spelling an agent reaches for — which is the line this detector draws.
def dynamic_import_targets(tree: ast.AST) -> list[tuple[str, int]]:
    found: list[tuple[str, int]] = []

    def visit(scope: ast.AST, modules: set[str], functions: set[str]) -> None:
        pending = list(ast.iter_child_nodes(scope))
        nodes = []
        nested = []
        while pending:
            node = pending.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                nested.append(node)
                continue
            nodes.append(node)
            pending.extend(ast.iter_child_nodes(node))
            if isinstance(node, ast.Import):
                modules.update(
                    a.asname or "importlib"
                    for a in node.names
                    if a.name == "importlib" or (not a.asname and a.name.startswith("importlib."))
                )
            if isinstance(node, ast.ImportFrom) and node.module == "importlib":
                functions.update(
                    a.asname or a.name for a in node.names if a.name in _IMPORT_FUNCTIONS
                )
        for call in nodes:
            if not isinstance(call, ast.Call):
                continue
            fn = call.func
            if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                if fn.attr not in _IMPORT_FUNCTIONS or fn.value.id not in modules:
                    continue
            elif not isinstance(fn, ast.Name) or fn.id not in functions:
                continue
            name = _literal(call, 0, "name")
            if name.startswith(".") and (package := _literal(call, 1, "package")):
                try:
                    name = resolve_name(name, package)
                except ImportError:
                    pass
            if name:
                found.append((name, call.lineno))
        for child in nested:
            hidden = (
                set()
                if isinstance(child, ast.ClassDef)
                else {arg.arg for arg in ast.walk(child.args) if isinstance(arg, ast.arg)}
            )
            visit(child, modules - hidden, functions - hidden)

    visit(tree, set(), {"__import__"})
    found.sort(key=lambda item: item[1])
    return found
