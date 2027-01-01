# Mayak Web 0.1.5

Compatibility snapshot for Mayak 1.5.0. Use the template's Web recipe to attach a separately verified archive to an initialized product. This branch is for CI and contains the Web sources only.

Build with Python 3.13 using `python3 build.py /path/to/empty/output`. See [the client guide](payload/web/README.md), [skill attribution](payload/.agents/skills/mayak-web/NOTICE.md) and [Mayak license](LICENSE).

For a previously attached project, run `python3 tests/transfer.py --help` and use a clean source with a separate attachment commit. A trial creates two new directories. Compare the staged changes before adopting them. If web/index.html, web/src/App.tsx and web/tests/start.spec.ts were all replaced by your product, review them first. The optional `--keep-product-starter` flag keeps these three regular files byte for byte in the new copy. Other conflicts still stop the trial. A starter that still needs a first HTML paint should be updated manually. Verify the resulting product with its own API and tests.
