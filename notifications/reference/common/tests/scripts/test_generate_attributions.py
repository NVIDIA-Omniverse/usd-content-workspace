# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the generate_attributions module."""

import json
import subprocess
import sys

import pytest

from notification_common.scripts import generate_attributions
from notification_common.scripts.generate_attributions import (
    describe_difference,
    format_attribution,
    generate_attributions_content,
    get_dependencies_with_licenses,
    get_shipped_dependencies,
    get_shipped_packages,
    main,
    normalize_name,
    parse_exported_requirements,
    read_extra_projects,
    select_shipped_dependencies,
)


def _dependency(name, version, license_type="MIT", text="License text"):
    return {
        "Name": name,
        "Version": version,
        "License": license_type,
        "LicenseText": text,
    }


@pytest.fixture
def mock_dependency():
    """Fixture for a mock dependency."""
    return {
        "Name": "test-package",
        "Version": "1.0.0",
        "License": "MIT",
        "LicenseText": "MIT License\n\nCopyright (c) 2024\n",
    }


@pytest.fixture
def mock_dependencies():
    """Fixture for a list of mock dependencies."""
    return [
        {
            "Name": "package-b",
            "Version": "2.0.0",
            "License": "Apache-2.0",
            "LicenseText": "Apache License 2.0\n",
        },
        {
            "Name": "package-a",
            "Version": "1.5.0",
            "License": "BSD-3-Clause",
            "LicenseText": "BSD 3-Clause License\n",
        },
    ]


@pytest.fixture
def completed_process(mocker):
    """Fixture building a subprocess.run result with the given stdout."""

    def _build(stdout):
        result = mocker.MagicMock()
        result.stdout = stdout
        return result

    return _build


class TestNormalizeName:
    """Tests for the normalize_name function."""

    @pytest.mark.parametrize(
        "name", ["typing_extensions", "Typing.Extensions", "typing--extensions"]
    )
    def test_normalizes_separators_and_case(self, name):
        """Test that runs of -, _ and . become one - and letters lowercase."""
        assert normalize_name(name) == "typing-extensions"


class TestReadExtraProjects:
    """Tests for the read_extra_projects function."""

    def test_reads_the_configured_extra_projects(self, tmp_path):
        """Test that the function reads the attributions table."""
        (tmp_path / "pyproject.toml").write_text(
            '[tool.notification-common.attributions]\nextra-projects = ["conf"]\n'
        )

        assert read_extra_projects(tmp_path) == ["conf"]

    def test_returns_empty_without_the_table(self, tmp_path):
        """Test that a pyproject without the table names no extra projects."""
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "svc"\n')

        assert read_extra_projects(tmp_path) == []

    def test_returns_empty_without_a_pyproject(self, tmp_path):
        """Test that a directory without a pyproject names no extra projects."""
        assert read_extra_projects(tmp_path) == []


class TestParseExportedRequirements:
    """Tests for the parse_exported_requirements function."""

    def test_maps_normalized_names_to_versions(self):
        """Test that pinned lines become normalized name/version pairs."""
        exported = "PyYAML==6.0.3\ntyping_extensions==4.16.0\n"

        assert parse_exported_requirements(exported) == {
            "pyyaml": "6.0.3",
            "typing-extensions": "4.16.0",
        }

    def test_skips_blank_and_comment_lines(self):
        """Test that blank lines and comments are ignored."""
        exported = "# header\n\nanyio==4.15.1\n"

        assert parse_exported_requirements(exported) == {"anyio": "4.15.1"}

    def test_drops_packages_whose_marker_excludes_linux(self):
        """Test that a win32-only package is left out."""
        exported = "colorama==0.4.6 ; sys_platform == 'win32'\n"

        assert parse_exported_requirements(exported) == {}

    def test_keeps_packages_whose_marker_includes_linux(self):
        """Test that a package whose marker matches the image is kept."""
        exported = "uvloop==0.22.1 ; sys_platform != 'win32'\n"

        assert parse_exported_requirements(exported) == {"uvloop": "0.22.1"}

    def test_evaluates_the_machine_marker_for_x86_64(self):
        """Test that the target machine is x86_64, not the host's."""
        exported = "greenlet==3.2.4 ; platform_machine == 'aarch64'\n"

        assert parse_exported_requirements(exported) == {}

    def test_ignores_the_host_platform_release(self):
        """Test that a platform_release marker does not see the host's kernel."""
        exported = "kernel-specific==1.0 ; platform_release != ''\n"

        assert parse_exported_requirements(exported) == {}

    def test_fails_on_an_unpinned_line(self):
        """Test that a line without a pinned version is refused."""
        with pytest.raises(SystemExit) as exc_info:
            parse_exported_requirements("-e ./local-package\n")

        assert exc_info.value.code == 1


