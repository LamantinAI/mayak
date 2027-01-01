# SUMMARY: Rehearse a Web patch upgrade from an exact, separate installation commit.
import argparse
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import io

PRIOR = {
    "665ff61c3aae7de901084259da3e62b203eef8de7570e83ea30b04af5802e7fa": "0.1.4",
    "392a01a3e78f546928f810948c2ad3f060d33cd88a539e525454c3c2543259c0": "0.1.2",
    "24dfc6b8069f4ce0eef083961bf7be67c6b1868fec9b4b902f826a52a0433254": "0.1.0",
    "16535f75183862d50ae4028203555ea2ad9a58d54580ebb3df3e26153b80ad9a": "0.1.1",
}


def git(root, *args, data=None):
    return subprocess.run(
        ["git", "-C", root, *args], input=data, stdout=subprocess.PIPE, check=True
    ).stdout


def commit(root, label):
    git(root, "add", "-A")
    git(root, "-c", "user.name=Lab", "-c", "user.email=lab@example.invalid", "commit", "-qm", label)
    return git(root, "write-tree")


STARTER = ("web/index.html", "web/src/App.tsx", "web/tests/start.spec.ts")


def reviewed_files(src, attach, head):
    files = {}
    for name in STARTER:
        entry = git(src, "ls-tree", head, "--", name)
        if not entry.startswith(b"100644 blob ") or not git(
            src, "diff", "--name-only", attach, head, "--", name
        ):
            sys.exit(f"Review manually: {name} was not replaced by a regular file")
        files[name] = git(src, "show", head + ":" + name)
    return files


def apply_delta(path, delta, files):
    if delta:
        git(path, "apply", "--check", "--index", "-", data=delta)
        git(path, "apply", "--index", "-", data=delta)
    for name, content in files.items():
        dest = path / name
        if not dest.is_file() or dest.is_symlink() or dest.resolve() != dest:
            sys.exit(f"Unexpected starter path: {name}")
        dest.write_bytes(content)
        git(path, "add", "--", name)
        if git(path, "show", ":" + name) != content:
            sys.exit(f"Review changed bytes after staging {name}")


def main():
    parser = argparse.ArgumentParser(
        description="Trusted, clean local source. Creates only disposable copies."
    )
    for name in ("source", "core", "old", "new", "dest"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--attach", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument(
        "--keep-product-starter",
        action="store_true",
        help="After review, retain product versions of index.html, App.tsx and start.spec.ts",
    )
    args = parser.parse_args()
    if any(
        k in os.environ for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    ):
        sys.exit("Run outside Git hooks")
    src = args.source.resolve(strict=True)
    dst = args.dest.resolve()
    if (
        dst.resolve().is_relative_to(src)
        or git(src, "rev-parse", "--show-prefix").strip()
        or git(src, "status", "--porcelain")
    ):
        sys.exit("Choose a clean source root and a new destination outside it")
    attach = (
        git(src, "rev-parse", "--verify", "--end-of-options", args.attach + "^{commit}")
        .decode()
        .strip()
    )
    head = git(src, "rev-parse", "HEAD").decode().strip()
    git(src, "merge-base", "--is-ancestor", attach, head)
    if git(src, "diff", "--name-only", attach, head, "--", ".mayak-web.json"):
        sys.exit("Receipt changed after attachment")
    base = attach + "^"
    archive = git(src, "archive", base)
    diff = ("diff", "--binary", "--no-ext-diff", "--no-renames", attach, head)
    delta = git(src, *diff)
    files = reviewed_files(src, attach, head) if args.keep_product_starter else {}
    updated = git(src, *diff, "--", ".", *(":(exclude)" + n for n in files)) if files else delta
    old_digest = hashlib.sha256(args.old.read_bytes()).hexdigest()
    prior = PRIOR.get(old_digest)
    if prior is None:
        sys.exit("Unknown old archive. Check the original installation.")
    dst.mkdir(mode=0o700)
    for version, pyz, sha in [(prior, args.old, old_digest), ("0.1.5", args.new, args.sha256)]:
        path = dst / version
        path.mkdir()
        with tarfile.open(fileobj=io.BytesIO(archive)) as baseline:
            baseline.extractall(path, filter="data")
        git(path, "init", "-q")
        if commit(path, "Product baseline") != git(src, "rev-parse", base + "^{tree}"):
            sys.exit("Export differs from baseline")
        subprocess.run(
            [
                "sh",
                args.core / "scripts/add_web.sh",
                "--project",
                path,
                "--archive",
                pyz,
                "--sha256",
                sha,
                "--version",
                version,
            ],
            check=True,
        )
        tree = commit(path, "Attach Web " + version)
        if version == prior and tree != git(src, "rev-parse", attach + "^{tree}"):
            sys.exit("Not the exact original attachment. Review the baseline first.")
        try:
            if version == prior:
                apply_delta(path, delta, {})
            else:
                apply_delta(path, updated, files)
        except subprocess.CalledProcessError:
            sys.exit(
                "Application changes conflict. Compare the clean copies and review the diff. "
                "Use --keep-product-starter only for a complete replacement of all three starter files."
            )
        if version == prior and git(path, "write-tree") != git(src, "rev-parse", head + "^{tree}"):
            sys.exit("Application delta did not reconstruct the source")
        print(
            version,
            tree.decode().strip(),
            "with staged app",
            git(path, "write-tree").decode().strip(),
        )
    print("Inspect both staged diffs. Migrate tests and consumed API before verification.")


if __name__ == "__main__":
    main()
