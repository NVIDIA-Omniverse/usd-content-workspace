# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Exercise the snapshot hook and CI checks in an isolated, local repository."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import service_versions as versions


class VersionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.doc = self.root / versions.DOC
        self.skill = self.root / versions.SKILL
        self.manifest = self.root / versions.SERVICES["storage-service"][1]
        paths = {
            versions.DOC, versions.SKILL, ".github/ngc-publish.json",
            ".githooks/pre-commit", ".github/scripts/service_versions.py",
            ".github/scripts/check_skill_versions.py",
        }
        paths.update(versions.INHERITED)
        paths.update(path for _, _, path in versions.inventory(versions.read))
        for path in paths:
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(versions.ROOT / path, target)
        self.command("git", "init", "-q")
        self.command("git", "config", "core.hooksPath", ".githooks")
        self.command("git", "add", ".")
        self.command("git", "commit", "-qm", "Baseline")

    def command(self, *args, success=True):
        env = {key: val for key, val in os.environ.items() if not key.startswith("GIT_")}
        env.update(GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.org",
                   GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.org",
                   PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run(args, cwd=self.root, text=True, env=env, capture_output=True)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def check(self, *args, success=True):
        return self.command(sys.executable, ".github/scripts/service_versions.py", *args, success=success)

    def test_hook_uses_staged_manifest_and_protects_unstaged_pages(self):
        """The hook writes versions from the staged manifest and never overwrites unstaged page edits."""
        self.manifest.write_text('[workspace.package]\nversion = "42.1.7"\n')
        self.command("git", "add", self.manifest)
        self.manifest.write_text('[workspace.package]\nversion = "42.1.8"\n')
        saved = self.skill.read_text()
        self.skill.write_text(saved + "\nDraft notes\n")
        self.assertIn("unstaged edits", self.command("git", "commit", "-qm", "Blocked", success=False))
        self.assertEqual(self.skill.read_text(), saved + "\nDraft notes\n")
        self.assertNotIn("42.1.7", self.doc.read_text())
        self.skill.write_text(saved)
        self.command("git", "commit", "-qm", "Import service")
        for page in (versions.DOC, versions.SKILL):
            committed = self.command("git", "show", f"HEAD:{page}")
            self.assertIn("42.1.7", committed)
            self.assertNotIn("42.1.8", committed)
        self.assertIn("42.1.8", self.manifest.read_text())

    def test_check_and_refresh(self):
        """The check flags a stale table, --write repairs it idempotently and reports a versionless manifest."""
        self.check()
        self.doc.write_text(self.doc.read_text().replace("| Auto Discovery |", "| Stale |"))
        self.assertIn(str(versions.DOC), self.check(success=False))
        self.check("--write")
        self.check()
        self.assertEqual(self.check("--write"), "")
        self.manifest.write_text("[workspace.package]\n")
        self.assertIn(str(self.manifest.relative_to(self.root)), self.check("--write", success=False))

    def test_worker_version_must_match_the_workspace(self):
        """A thumbnail task-worker version that differs from its workspace version fails the check."""
        worker = self.root / "thumbnails/reference/thumbnail-service/crates/task-worker/Cargo.toml"
        worker.write_text('[package]\nversion = "8.7.6"\n')
        self.assertIn("task-worker/Cargo.toml", self.check(success=False))

    def test_prerelease_exception_only_for_generated_data(self):
        """Pre-release versions are allowed in generated tables but refused when hand-written in the skill."""
        self.manifest.write_text('[workspace.package]\nversion = "42.1.7-rc.9"\n')
        self.check("--write")
        checker = [sys.executable, ".github/scripts/check_skill_versions.py"]
        self.command(*checker)
        self.skill.write_text(self.skill.read_text() + "\nUse 42.1.7-rc.9\n")
        self.assertIn("unreleased version", self.command(*checker, success=False))


if __name__ == "__main__":
    versions.ensure_python()
    unittest.main()
