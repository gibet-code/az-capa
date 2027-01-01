"""Exercise the Linux PowerShell entry point with a local fake Docker CLI."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
PWSH = shutil.which("pwsh")
GIT = shutil.which("git")

FAKE_DOCKER = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
import zipfile

args = sys.argv[1:]
with open(os.environ["DOCKER_CALLS"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
if args[:1] == ["version"]:
    print(os.environ.get("FAKE_DOCKER_OS", "linux"))
elif args == ["buildx", "version"]:
    print("fake buildx")
elif args[:2] == ["buildx", "build"]:
    if os.environ.get("FAKE_BUILD_FAIL"):
        sys.exit(7)
    dest = next(arg for arg in args if arg.startswith("type=local,dest=")).split("=", 2)[2]
    version = next(arg for arg in args if arg.startswith("APP_VERSION=")).split("=", 1)[1]
    root = Path(args[-1])
    scenario = os.environ.get("FAKE_PACKAGE", "")
    with zipfile.ZipFile(Path(dest) / "az-capacity-function.zip", "w") as archive:
        for name in ("host.json", "function_app.py", "requirements.txt"):
            archive.writestr(name, "")
        archive.writestr(".python_packages/lib/site-packages/example.py", "")
        archive.writestr("web/index.html", '<script src="js/shared/transport.js"></script>')
        archive.writestr("web/js/shared/transport.js",
                         "createDemoTransport" if scenario == "transport" else
                         (root / "web/js/shared/transport.js").read_text())
        archive.writestr("web/version.js", 'const APP_VERSION = "' +
                         ("wrong" if scenario == "version" else version) + '";')
        if scenario == "forbidden":
            archive.writestr("demo/fixtures.json", "{}")
else:
    sys.exit(9)
"""


@unittest.skipUnless(sys.platform.startswith("linux") and PWSH and GIT, "Linux, pwsh and git required")
class LinuxPackageEntrypointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        shutil.copy(ROOT / "build-function-package.ps1", self.repo)
        transport = self.repo / "web/js/shared/transport.js"
        transport.parent.mkdir(parents=True)
        transport.write_text("production transport\n", encoding="utf-8")
        self.git("init", "--quiet")
        self.git("config", "user.name", "Package test")
        self.git("config", "user.email", "package-test@example.invalid")
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", "fixture")
        self.bin = self.base / "bin"
        self.bin.mkdir()
        docker = self.bin / "docker"
        docker.write_text(FAKE_DOCKER, encoding="utf-8")
        docker.chmod(0o755)
        self.calls = self.base / "docker-calls"
        self.env = {
            **os.environ,
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "DOCKER_CALLS": str(self.calls),
            "PIP_INDEX_URL": "https://pypi.org/simple",
        }

    def git(self, *args):
        return subprocess.run(
            [GIT, "-C", str(self.repo), *args],
            check=True, text=True, capture_output=True,
        ).stdout.strip()

    def build(self, *args, **env):
        return subprocess.run(
            [PWSH, "-NoProfile", "-File", str(self.repo / "build-function-package.ps1"), *args],
            cwd=self.repo, env={**self.env, **env}, text=True, capture_output=True,
            timeout=60,
        )

    def docker_calls(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def test_development_build_validates_zip_and_checksum(self):
        output = self.base / "output with spaces"
        result = self.build("-Engine", "Linux", "-NoCache", "-OutputDirectory", str(output))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        commit = self.git("rev-parse", "--short=12", "HEAD")
        package = output / f"az-capacity-{commit}.zip"
        self.assertIn(f"development+{commit}", result.stdout)
        self.assertEqual(
            (output / (package.name + ".sha256")).read_text().strip(),
            f"{hashlib.sha256(package.read_bytes()).hexdigest()}  {package.name}",
        )
        build = self.docker_calls()[-1]
        self.assertIn("--no-cache", build)
        self.assertIn("linux/amd64", build)
        self.assertIn(f"APP_VERSION=development+{commit}", build)
        self.assertNotIn("--builder", build)

    def test_tag_selection_and_dirty_checkout(self):
        self.git("tag", "v1.2.3")
        self.git("tag", "1.2.3")
        ambiguous = self.build()
        self.assertNotEqual(ambiguous.returncode, 0)
        self.assertIn("Multiple stable tags", ambiguous.stderr)
        selected = self.build("-ReleaseVersion", "v1.2.3")
        self.assertEqual(selected.returncode, 0, selected.stdout + selected.stderr)
        self.assertIn("APP_VERSION=v1.2.3", self.docker_calls()[-1])
        invalid = self.build("-ReleaseVersion", "v2.0.0")
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("must be a stable version pointing to HEAD", invalid.stderr)
        (self.repo / "untracked").write_text("dirty", encoding="utf-8")
        dirty = self.build("-ReleaseVersion", "v1.2.3")
        self.assertNotEqual(dirty.returncode, 0)
        self.assertIn("uncommitted changes", dirty.stderr)

    def test_invalid_export_is_rejected(self):
        for scenario, message in (
            ("transport", "production-only transport"),
            ("version", "version does not match"),
            ("forbidden", "forbidden content"),
        ):
            with self.subTest(scenario=scenario):
                result = self.build(FAKE_PACKAGE=scenario)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)

    def test_engine_and_build_fail_closed(self):
        wrong_engine = self.build("-Engine", "WSL")
        self.assertNotEqual(wrong_engine.returncode, 0)
        self.assertIn("only available on Windows", wrong_engine.stderr)
        self.assertEqual(self.docker_calls(), [])
        wrong_os = self.build(FAKE_DOCKER_OS="windows")
        self.assertNotEqual(wrong_os.returncode, 0)
        self.assertIn("must use Linux containers", wrong_os.stderr)
        failed = self.build(FAKE_BUILD_FAIL="1")
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("exit code 7", failed.stderr)
        self.assertEqual(sum(call[:2] == ["buildx", "build"] for call in self.docker_calls()), 1)


if __name__ == "__main__":
    unittest.main()
