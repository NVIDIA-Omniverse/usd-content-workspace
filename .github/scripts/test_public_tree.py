# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from public_tree import clean, COMMENTS


class PublicTreeTests(unittest.TestCase):
    key = "OMPE" + "-1234"

    def test_release_notes(self):
        key = self.key
        for before, after in [
            (f"- {key}: fix", "- fix"),
            (f"fix ({key}, {key}).", "fix."),
            (f"- [{key}] fix CVE-2026-1234", "- fix CVE-2026-1234"),
            (f"- {key}/{key}: fix", "- fix"),
            (f"note ({key}\nSAST-001)", "note (SAST-001)"),
            (f"note\n  ({key}).", "note."),
        ]:
            self.assertEqual(clean("project/CHANGELOG.md", before), after)

    def test_unknown_context_fails_closed(self):
        for path in [*COMMENTS, "other/file.py", "some/CHANGELOG.md"]:
            with self.assertRaises(ValueError):
                clean(path, f'value = "{self.key}"')

    def test_export_is_isolated_and_repeatable(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=tmp)

            git("init", "-q")
            root = Path(tmp)
            (root / "project").mkdir()
            path = root / "project/CHANGELOG.md"
            path.write_text(f"- {self.key}: fix\n")
            files = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()}
            inventory = {"components": [{"destination": "project", "files": files}]}
            (root / "SOURCE_MANIFEST.json").write_text(json.dumps(inventory))
            (root / "SOURCE_VERSIONS.md").write_text("# Versions\n")
            git("add", ".")
            git("-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "fixture")
            path.write_text("local edit\n")
            git("add", ".")
            index = git("write-tree")
            script = Path(__file__).resolve().with_name("public_tree.py")
            cmd = [sys.executable, str(script)]
            tree = subprocess.check_output(cmd, cwd=tmp).strip().decode()
            self.assertEqual(tree, subprocess.check_output(cmd, cwd=tmp).strip().decode())
            self.assertEqual(index, git("write-tree"))
            self.assertEqual(path.read_text(), "local edit\n")
            exported = git("show", tree + ":project/CHANGELOG.md")
            self.assertEqual(exported, b"- fix\n")
            result = json.loads(git("show", tree + ":SOURCE_MANIFEST.json"))
            self.assertEqual(result["components"][0]["files"][path.name], hashlib.sha256(exported).hexdigest())
            self.assertIn(b"project/CHANGELOG.md", git("show", tree + ":SOURCE_VERSIONS.md"))


if __name__ == "__main__":
    unittest.main()
