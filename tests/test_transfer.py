# FILE: web-kit/tests/test_transfer.py
# SUMMARY: Partial replacements and links cannot opt into a whole-page migration.
import tempfile
import unittest
from pathlib import Path

from transfer import STARTER, apply_delta, commit, git, reviewed_files


class Replacement(unittest.TestCase):
    def test_explicit_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp).resolve()
            git(src, "init", "-q")
            for name in STARTER:
                f = src / name
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("demo")
            commit(src, "starter")
            base = git(src, "rev-parse", "HEAD").decode().strip()
            for name in STARTER[:2]:
                (src / name).write_text("product")
            commit(src, "partial")
            with self.assertRaisesRegex(SystemExit, "start.spec.ts"):
                reviewed_files(src, base, "HEAD")
            last = src / STARTER[-1]
            last.unlink()
            last.symlink_to("../index.html")
            commit(src, "link")
            with self.assertRaisesRegex(SystemExit, "regular file"):
                reviewed_files(src, base, "HEAD")
            last.unlink()
            last.write_bytes(b"test")
            commit(src, "complete")
            files = reviewed_files(src, base, "HEAD")
            self.assertEqual(list(files), list(STARTER))
            for name in STARTER:
                (src / name).write_text("new demo")
            commit(src, "new starter")
            apply_delta(src, b"", files)
            self.assertEqual(git(src, "show", ":" + STARTER[0]), b"product")
            self.assertEqual(git(src, "show", ":" + STARTER[-1]), b"test")
