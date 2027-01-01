# SUMMARY: Attach files only to a bootstrapped product, retaining a separate release receipt.
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile

MARK = ".mayak-web.json"
SKILL = ".agents/skills/mayak-web"
LINK = ".claude/skills/mayak-web"
WORKFLOW = ".github/workflows/mayak-web.yml"
CONTEXT = "docs/project_context.json"
TARGETS = """
# Mayak Web
.PHONY: web-dev verify-web web-guard
web-dev: ## Web | Start the local client
	$(UV) run python -m web.check dev

ci-local: verify-web
verify-web: web-guard
web-guard:
	$(UV) run python -m web.check guard

verify-web: ## Web | Check API use, types, bundle and browser
	$(UV) run python -m web.check full
"""
LEGACY = """
.PHONY: web-auto
verify: web-auto
web-auto:
	$(UV) run python -m web.check auto
"""


def require(ok, message):
    if not ok:
        raise ValueError(message)


def guard(path):
    for parent in (*reversed(path.parents), path):
        require(not parent.is_symlink(), f"symlink: {parent}")
        if parent != path:
            require(parent.is_dir() or not parent.exists(), f"not a directory: {parent}")
    return path


def git(*args):
    return subprocess.check_output(["git", *args], stderr=subprocess.DEVNULL).decode().strip()


def plan(metadata, digest, entries):
    for name in [CONTEXT, "Makefile", "README.md", ".dockerignore", "scripts/verify_change.py"]:
        require(guard(Path(name)).is_file(), f"missing {name}")
    context = json.loads(Path(CONTEXT).read_bytes())
    version = context.get("template", {}).get("version")
    require(
        context.get("is_template") is False
        and not Path("scripts/extract_reference_vertical.py").exists(),
        f"finish product bootstrap first ({CONTEXT})",
    )
    require(
        context.get("template", {}).get("repository") == "https://github.com/LamantinAI/mayak"
        and version in metadata["backend"],
        f"unsupported Backend provenance {version!r} in {CONTEXT}",
    )
    expected = {"backend": version, "version": metadata["version"], "sha256": digest}
    if guard(Path(MARK)).exists():
        recovery = (
            f"{MARK}: incomplete or different release. Preserve local edits, inspect git status "
            "and compare with a clean installation. Restore only identified installation changes "
            "before retrying. Do not remove the receipt alone."
        )
        try:
            receipt = json.loads(Path(MARK).read_bytes())
        except ValueError:
            raise ValueError(recovery) from None
        require(receipt == expected, recovery)
        for name in [
            "web/package.json",
            "web/package-lock.json",
            "web/check.py",
            WORKFLOW,
            f"{SKILL}/SKILL.md",
        ]:
            require(guard(Path(name)).is_file(), f"missing {name}")
        require(
            guard(Path(LINK).parent)
            and Path(LINK).is_symlink()
            and os.readlink(LINK) == "../../" + SKILL,
            f"invalid {LINK}",
        )
        require(TARGETS in Path("Makefile").read_text(), "check Web targets in Makefile")
        print("Already attached. Local changes kept.")
        return None

    require(git("rev-parse", "--show-prefix") == "", "choose the Git product root")
    for name in [MARK, "web", SKILL, LINK, WORKFLOW]:
        require(
            not guard(Path(name)).exists() and not git("ls-files", "--", name),
            f"conflicting path: {name}",
        )
        require(Path(name).parent.is_dir(), f"missing {Path(name).parent}")
    ignored = subprocess.run(
        ["git", "check-ignore", "--no-index", "--", MARK, LINK, *entries],
        stdout=subprocess.PIPE,
        text=True,
    )
    require(ignored.returncode == 1, f"cannot track installation: {ignored.stdout.strip()}")
    for name in entries:
        require(
            (name.startswith(("web/", SKILL + "/")) or name == WORKFLOW)
            and ".." not in name.split("/")
            and "\\" not in name,
            f"unsafe member {name}",
        )
    make = Path("Makefile").read_text()
    require(
        not re.search(r"(?m)^[^#\n:]*(?:\bweb-dev|\bverify-web|\bweb-auto|\bweb-guard)\s*:", make),
        "conflicting Web targets in Makefile",
    )
    require("python -m scripts.verify_change" in make, "unsupported verify in Makefile")
    legacy = "_verify_web(paths," not in Path("scripts/verify_change.py").read_text()
    changes = {"Makefile": (TARGETS + (LEGACY if legacy else "")).encode()}
    if "`mayak-web`" not in Path("README.md").read_text():
        changes["README.md"] = (
            b"\n## Browser interface\n\nFor UI changes, use the `mayak-web` project skill "
            b"and follow [client setup and verification](web/README.md).\n"
        )
    if not Path(".dockerignore").read_text().rstrip().endswith("web/\n.mayak-web.json"):
        changes[".dockerignore"] = b"\nweb/\n.mayak-web.json\n"
    for name in [*changes, CONTEXT, "scripts/verify_change.py"]:
        require(not git("status", "--porcelain", "--", name), f"commit or preserve edits: {name}")
    return expected, changes


