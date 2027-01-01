# Optional browser interface

Leave API-only projects alone. For a new screen, website or UI fix, check the project first.
If `.mayak-web.json` exists, open the project skill `mayak-web` and the client's README.
Reuse the existing client. Stop and investigate if either is missing. For an unrelated
frontend, preserve the owner's stack.

## Attach once

Finish bootstrap in a product repository. Check `docs/project_context.json` for the
original Mayak Backend 1.5.0, 1.4.0 or 1.3.9 provenance and review a clean baseline commit. No download is
automatic. Obtain a local Mayak Web archive **and a trusted SHA-256 separately** from the
builder. A checksum supplied by an untrusted archive distributor authenticates nothing.
Set ARCHIVE to its absolute path and SHA to the approved 64 lowercase hex characters.
Use a trusted checkout for the launcher. No published archive is assumed.

```sh
make add-web WEB_ARCHIVE="$ARCHIVE" WEB_SHA256="$SHA" WEB_VERSION=0.1.5
```

For an existing bootstrapped 1.4.0 or 1.3.9 service without this target, set CORE to the trusted
template checkout containing this recipe and PRODUCT to the service root. Use the same
verified release without replacing the service template.

```sh
sh "$CORE/scripts/add_web.sh" --project "$PRODUCT" \
  --archive "$ARCHIVE" --sha256 "$SHA" --version 0.1.5
```

### If the sandbox denies writing the project skill or Git index

Stop installation and report the denied path and current Git status. Keep the existing
protections. Do not copy files by hand, relocate the skill, edit the verifier or change
permissions. The installation administrator can inspect any unfinished changes and run
the same documented command in an authorized working copy with the trusted inputs.
After a hard interruption preserve local edits, compare the affected paths with the
baseline and a clean installation, and restore only known installation changes before
retrying. Never discard unknown files. A matching receipt alone cannot establish integrity.

### Check the attachment

Review all changed and new files, including hidden skills, their relative Claude link,
workflow, Make targets and provenance. Run `uv run python scripts/validate_repository_metadata.py`.
Have the authorized installer stage the attachment, check the staged diff and commit
it separately. Stage the relative skill link before running diff coverage. Untracked
directory links can confuse diff-cover. Confirm the receipt against the approved release,
open the installed skill through both paths and run the checks below before continuing. If interrupted, inspect the reported paths against
the clean baseline and restore only installation changes. Never clean the whole service.
Retrying an intact installation keeps local edits. To detach, preserve later work first,
revert the attachment commit with Git, then exercise the original API against the same DB.
Do not reset data. Move the remaining untracked web directory intact to a new private sibling before reinstalling, including local drafts and test output. Verify the index, clean status and service data. For updates, compare clean installations in disposable copies and
port reviewed changes explicitly. Backend, Web origin and product release have separate versions.

## Use it

Open `.agents/skills/mayak-web/SKILL.md` before designing. With Node 22.12+ and npm,
run `(cd web && npm ci --ignore-scripts && npx --no-install playwright install chromium)`,
then `make web-dev` and `make verify-web`. Start static. For live data, use the product's
own routes, declare the consumed contract and point WEB_API at a disposable local service.
Read the client README before any write tests. Run `make verify DIFF_COMPARE_BRANCH=<base>`
for handoff. Web changes, CI and missing comparison bases require a full browser check.
Server-only diffs with a base check the consumed API in Python. Report blocked checks.

Check the actual type, bundle and browser results. An empty Make recipe can return
success. The Web workflow calls `uv run python -m web.check full` directly. Use that
command to diagnose a damaged Make entry. Review the installed rules and workflow
against a clean attachment before restoring them. If Git has staged an installation
path that is absent on disk, preserve and resolve that change before retrying.

For a service migrating from the original 1.3.9 or 1.4.0 verifier, keep the legacy web-auto
dependency until the new verifier runs Web itself. Then remove the legacy web-auto
block in the same reviewed migration. Confirm a single Web result in make verify.
When upgrading Web, migrate required scenarios and regenerate only the consumed API
after reviewing the contract. Keep application edits and the authentic new receipt.
