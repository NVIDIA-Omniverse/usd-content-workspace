# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Guards on what this repository ships: the sdist and its license text.

Every artifact built from this library must carry Apache-2.0 text only and
nothing internal to the repository. These tests read the real checkout rather
than a fixture tree, because the configuration and files they guard are the
repository's own.
"""

import tarfile
import tomllib
from pathlib import Path

import pytest
from hatchling.builders.sdist import SdistBuilder

from notification_common.scripts.license_markers import find_proprietary_markers

REPO_ROOT = Path(__file__).resolve().parent.parent
"""The root of this repository's checkout."""

SDIST_EXTRA_ENTRIES = frozenset(
    {"LICENSE", "README.md", "CHANGELOG.md", "pyproject.toml", ".gitignore", "PKG-INFO"}
)
"""Top-level sdist entries allowed beside the wheel's packages.

hatchling adds ``pyproject.toml``, ``.gitignore`` and ``PKG-INFO`` on its own;
the rest are listed in ``[tool.hatch.build.targets.sdist]``.
"""


def _pyproject():
    """Return this repository's parsed ``pyproject.toml``."""
    with open(REPO_ROOT / "pyproject.toml", "rb") as f:
        return tomllib.load(f)


def _shipped_license_files():
    """Return the root ``LICENSE`` and every file under ``oss/``, sorted."""
    oss_files = (p for p in (REPO_ROOT / "oss").rglob("*") if p.is_file())
    return [REPO_ROOT / "LICENSE", *sorted(oss_files)]


SHIPPED_LICENSE_FILES = _shipped_license_files()
"""The files whose text a published artifact ships as its license material."""


def _relative_id(path):
    """Name a scanned file by its repository-relative POSIX path."""
    return path.relative_to(REPO_ROOT).as_posix()


class TestSdistContents:
    """The sdist ships only the wheel's packages and the allowed root files.

    The sdist is built in-process with the dev-group hatchling, not the
    hatchling that CI's ``uv build`` resolves in its isolated build
    environment, which is the latest 1.x release the ``[build-system]`` pin
    allows. A newer 1.x release that changes the default contents would not
    show here until the dev group's locked hatchling is upgraded. Only the
    top-level entries are checked: a stray file inside a wheel package ships
    in the wheel too and is out of this test's scope.
    """

    @pytest.fixture
    def sdist_top_level_entries(self, tmp_path):
        """Build the sdist into ``tmp_path`` and return its top-level entries."""
        (sdist_path,) = SdistBuilder(str(REPO_ROOT)).build(directory=str(tmp_path))
        with tarfile.open(sdist_path) as sdist:
            names = sdist.getnames()
        version = _pyproject()["project"]["version"]
        prefix = f"notification_common-{version}/"
        return {
            name.removeprefix(prefix).split("/")[0]
            for name in names
            if name != prefix.rstrip("/")
        }

    def test_ships_only_wheel_packages_and_allowed_files(self, sdist_top_level_entries):
        # Deriving the packages from the wheel table ties the two tables
        # together: a package added to the wheel but not to the sdist's
        # only-include fails here, because uv builds the wheel from the sdist.
        wheel_packages = _pyproject()["tool"]["hatch"]["build"]["targets"]["wheel"][
            "packages"
        ]

        assert sdist_top_level_entries == set(wheel_packages) | SDIST_EXTRA_ENTRIES


class TestShippedLicenseText:
    """The root ``LICENSE`` and every ``oss/`` file carry no proprietary text."""

    @pytest.mark.parametrize("path", SHIPPED_LICENSE_FILES, ids=_relative_id)
    def test_carries_no_proprietary_marker(self, path):
        assert find_proprietary_markers(path) == []

    def test_scans_license_and_oss_attribution(self):
        # A positive control: without it, a scan that found no files would let
        # the parametrized case above pass with nothing tested.
        scanned = {_relative_id(path) for path in SHIPPED_LICENSE_FILES}

        assert {"LICENSE", "oss/OSS_LICENSE.txt"} <= scanned
