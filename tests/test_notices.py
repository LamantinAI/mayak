# FILE: web-kit/tests/test_notices.py
# SUMMARY: Verify the two license files, attribution and product guide inside the built archive.
import hashlib
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

import build


class Notices(unittest.TestCase):
    def test_published_materials(self):
        skill = "payload/.agents/skills/mayak-web/"
        with tempfile.TemporaryDirectory() as work, ZipFile(build.build(Path(work), "0.1.5")) as z:
            self.assertEqual(
                hashlib.sha256(z.read(skill + "references/Apache-2.0.txt")).hexdigest(),
                "0d542e0c8804e39aa7f37eb00da5a762149dc682d7829451287e11b938e94594",
            )
            self.assertEqual(
                z.read(skill + "references/Mayak-MIT.txt"),
                (Path(__file__).resolve().parents[1] / "LICENSE").read_bytes(),
            )
            self.assertIn(b"719bc4d770751e89b8937629f83a2f87bcdef070", z.read(skill + "NOTICE.md"))
            self.assertIn(b"browser-review.md", z.read(skill + "SKILL.md"))
            self.assertNotIn(skill + "references/ui-quality.md", z.namelist())
