# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Exercise the API archive boundary without registry access or credentials."""

import builtins
import importlib.util
import io
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile


SCRIPT = Path(__file__).resolve().parents[1] / "archive-thumbnail-api.py"
MODULE_SPEC = importlib.util.spec_from_file_location("archive_thumbnail_api", SCRIPT)
archive = importlib.util.module_from_spec(MODULE_SPEC)
MODULE_SPEC.loader.exec_module(archive)

VERSION = "1.0.0-alpha.1"
COMMIT = "a" * 40
PROTO = Path("proto/nvidia/omniverse/thumbnail/v1alpha/thumbnail_service.proto")
DOCS = Path("docs/api/_build/docs/thumbnail-api/latest")


class ArchiveThumbnailApiTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.source = self.base / "checkout"
        self.output = self.base / "thumbnail-api.zip"
        self.inputs = {
            "thumbnail.openapi.yaml": b"openapi: 3.1.0\ninfo:\n  version: 0.1.1\n",
            PROTO.as_posix(): (
                b'syntax = "proto3";\npackage nvidia.omniverse.thumbnail.v1alpha;\n'
                b'import "google/protobuf/struct.proto";\n'
                b'message Example { google.protobuf.Struct details = 1; }\n'
            ),
            "LICENSE.txt": b"fixture license\n",
            "docs/api/licenses/pydata-sphinx-theme.txt": b"fixture theme notice\n",
            (DOCS / "index.html").as_posix(): (
                b'<html><link rel="stylesheet" href="_static/style.css">'
                b'<img src="_images/example.png"></html>\n'
            ),
            (DOCS / "VERSION").as_posix(): (VERSION + "\n").encode(),
            (DOCS / "_static/style.css").as_posix(): b"body { color: green; }\n",
            (DOCS / "_images/example.png").as_posix(): b"\x89PNG\r\n\x1a\n\x00\xff",
        }
        for relative, content in self.inputs.items():
            self.write(relative, content)

    def write(self, relative, content):
        path = self.source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def build(self, **kwargs):
        archive.build_archive(
            self.source, self.output, kwargs.get("version", VERSION), COMMIT
        )

    def assert_build_rejected(self, **kwargs):
        with self.assertRaises((ValueError, OSError)):
            self.build(**kwargs)
        self.assertFalse(self.output.exists(), "failed build left a publishable ZIP")
        self.assertEqual(list(self.base.glob(".thumbnail-api-*.zip")), [])

    def test_archive_contains_only_api_deliverable_with_original_bytes(self):
        for relative in (
            "crates/service/src/main.rs",
            "crates/thumbnail-task-worker/src/main.rs",
            "proto/buf.yaml",
            "proto/foreign/private.proto",
            "docs/service/_build/index.html",
            "docs/api/tools/packman/private.py",
            "docs/api/_build/build.log",
            "_release/private.txt",
            ".env",
        ):
            self.write(relative, b"must not be distributed\n")

        self.build()
        expected = {
            "openapi/thumbnail/v1alpha/thumbnail.openapi.yaml": self.inputs[
                "thumbnail.openapi.yaml"
            ],
            "protos/nvidia/omniverse/thumbnail/v1alpha/thumbnail_service.proto": (
                self.inputs[PROTO.as_posix()]
            ),
            "LICENSE.txt": self.inputs["LICENSE.txt"],
            "licenses/pydata-sphinx-theme.txt": self.inputs[
                "docs/api/licenses/pydata-sphinx-theme.txt"
            ],
        }
        for relative, content in self.inputs.items():
            path = Path(relative)
            if path.is_relative_to(DOCS):
                expected[(Path("docs") / path.relative_to(DOCS)).as_posix()] = content

        with zipfile.ZipFile(self.output) as package:
            self.assertIsNone(package.testzip())
            files = [entry.filename for entry in package.infolist() if not entry.is_dir()]
            self.assertEqual(set(files), set(expected) | {"README.md"})
            self.assertEqual(len(files), len(set(files)), "duplicate archive entries")
            for name, content in expected.items():
                self.assertEqual(package.read(name), content, name)
            readme = package.read("README.md").decode()
            for required in (VERSION, COMMIT, "google/protobuf/struct.proto", "v1alpha"):
                self.assertIn(required, readme)
            for name in package.namelist():
                self.assertFalse(PurePosixPath(name).is_absolute(), name)
                self.assertNotIn("..", PurePosixPath(name).parts, name)
                self.assertNotIn("\\", name)

    def test_missing_required_files_fail_without_archive(self):
        required = [
            "thumbnail.openapi.yaml",
            PROTO,
            "LICENSE.txt",
            "docs/api/licenses/pydata-sphinx-theme.txt",
            DOCS / "index.html",
        ]
        for relative in required:
            with self.subTest(path=str(relative)):
                path = self.source / relative
                content = path.read_bytes()
                path.unlink()
                try:
                    self.assert_build_rejected()
                finally:
                    path.write_bytes(content)

    def test_missing_rendered_version_is_rejected(self):
        (self.source / DOCS / "VERSION").unlink()
        self.assert_build_rejected()

    def test_stale_rendered_version_is_rejected(self):
        (self.source / DOCS / "VERSION").write_text("0.0.0\n")
        self.assert_build_rejected()

    def test_empty_api_version_is_rejected(self):
        for version in ("", " ", "\n"):
            with self.subTest(version=repr(version)):
                self.assert_build_rejected(version=version)

    def test_symlinked_required_file_is_rejected(self):
        path = self.source / "LICENSE.txt"
        path.unlink()
        external = self.base / "external-license"
        external.write_text("not a checked-out input")
        path.symlink_to(external)
        self.assert_build_rejected()

    def test_symlinked_docs_file_is_rejected(self):
        external = self.base / "private.txt"
        external.write_text("do not distribute")
        (self.source / DOCS / "private.txt").symlink_to(external)
        self.assert_build_rejected()

    def test_symlinked_docs_directory_is_rejected(self):
        external = self.base / "private"
        external.mkdir()
        (external / "secret.txt").write_text("do not distribute")
        (self.source / DOCS / "private").symlink_to(external, target_is_directory=True)
        self.assert_build_rejected()

    def test_symlinked_proto_parent_is_rejected(self):
        parent = self.source / PROTO.parent
        external = self.base / "external-proto"
        shutil.move(str(parent), str(external))
        parent.symlink_to(external, target_is_directory=True)
        self.assert_build_rejected()

    def test_windows_unsafe_asset_names_are_rejected(self):
        for name in ("..\\outside.html", "C:outside.html"):
            with self.subTest(name=name):
                path = self.write(DOCS / name, b"must not escape archive root")
                try:
                    self.assert_build_rejected()
                finally:
                    path.unlink()

    def test_unreadable_input_does_not_leave_a_partial_archive(self):
        unreadable = self.source / DOCS / "_images/example.png"
        original_open = builtins.open
        original_io_open = io.open

        def checked_opener(opener):
            def open_file(file, *args, **kwargs):
                if not isinstance(file, int) and Path(file) == unreadable:
                    raise PermissionError(f"permission denied: {unreadable}")
                return opener(file, *args, **kwargs)
            return open_file

        with mock.patch("builtins.open", side_effect=checked_opener(original_open)):
            with mock.patch("io.open", side_effect=checked_opener(original_io_open)):
                self.assert_build_rejected()

    def test_failed_rebuild_preserves_previous_successful_archive(self):
        self.build()
        original = self.output.read_bytes()
        with mock.patch.object(zipfile.ZipFile, "write", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.build()
        self.assertEqual(self.output.read_bytes(), original)
        self.assertEqual(list(self.base.glob(".thumbnail-api-*.zip")), [])

    def test_cli_success_records_requested_metadata(self):
        result = subprocess.run(
            [
                sys.executable, str(SCRIPT), "--source", str(self.source),
                "--output", str(self.output), "--version", VERSION, "--commit", COMMIT,
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with zipfile.ZipFile(self.output) as package:
            readme = package.read("README.md").decode()
            self.assertIn(VERSION, readme)
            self.assertIn(COMMIT, readme)

    def test_cli_reports_missing_input_and_exits_unsuccessfully(self):
        (self.source / "thumbnail.openapi.yaml").unlink()
        result = subprocess.run(
            [
                sys.executable, str(SCRIPT), "--source", str(self.source),
                "--output", str(self.output), "--version", VERSION, "--commit", COMMIT,
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("thumbnail.openapi.yaml", result.stderr)
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
