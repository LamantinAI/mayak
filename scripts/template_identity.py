# FILE: scripts/template_identity.py
# SUMMARY: Plan the one-time conversion from Mayak to a product before writing any file.

import json
import re
import tomllib
from pathlib import Path

from scripts.run_all_tests import _parse_env_file

TEMPLATE_REPOSITORY = "https://github.com/LamantinAI/mayak"


def _replace_once(text: str, pattern: str, replacement: str) -> str:
    updated, count = re.subn(pattern, lambda _: replacement, text, flags=re.MULTILINE)
    if count != 1:
        raise ValueError(f"Expected one match for {pattern} in the template")
    return updated


def _env_assignment(text: str, key: str, value: str) -> str:
    pattern = rf"^\s*(?:export +)?{key}\s*=.*$"
    if not re.search(pattern, text, re.MULTILINE):
        return text + f"\n{key}={value}\n"
    return _replace_once(text, pattern, f"{key}={value}")


def project_files(
    root: Path, context: dict, name: str, domain: str, database: str, source_tree: str
) -> dict[str, str]:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug or slug == "mayak":
        raise ValueError("NAME must contain a distinct ASCII package name")
    postgres = database == "postgres"
    enabled = "true" if postgres else "false"
    encoded_name = json.dumps(name, ensure_ascii=False)
    if any(char in name for char in "$\\\"'"):
        raise ValueError("NAME must not contain quotes, dollar signs or backslashes")

    manifest = (root / "pyproject.toml").read_text(encoding="utf-8")
    template_version = tomllib.loads(manifest)["project"]["version"]
    for key, value in {
        "name": f'"{slug}"',
        "version": '"0.1.0"',
        "description": json.dumps(domain, ensure_ascii=False),
    }.items():
        manifest = _replace_once(manifest, rf"^{key} = .*", f"{key} = {value}")

    settings = (root / "project/core/config_settings_core.py").read_text(encoding="utf-8")
    settings = _replace_once(settings, r'default="Mayak",', f"default={encoded_name},")
    settings = _replace_once(
        settings,
        r"^    enabled: bool = Field\(\n        default=True,",
        f"    enabled: bool = Field(\n        default={postgres},",
    )
    context.update(
        project_name=name,
        domain=domain,
        is_template=False,
        database=database,
        template={
            "repository": TEMPLATE_REPOSITORY,
            "version": template_version,
            "source_tree": source_tree,
        },
    )
    context["integrations"]["postgres"]["description"] = (
        "PostgreSQL backs the service and is required for readiness."
        if postgres
        else "This service starts without a relational database."
    )
    context["api_overview"]["notes"] = "Kernel health is available at /health/ and /health/ready."

    readme = (root / "README.md").read_text(encoding="utf-8")
    marker = "## Checking your work"
    tail = readme[readme.index(marker) :]
    run_commands = (
        "make init-project\nmake db-up-worktree\nmake run-local"
        if postgres
        else "make init-project\nmake run-local"
    )
    files = {
        "docs/project_context.json": json.dumps(context, ensure_ascii=False, indent=2) + "\n",
        "pyproject.toml": manifest,
        "project/core/config_settings_core.py": settings,
        "PROJECT.md": f"# {name}\n\n{domain}\n",
        "README.md": f"# {name}\n\n{domain}\n\n## Quick start\n\nRequires Python `3.13` (Python 3.13+).\n\n```sh\n{run_commands}\n```\n\n{tail}",
    }
    for path in (".env.sample", "tests/functional/.env.sample", ".env"):
        target = root / path
        if not target.exists():
            continue
        if path == ".env":
            existing = _parse_env_file(target)
            if existing.get("APP_NAME", "Mayak") not in {"Mayak", name}:
                raise ValueError("Existing .env has a different APP_NAME")
            if existing.get("POSTGRES_ENABLED", "true").lower() not in {"true", enabled}:
                raise ValueError("Existing .env has a conflicting POSTGRES_ENABLED")
        text = _env_assignment(target.read_text(encoding="utf-8"), "APP_NAME", encoded_name)
        files[path] = _env_assignment(text, "POSTGRES_ENABLED", enabled)
    return files
