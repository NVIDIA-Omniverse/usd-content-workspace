# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Guard against binding the ``app.config.settings.settings`` instance by name.

Config tests call ``importlib.reload(app.config.settings)``, which builds a new
``Settings`` instance and rebinds the module attribute to it. A module that did
``from app.config.settings import settings`` keeps reading the instance it bound
at import, so a patch on the live instance never reaches it. Every module under
``app/`` and ``tests/`` must instead import the module
(``from app.config import settings``) and read ``settings.settings.<field>``.

The guard bans only the instance and ``*``; ``Settings``, ``ENV_PREFIX`` and the
helper functions may still be imported by name.
"""

import ast
import importlib.util
import textwrap
from pathlib import Path

import pytest

SETTINGS_MODULE = "app.config.settings"
BANNED_NAMES = frozenset({"settings", "*"})
REPO_ROOT = Path(__file__).resolve().parents[3]
SCAN_ROOTS = ("app", "tests")


def find_violations(source: str, package: str) -> list[int]:
    """
    Return the line of every import in ``source`` that binds the settings
    instance (or ``*``) from ``app.config.settings``, at any nesting level.

    ``package`` is the dotted package the source belongs to, used to resolve
    relative imports.
    """
    lines = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ImportFrom):
            continue

        module = node.module or ""
        if node.level:
            module = importlib.util.resolve_name("." * node.level + module, package)

        if module != SETTINGS_MODULE:
            continue

        if any(alias.name in BANNED_NAMES for alias in node.names):
            lines.append(node.lineno)

    return lines


def package_of(path: Path) -> str:
    """The dotted package a repository-relative ``.py`` path belongs to."""
    return ".".join(path.parent.parts)


def format_violations(violations: list[str]) -> str:
    listed = "\n".join(f"  {violation}" for violation in violations)
    return (
        "These imports bind the app.config.settings instance (or *) by name, so "
        "they keep reading a stale instance after importlib.reload("
        "app.config.settings):\n"
        f"{listed}\n"
        "Import the module instead: `from app.config import settings`, then read "
        "`settings.settings.<field>`."
    )


class ScanResult:
    def __init__(self):
        self.scanned: list[Path] = []
        self.violations: list[str] = []


@pytest.fixture(scope="module")
def repository_scan() -> ScanResult:
    result = ScanResult()
    for root in SCAN_ROOTS:
        for path in sorted((REPO_ROOT / root).rglob("*.py")):
            relative = path.relative_to(REPO_ROOT)
            source = path.read_text(encoding="utf-8")
            for line in find_violations(source, package_of(relative)):
                result.violations.append(f"{relative.as_posix()}:{line}")
            result.scanned.append(relative)

    return result


class TestFindViolations:
    @pytest.mark.parametrize(
        ("source", "expected_lines"),
        [
            pytest.param(
                "from app.config.settings import settings\n", [1], id="by-name"
            ),
            pytest.param(
                "from app.config.settings import settings as s\n",
                [1],
                id="aliased",
            ),
            pytest.param(
                """
                import os
                from app.config.settings import (
                    Settings,
                    settings,
                )
                """,
                [3],
                id="parenthesised-multi-line",
            ),
            pytest.param("from app.config.settings import *\n", [1], id="star"),
            pytest.param(
                """
                def run():
                    from app.config.settings import settings
                """,
                [3],
                id="function-local",
            ),
        ],
    )
    def test_flags_binding_the_instance(self, source, expected_lines):
        assert find_violations(textwrap.dedent(source), "app.lib") == expected_lines

    def test_flags_relative_import_of_the_instance(self):
        source = "from .settings import settings\n"

        assert find_violations(source, "app.config") == [1]

    @pytest.mark.parametrize(
        "source",
        [
            pytest.param("from app.config import settings\n", id="module-import"),
            pytest.param(
                "from app.config.settings import Settings, ENV_PREFIX\n",
                id="class-and-prefix",
            ),
            pytest.param(
                "from app.config.settings import event_permissions_config\n",
                id="helper-function",
            ),
            pytest.param("import app.config.settings as m\n", id="plain-import"),
        ],
    )
    def test_allows_other_import_forms(self, source):
        assert find_violations(source, "app.lib") == []

    def test_allows_relative_module_import(self):
        assert find_violations("from . import settings\n", "app.config") == []


class TestPackageOf:
    def test_returns_the_containing_package(self):
        path = Path("app/config/event_permission.py")

        assert package_of(path) == "app.config"


class TestFormatViolations:
    def test_lists_each_path_and_line(self):
        message = format_violations(["app/a.py:3", "tests/b.py:7"])

        assert "  app/a.py:3\n  tests/b.py:7\n" in message

    def test_names_the_fix(self):
        message = format_violations(["app/a.py:3"])

        assert "`from app.config import settings`" in message


class TestRepositoryImports:
    def test_scans_files_under_app(self, repository_scan):
        assert any(path.parts[0] == "app" for path in repository_scan.scanned)

    def test_scans_files_under_tests(self, repository_scan):
        assert any(path.parts[0] == "tests" for path in repository_scan.scanned)

    def test_has_no_by_name_settings_imports(self, repository_scan):
        violations = repository_scan.violations

        assert not violations, format_violations(violations)
