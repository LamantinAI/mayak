# SUMMARY: Reproducible, source-only Web archive. Lab and local build products stay outside.
import argparse
import hashlib
import json
import re
from pathlib import Path
from zipfile import ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent


def build(dest: Path, version: str) -> Path:
    if not re.fullmatch(r"0\.1\.(0|[1-9]\d*)", version):
        raise ValueError("This release line only builds 0.1.x")
    dest.mkdir(parents=True, exist_ok=True)
    file = dest / f"mayak-web-{version}.pyz"
    manifest = {"version": version, "backend": ["1.3.9", "1.4.0", "1.5.0"]}
    files = {
        "__main__.py": (ROOT / "install.py").read_bytes(),
        "manifest.json": json.dumps(manifest, sort_keys=True).encode(),
    }
    for name in (ROOT / "payload.files").read_text().splitlines():
        p = ROOT / "payload" / name
        if not p.resolve().is_relative_to(ROOT / "payload") or p.is_symlink():
            raise ValueError(name)
        files[f"payload/{name}"] = p.read_bytes()
    with ZipFile(file, "x") as archive:
        for name, data in sorted(files.items()):
            entry = ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, data)
    checksum = hashlib.sha256(file.read_bytes()).hexdigest()
    file.with_suffix(".pyz.sha256").write_text(f"{checksum}  {file.name}\n")
    print(checksum, file.name)
    return file


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("dest", type=Path)
    parser.add_argument("--version", default="0.1.5")
    args = parser.parse_args()
    build(args.dest, args.version)
