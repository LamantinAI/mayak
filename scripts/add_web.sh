#!/bin/sh
# Stage a private snapshot. Only the exact approved archive may run.
set -eu
fail() { printf '%s\n' "$1" >&2; exit 2; }
project= archive= sha= version=
while [ "$#" -ge 2 ]; do
    case "$1" in
        --project) project=$2 ;;
        --archive) archive=$2 ;;
        --sha256) sha=$2 ;;
        --version) version=$2 ;;
        *) fail "Unknown option: $1" ;;
    esac
    shift 2
done
[ "$#" -eq 0 ] && [ -n "$project" ] && [ -n "$version" ] && [ -n "$sha" ] ||
    fail "Supply --project, --archive, --sha256 and --version"
[ -f "$archive" ] && [ ! -L "$archive" ] || fail "Supply a local regular WEB_ARCHIVE"
original=$(umask)
umask 077
stage=$(mktemp -d "${TMPDIR:-/tmp}/mayak-web.XXXXXXXX")
bundle="$stage/web.pyz"
trap 'rm -f "$bundle"; rmdir "$stage"' EXIT
trap 'exit 1' HUP INT TERM
cat < "$archive" > "$bundle"
if command -v sha256sum >/dev/null 2>&1; then
    result=$(sha256sum < "$bundle")
else
    result=$(shasum -a 256 < "$bundle")
fi
[ "${result%% *}" = "$sha" ] || fail "WEB_SHA256 mismatch"
python=${MAYAK_PYTHON:-python3}
actual=$("$python" -I -c 'import json,sys,zipfile
with zipfile.ZipFile(sys.argv[1]) as z:
    print(json.loads(z.read("manifest.json"))["version"])' "$bundle")
[ "$actual" = "$version" ] || fail "WEB_VERSION mismatch"
umask "$original"
"$python" -I "$bundle" "$project" "$sha"