class TestGetShippedPackages:
    """Tests for the get_shipped_packages function."""

    def test_exports_the_runtime_closure_of_the_lock(
        self, mocker, tmp_path, completed_process
    ):
        """Test that the function runs uv export without dev dependencies."""
        mock_run = mocker.patch.object(
            subprocess, "run", return_value=completed_process("")
        )

        get_shipped_packages(tmp_path)

        mock_run.assert_called_once_with(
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
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )

    def test_returns_the_parsed_packages(self, mocker, tmp_path, completed_process):
        """Test that the export output is parsed."""
        mocker.patch.object(
            subprocess, "run", return_value=completed_process("anyio==4.15.1\n")
        )

        assert get_shipped_packages(tmp_path) == {"anyio": "4.15.1"}

    def test_handles_an_export_error(self, mocker, tmp_path):
        """Test that a failed export exits non-zero."""
        mocker.patch.object(
            subprocess,
            "run",
            side_effect=subprocess.CalledProcessError(2, "uv", stderr="stale lock"),
        )

        with pytest.raises(SystemExit) as exc_info:
            get_shipped_packages(tmp_path)

        assert exc_info.value.code == 1


class TestGetDependenciesWithLicenses:
    """Tests for the get_dependencies_with_licenses function."""

    def test_returns_dependencies_list(self, mocker, completed_process):
        """Test that the function returns a list of dependencies."""
        expected_deps = [_dependency("test", "1.0")]
        mocker.patch.object(
            subprocess,
            "run",
            return_value=completed_process(json.dumps(expected_deps)),
        )

        result = get_dependencies_with_licenses()

        assert result == expected_deps

    def test_runs_pip_licenses_with_system_packages(self, mocker, completed_process):
        """Test that pip-licenses runs in this interpreter and keeps setuptools."""
        mock_run = mocker.patch.object(
            subprocess, "run", return_value=completed_process("[]")
        )

        get_dependencies_with_licenses()

        mock_run.assert_called_once_with(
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

    def test_handles_subprocess_error(self, mocker):
        """Test that the function handles subprocess errors."""
        mocker.patch.object(
            subprocess,
            "run",
            side_effect=subprocess.CalledProcessError(1, "cmd", stderr="error message"),
        )

        with pytest.raises(SystemExit) as exc_info:
            get_dependencies_with_licenses()

        assert exc_info.value.code == 1

    def test_handles_json_decode_error(self, mocker, completed_process):
        """Test that the function handles JSON decode errors."""
        mocker.patch.object(
            subprocess, "run", return_value=completed_process("invalid json")
        )

        with pytest.raises(SystemExit) as exc_info:
            get_dependencies_with_licenses()

        assert exc_info.value.code == 1


class TestSelectShippedDependencies:
    """Tests for the select_shipped_dependencies function."""

    @pytest.fixture
    def installed(self):
        """Installed packages, as pip-licenses reports them."""
        return [
            _dependency("PyYAML", "6.0.3"),
            _dependency("black", "26.1.0"),
            _dependency("setuptools", "84.2.1"),
        ]

    def test_keeps_only_the_shipped_packages(self, installed):
        """Test that installed packages that do not ship are left out."""
        shipped = {"pyyaml": "6.0.3", "setuptools": "84.2.1"}

        result = select_shipped_dependencies(installed, shipped)

        assert [dep["Name"] for dep in result] == ["PyYAML", "setuptools"]

    def test_compares_versions_by_value(self, installed):
        """Test that 6.0.3 and 6.0.3.0 are the same version."""
        result = select_shipped_dependencies(installed, {"pyyaml": "6.0.3.0"})

        assert [dep["Name"] for dep in result] == ["PyYAML"]

    def test_fails_when_a_shipped_package_is_not_installed(self, installed, capsys):
        """Test that a locked package missing from the environment is reported."""
        with pytest.raises(SystemExit):
            select_shipped_dependencies(installed, {"pytest": "9.0.3"})

        assert "not installed: pytest" in capsys.readouterr().err

    def test_fails_when_the_installed_version_differs(self, installed, capsys):
        """Test that an installed version other than the locked one is reported."""
        with pytest.raises(SystemExit):
            select_shipped_dependencies(installed, {"pyyaml": "6.0.2"})

        assert "pyyaml: locked 6.0.2, installed 6.0.3" in capsys.readouterr().err


class TestGetShippedDependencies:
    """Tests for the get_shipped_dependencies function."""

    @pytest.fixture
    def project(self, tmp_path, mocker):
        """A project with one extra project, and the locks each exports."""
        (tmp_path / "pyproject.toml").write_text(
            '[tool.notification-common.attributions]\nextra-projects = ["conf"]\n'
        )
        exports = {
            tmp_path: {"anyio": "4.15.1", "notification-common": "7.1.2"},
            tmp_path / "conf": {"anyio": "4.15.1", "pytest": "9.0.3"},
        }
        mocker.patch.object(
            generate_attributions,
            "get_shipped_packages",
            side_effect=lambda project_dir: dict(exports[project_dir]),
        )
        mocker.patch.object(
            generate_attributions,
            "get_dependencies_with_licenses",
            return_value=[
                _dependency("anyio", "4.15.1"),
                _dependency("notification-common", "7.1.2"),
                _dependency("pytest", "9.0.3"),
                _dependency("black", "26.1.0"),
            ],
        )
        return tmp_path

    def test_lists_the_runtime_and_extra_project_packages(self, project):
        """Test that the result is the union of the locks, minus first party."""
        result = get_shipped_dependencies(project)

        assert sorted(dep["Name"] for dep in result) == ["anyio", "pytest"]


class TestFormatAttribution:
    """Tests for the format_attribution function."""

    def test_formats_dependency_correctly(self, mock_dependency):
        """Test that the function formats a dependency correctly."""
        result = format_attribution(mock_dependency)

        assert result == (
            "## test-package@1.0.0\n\nMIT\n\nMIT License\n\nCopyright (c) 2024\n"
        )

    def test_handles_missing_name(self):
        """Test that the function handles missing name."""
        dep = {"Version": "1.0.0", "License": "MIT", "LicenseText": "..."}
        result = format_attribution(dep)

        assert "## Unknown@1.0.0" in result

    def test_handles_missing_version(self):
        """Test that the function handles missing version."""
        dep = {"Name": "test", "License": "MIT", "LicenseText": "..."}
        result = format_attribution(dep)

        assert "## test@Unknown" in result

    def test_handles_missing_license(self):
        """Test that the function handles missing license."""
        dep = {"Name": "test", "Version": "1.0.0", "LicenseText": "..."}
        result = format_attribution(dep)

        assert "UNKNOWN" in result

    def test_handles_missing_license_text(self):
        """Test that the function handles missing license text."""
        dep = {"Name": "test", "Version": "1.0.0", "License": "MIT"}
        result = format_attribution(dep)

        assert "No license text available" in result

    def test_strips_trailing_newlines(self):
        """Test that the function strips trailing newlines."""
        dep = _dependency("test", "1.0.0", text="License text\n\n\n")
        result = format_attribution(dep)

        assert result.endswith("\n\nLicense text\n")


class TestGenerateAttributionsContent:
    """Tests for the generate_attributions_content function."""

    def test_generates_content_with_header(self, mock_dependencies):
        """Test that the function generates content with a header."""
        result = generate_attributions_content(mock_dependencies)

        assert result.startswith("# Attributions\n")

    def test_sorts_dependencies_alphabetically(self, mock_dependencies):
        """Test that the function sorts dependencies alphabetically."""
        result = generate_attributions_content(mock_dependencies)

        assert result.find("package-a@1.5.0") < result.find("package-b@2.0.0")

    def test_sorts_case_insensitively(self):
        """Test that capitalized names sort among lowercase ones."""
        deps = [_dependency("pyyaml-x", "1"), _dependency("PyJWT", "2")]
        result = generate_attributions_content(deps)

        assert result.find("PyJWT@2") < result.find("pyyaml-x@1")

    def test_handles_empty_dependencies_list(self):
        """Test that the function handles an empty dependencies list."""
        result = generate_attributions_content([])

        assert result == "# Attributions\n"


class TestDescribeDifference:
    """Tests for the describe_difference function."""

    @pytest.fixture
    def existing(self):
        return generate_attributions_content(
            [_dependency("old", "1.0"), _dependency("same", "2.0")]
        )

    @pytest.fixture
    def expected(self):
        return generate_attributions_content(
            [_dependency("new", "1.0"), _dependency("same", "2.0")]
        )

    def test_lists_added_packages(self, existing, expected):
        """Test that a package only in the generated file is marked +."""
        assert "  + new@1.0" in describe_difference(existing, expected)

    def test_lists_removed_packages(self, existing, expected):
        """Test that a package only in the committed file is marked -."""
        assert "  - old@1.0" in describe_difference(existing, expected)

    def test_includes_a_unified_diff(self, existing, expected):
        """Test that the line-level difference follows the summary."""
        assert "+## new@1.0" in describe_difference(existing, expected)

    def test_omits_the_summary_when_only_texts_differ(self):
        """Test that a license-text-only change shows just the diff."""
        old = generate_attributions_content([_dependency("a", "1", text="old")])
        new = generate_attributions_content([_dependency("a", "1", text="new")])

        assert describe_difference(old, new).startswith("--- committed")

    def test_cuts_long_diffs_short(self, mocker):
        """Test that a diff beyond MAX_DIFF_LINES is truncated."""
        mocker.patch.object(generate_attributions, "MAX_DIFF_LINES", 3)
        old = generate_attributions_content([_dependency("a", "1", text="x\ny\nz")])
        new = generate_attributions_content([_dependency("a", "1", text="1\n2\n3")])

        assert describe_difference(old, new).endswith("more diff lines)")


class TestMain:
    """Tests for the main function."""

    @pytest.fixture
    def attributions_file(self, mocker, tmp_path):
        """The ATTRIBUTIONS.md path in a project generating one package."""
        mocker.patch.object(generate_attributions.Path, "cwd", return_value=tmp_path)
        mocker.patch.object(
            generate_attributions,
            "get_shipped_dependencies",
            return_value=[_dependency("test", "1.0.0")],
        )
        return tmp_path / "ATTRIBUTIONS.md"

    @pytest.fixture
    def generated(self):
        return generate_attributions_content([_dependency("test", "1.0.0")])

    def test_creates_attributions_file(self, attributions_file, generated):
        """Test that the function creates an ATTRIBUTIONS.md file."""
        main([])

        assert attributions_file.read_text() == generated

    def test_updates_existing_file_when_changed(self, attributions_file, generated):
        """Test that the function rewrites an out-of-date file."""
        attributions_file.write_text("# Attributions\n\n## old@1.0\n")

        main([])

        assert attributions_file.read_text() == generated

    def test_reports_up_to_date_when_no_changes(
        self, attributions_file, generated, capsys
    ):
        """Test that the function reports an up-to-date file."""
        attributions_file.write_text(generated)

        main([])

        assert "up to date" in capsys.readouterr().out

    def test_check_passes_when_up_to_date(self, attributions_file, generated):
        """Test that --check returns normally for an up-to-date file."""
        attributions_file.write_text(generated)

        main(["--check"])

        assert attributions_file.read_text() == generated

    def test_check_exits_non_zero_when_out_of_date(self, attributions_file):
        """Test that --check fails for an out-of-date file."""
        attributions_file.write_text("# Attributions\n")

        with pytest.raises(SystemExit) as exc_info:
            main(["--check"])

        assert exc_info.value.code == 1

    def test_check_does_not_rewrite_the_file(self, attributions_file):
        """Test that --check leaves an out-of-date file as it is."""
        attributions_file.write_text("# Attributions\n")

        with pytest.raises(SystemExit):
            main(["--check"])

        assert attributions_file.read_text() == "# Attributions\n"

    def test_check_names_the_fix(self, attributions_file, capsys):
        """Test that --check tells the reader how to regenerate the file."""
        attributions_file.write_text("# Attributions\n")

        with pytest.raises(SystemExit):
            main(["--check"])

        assert "uv run generate_attributions" in capsys.readouterr().err

    def test_check_fails_when_the_file_is_missing(self, attributions_file):
        """Test that --check fails when there is no ATTRIBUTIONS.md."""
        with pytest.raises(SystemExit) as exc_info:
            main(["--check"])

        assert exc_info.value.code == 1
