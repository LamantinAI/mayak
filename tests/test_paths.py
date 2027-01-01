# SUMMARY: The optional client owns the full browser vs. API-only decision.
import os
import unittest
from unittest.mock import patch
from payload.web.check import selected


class Selection(unittest.TestCase):
    @patch.dict(os.environ, {"CI": ""})
    def test_scoped(self):
        self.assertEqual(selected(None), "full")
        self.assertEqual(selected(["project/service.py"]), "contract")
        for path in ["web/src/App.tsx", ".mayak-web.json", ".agents/skills/mayak-web/SKILL.md",
                     ".github/workflows/mayak-web.yml", ".claude/skills/mayak-web", "Makefile"]:
            with self.subTest(path=path):
                self.assertEqual(selected([path]), "full")

    @patch.dict(os.environ, {"CI": "true"})
    def test_ci(self):
        self.assertEqual(selected(["project/service.py"]), "full")
