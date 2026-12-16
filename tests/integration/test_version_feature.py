from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

import azure.functions as func

from functions.web_bp import zzz_spa_fallback

ROOT = Path(__file__).resolve().parents[2]


class VersionFeatureTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for version tests")
    def test_browser_version_behavior(self):
        subprocess.run(["node", "--test", str(ROOT / "tests" / "web" / "version.test.js")], check=True)

    def test_version_assets_are_served_as_javascript(self):
        for path in ("version.js", "js/features/version.js"):
            with self.subTest(path=path):
                request = func.HttpRequest(method="GET", url=f"http://localhost/{path}", route_params={"path": path}, body=b"")
                response = zzz_spa_fallback(request)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.mimetype, "application/javascript")