def replace(path, data):
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(data)
        os.chmod(temp.name, path.stat().st_mode & 0o777)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def apply(expected, changes, files):
    # A raising handler could interrupt mkdir/open before we record ownership.
    # Request cancellation instead. Rollback itself must also be uninterrupted.
    cancelled = False

    def cancel(*_):
        nonlocal cancelled
        cancelled = True

    def checkpoint():
        if cancelled:
            raise KeyboardInterrupt

    created, replaced = [], {}
    marker = Path(MARK)
    handlers = {sig: signal.signal(sig, cancel) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        with marker.open("xb") as stream:
            created.append(marker)
            stream.write(b'{"state":"installing"}\n')
        for name, data in files.items():
            checkpoint()
            path = guard(Path(name))
            for parent in reversed(path.parents):
                if not parent.exists():
                    parent.mkdir()
                    created.append(parent)
                    checkpoint()
            with path.open("xb") as stream:
                created.append(path)
                stream.write(data)
        checkpoint()
        guard(Path(LINK)).symlink_to("../../" + SKILL)
        created.append(Path(LINK))
        for name, addition in changes.items():
            checkpoint()
            path = guard(Path(name))
            original = path.read_bytes()
            replaced[path] = original
            replace(path, original + addition)
        checkpoint()
        replace(marker, (json.dumps(expected, indent=2) + "\n").encode())
        checkpoint()
    except BaseException:
        for path, data in replaced.items():
            replace(path, data)
        for path in reversed(created):
            if path.is_symlink() or path.is_file():
                path.unlink()
            else:
                path.rmdir()
        raise
    finally:
        for sig, previous in handlers.items():
            signal.signal(sig, previous)


def main(bundle, project, digest):
    require(hashlib.sha256(bundle.read_bytes()).hexdigest() == digest, "archive changed")
    location = Path(project).absolute()
    require(not location.is_symlink(), "symlink: project root")
    root = location.resolve(strict=True)
    os.chdir(root)
    with ZipFile(bundle) as archive:
        files = {
            name[8:]: archive.read(name)
            for name in archive.namelist()
            if name.startswith("payload/")
        }
        result = plan(json.loads(archive.read("manifest.json")), digest, files)
    if result:
        apply(*result, files)
        print("Web attached. Review git status, web/README.md and .mayak-web.json.")


if __name__ == "__main__":
    try:
        main(Path(sys.argv[0]).resolve(), *sys.argv[1:])
    except PermissionError as exc:
        sys.exit(
            f"add-web stopped: {exc}. Report the denied path. Have an authorized installer "
            "review git status and run this same command. Do not relocate the skill."
        )
    except (ValueError, OSError, subprocess.CalledProcessError, KeyboardInterrupt) as exc:
        sys.exit(f"add-web stopped: {str(exc) or 'interrupted'}")
