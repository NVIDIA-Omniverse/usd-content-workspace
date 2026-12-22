# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Script to generate ATTRIBUTIONS.md file from the packages a service ships.

Meant to be used from a project that includes this lib, not in this
lib directly. Run it from the project root, in the project's synced dev
environment: ``uv run generate_attributions`` writes ATTRIBUTIONS.md, and
``uv run generate_attributions --check`` exits non-zero, printing the
difference, when the committed file is not what would be generated.

The packages listed are the ones that ship: the project's runtime closure
(``uv export --no-dev``, as its Dockerfile installs it) plus the runtime
closure of every extra project named in the project's ``pyproject.toml``:

    [tool.notification-common.attributions]
    extra-projects = ["conformance_tests"]

Packages whose environment markers exclude the Linux x86_64 CPython images
the services ship as are left out, as are first-party packages (the projects
themselves and notification-common). License names and texts come from
pip-licenses, read from the installed packages.
"""

import argparse
import difflib
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

from packaging.markers import Marker
from packaging.version import Version

ATTRIBUTIONS_FILE_NAME = "ATTRIBUTIONS.md"

# First-party packages, which ship under the project's own license.
FIRST_PARTY_PACKAGES = frozenset({"notification-common"})

# The images the services ship as are Linux x86_64 CPython. Fixing the platform
# marker variables, rather than reading them from the machine the script runs
# on, keeps the generated file the same on any machine. The Python version
# markers still come from the interpreter running the script, which is the
# project's synced venv, on the image's Python version.
TARGET_ENVIRONMENT = {
    "os_name": "posix",
    "sys_platform": "linux",
    "platform_system": "Linux",
    "platform_machine": "x86_64",
    "platform_release": "",
    "platform_version": "",
    "implementation_name": "cpython",
    "platform_python_implementation": "CPython",
    "extra": "",
}

# Differences longer than this are cut short in the --check output.
MAX_DIFF_LINES = 200


def _fail(message: str) -> None:
    print(message, file=sys.stderr)
    sys.exit(1)


def normalize_name(name: str) -> str:
    """Return the normalized (PEP 503) form of a package name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def read_extra_projects(project_root: Path) -> list[str]:
    """Return the extra project directories named in the project's pyproject."""
    pyproject = project_root / "pyproject.toml"
    if not pyproject.exists():
        return []
    config = tomllib.loads(pyproject.read_text())
    table = config.get("tool", {}).get("notification-common", {})
    return list(table.get("attributions", {}).get("extra-projects", []))


def parse_exported_requirements(exported: str) -> dict[str, str]:
    """
    Parse ``uv export`` output into the packages that ship.

    Args:
        exported: requirements.txt output of ``uv export --no-hashes``.

    Returns:
        Dictionary mapping each normalized package name whose marker applies
        to the target environment to its pinned version.
    """
    packages = {}
    for line in exported.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        requirement, _, marker = line.partition(";")
        name, separator, version = requirement.strip().partition("==")
        if not separator:
            _fail(f"Expected a pinned package (name==version) but got: {line}")
        if marker.strip() and not Marker(marker.strip()).evaluate(TARGET_ENVIRONMENT):
            continue
        packages[normalize_name(name)] = version.strip()
    return packages


def get_shipped_packages(project_dir: Path) -> dict[str, str]:
    """
    Get the runtime packages a project ships, from its uv.lock.

    Args:
        project_dir: The directory holding the project's pyproject.toml and
                     uv.lock.

    Returns:
        Dictionary mapping normalized package names to locked versions.
    """
    try:
        result = subprocess.run(
            [
                "uv",
                "export",
                "--locked",
                "--no-dev",
                "--no-emit-project",
                "--no-hashes",
                "--no-header",
                "--no-annotate",
                "--format",
                "requirements.txt",
            ],
            cwd=project_dir,
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        _fail(f"Error running uv export in {project_dir}: {e}\nstderr: {e.stderr}")
    return parse_exported_requirements(result.stdout)


def get_dependencies_with_licenses() -> list[dict[str, Any]]:
    """
    Get every installed package with its license information.

    pip-licenses reads the environment of the interpreter running this script.
    --with-system keeps the packages it skips by default (pip, setuptools,
    wheel), since setuptools is a runtime dependency of the services.

    Returns:
        A list of dictionaries containing Name, Version, License, and
        LicenseText for each installed package.
    """
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "piplicenses",
                "--format",
                "json",
                "--with-license-file",
                "--no-license-path",
                "--with-system",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout)
    except subprocess.CalledProcessError as e:
        print(f"Error running pip-licenses: {e}", file=sys.stderr)
        print(f"stderr: {e.stderr}", file=sys.stderr)
        sys.exit(1)
    except json.JSONDecodeError as e:
        print(f"Error parsing JSON output: {e}", file=sys.stderr)
        sys.exit(1)


def select_shipped_dependencies(
    dependencies: list[dict[str, Any]], shipped: dict[str, str]
) -> list[dict[str, Any]]:
    """
    Keep the installed packages that ship, checking they match the locks.

    Args:
        dependencies: pip-licenses entries for the installed packages.
        shipped: Normalized package names mapped to their locked versions.

    Returns:
        The pip-licenses entries for the shipped packages.
    """
    installed = {normalize_name(dep["Name"]): dep for dep in dependencies}
    missing = sorted(set(shipped) - set(installed))
    mismatched = sorted(
        f"{name}: locked {version}, installed {installed[name]['Version']}"
        for name, version in shipped.items()
        if name in installed and Version(installed[name]["Version"]) != Version(version)
    )
    if missing or mismatched:
        problems = [f"not installed: {name}" for name in missing] + mismatched
        _fail(
            "The environment does not match the locked packages that ship. "
            "Run `uv sync` and try again.\n  " + "\n  ".join(problems)
        )
    return [installed[name] for name in shipped]


def format_attribution(dependency: dict[str, Any]) -> str:
    """
    Format a single dependency's attribution information.

    Args:
        dependency: Dictionary containing Name, Version, License,
                    and LicenseText keys.

    Returns:
        Formatted markdown string for the dependency.
    """
    name = dependency.get("Name", "Unknown")
    version = dependency.get("Version", "Unknown")
    license_type = dependency.get("License", "UNKNOWN")
    license_text = dependency.get("LicenseText", "No license text available")

    # Clean up license text - ensure it doesn't have extra trailing newlines
    license_text = license_text.rstrip()

    return f"## {name}@{version}\n\n{license_type}\n\n{license_text}\n"


def generate_attributions_content(dependencies: list[dict[str, Any]]) -> str:
    """
    Generate the full content of the ATTRIBUTIONS.md file.

    Args:
        dependencies: List of dependency dictionaries.

    Returns:
        The full md content as a string.
    """
    # Sort dependencies by name (case-insensitive)
    sorted_deps = sorted(dependencies, key=lambda x: x["Name"].lower())

    # Build the content
    content_parts = ["# Attributions\n"]

    for dep in sorted_deps:
        content_parts.append(format_attribution(dep))

    return "\n".join(content_parts)


def get_shipped_dependencies(project_root: Path) -> list[dict[str, Any]]:
    """Return the pip-licenses entries for what the project at project_root ships."""
    shipped = get_shipped_packages(project_root)
    for extra_project in read_extra_projects(project_root):
        shipped.update(get_shipped_packages(project_root / extra_project))
    for name in FIRST_PARTY_PACKAGES:
        shipped.pop(name, None)
    return select_shipped_dependencies(get_dependencies_with_licenses(), shipped)


def describe_difference(existing: str, expected: str) -> str:
    """
    Describe how the committed file differs from the generated one.

    Args:
        existing: The committed ATTRIBUTIONS.md content.
        expected: The generated content.

    Returns:
        The packages added and removed, then a unified diff cut to
        MAX_DIFF_LINES lines.
    """

    def headings(content: str) -> set[str]:
        return {line[3:] for line in content.splitlines() if line.startswith("## ")}

    lines = []
    lines += [f"  + {h}" for h in sorted(headings(expected) - headings(existing))]
    lines += [f"  - {h}" for h in sorted(headings(existing) - headings(expected))]
    diff = list(
        difflib.unified_diff(
            existing.splitlines(),
            expected.splitlines(),
            "committed",
            "generated",
            lineterm="",
        )
    )
    if len(diff) > MAX_DIFF_LINES:
        omitted = len(diff) - MAX_DIFF_LINES
        diff = diff[:MAX_DIFF_LINES] + [f"... ({omitted} more diff lines)"]
    summary = ["Packages added (+) and removed (-):", *lines] if lines else []
    return "\n".join(summary + diff)


def main(argv: list[str] | None = None) -> None:
    """Main entry point for the script."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit non-zero if ATTRIBUTIONS.md is not what would be generated",
    )
    args = parser.parse_args(argv)

    # Use the current working directory so it works from any project.
    project_root = Path.cwd()
    print("Fetching dependency licenses...")
    dependencies = get_shipped_dependencies(project_root)
    print(f"Found {len(dependencies)} shipped dependencies")
    new_content = generate_attributions_content(dependencies)

    attributions_file = project_root / ATTRIBUTIONS_FILE_NAME
    existing_content = (
        attributions_file.read_text() if attributions_file.exists() else None
    )

    if existing_content == new_content:
        print(f"✓ No changes detected, {ATTRIBUTIONS_FILE_NAME} is up to date")
    elif args.check:
        _fail(
            f"✗ {ATTRIBUTIONS_FILE_NAME} is out of date. Run `uv run "
            "generate_attributions` and commit the result.\n"
            + describe_difference(existing_content or "", new_content)
        )
    else:
        attributions_file.write_text(new_content)
        print(f"✓ Updated {attributions_file}")


if __name__ == "__main__":
    main()
