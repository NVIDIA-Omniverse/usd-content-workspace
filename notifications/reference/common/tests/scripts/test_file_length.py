# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the file_length module.

Drives the file-length check against small ``tmp_path`` project trees (never the
live repo tree), so each limit, exemption and baseline rule is shown both
passing and failing, and the tests stay order-independent under
``--random-order``. The limits are written out as literals rather than read
from the module, so a change to the policy fails here.
"""

import os
import runpy
import sys
import tomllib

import pytest

from notification_common.scripts import file_length

SOURCE_LIMIT = 600
TEST_LIMIT = 1000

BASELINE_TABLE = "[tool.notification-common.file-length.baseline]"

# One newline-terminated line; the check counts newline bytes.
LINE = "x = 1\n"

# An over-limit source file that most tests use as "the offender".
OFFENDER = "src/big.py"

# Every directory name the walk prunes at any depth, written out so that dropping
# one from the module fails here.
PRUNED_DIR_NAMES = [
    ".git",
    ".hg",
    ".svn",
    ".tox",
    ".nox",
    ".eggs",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    ".bees",
    "venv",
    "build",
    "dist",
    "_build",
    "htmlcov",
    "node_modules",
]

# Names pruned by prefix or suffix rather than exactly.
PRUNED_PATTERN_NAMES = [".venv", ".venv-linux", ".venv314", "pkg.egg-info"]

GENERATED_NAMES = ["x_pb2.py", "x_pb2.pyi", "x_pb2_grpc.py", "x_pb2_grpc.pyi"]


def violation_paths(root):
    """Return the path of every violation ``find_violations`` reports at ``root``."""
    return [violation.path for violation in file_length.find_violations(root)]


def violation_messages(root):
    """Return the message of every violation ``find_violations`` reports."""
    return [violation.message for violation in file_length.find_violations(root)]


def baseline_toml(entries):
    """Return a ``pyproject.toml`` body whose baseline table holds ``entries``."""
    body = "".join(f'"{path}" = {lines}\n' for path, lines in entries.items())
    return f"{BASELINE_TABLE}\n{body}"


@pytest.fixture
def write_lines(write_py):
    """Return a helper that writes a file of ``count`` newline-terminated lines."""

    def _write(relpath, count):
        return write_py(relpath, LINE * count)

    return _write


@pytest.fixture
def write_pyproject(write_py):
    """Return a helper that writes ``pyproject.toml`` at the project root."""

    def _write(text):
        return write_py("pyproject.toml", text)

    return _write


@pytest.fixture
def write_baseline(write_pyproject):
    """Return a helper that writes a ``pyproject.toml`` holding a baseline."""

    def _write(entries):
        return write_pyproject(baseline_toml(entries))

    return _write


@pytest.fixture
def offender(write_lines):
    """Write ``OFFENDER``, one line over the source limit, and return its path."""
    write_lines(OFFENDER, SOURCE_LIMIT + 1)
    return OFFENDER


@pytest.fixture
def clean_tree(write_lines):
    """Write a source file exactly at the source limit, so the tree complies."""
    write_lines("src/ok.py", SOURCE_LIMIT)


@pytest.fixture
def failing_stderr(tmp_path, capsys):
    """Return a helper that runs the check on ``tmp_path``, which must fail.

    The helper returns everything the check wrote to stderr.
    """

    def _run():
        with pytest.raises(SystemExit):
            file_length.check_file_lengths(tmp_path)
        return capsys.readouterr().err

    return _run


class TestCountLines:
    """Tests for ``file_length._count_lines``: ``wc -l`` semantics."""

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            pytest.param(b"a\nb\nc\n", 3, id="terminated-lines"),
            pytest.param(b"a\nb\nc", 2, id="unterminated-final-line"),
            pytest.param(b"a\r\nb\r\n", 2, id="crlf-counts-once"),
            pytest.param(b"", 0, id="empty"),
            pytest.param(b"\n\n", 2, id="blank-lines"),
            pytest.param(b"\xff\xfe\n", 1, id="undecodable-bytes"),
        ],
    )
    def test_counts_newline_bytes(self, tmp_path, content, expected):
        path = tmp_path / "mod.py"
        path.write_bytes(content)
        assert file_length._count_lines(path) == expected


class TestSplitAdvice:
    """Tests for ``file_length._split_advice``: advice derived from the path."""

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            pytest.param(
                "tests/scaler/test_autoscaler.py",
                "Split it into a feature-based test package that mirrors the "
                "source layout (tests/scaler/autoscaler/test_<feature>.py)",
                id="test-prefix-package",
            ),
            pytest.param(
                "tests/scaler/test_autoscaler.py",
                "put fixtures that more than one of the new modules uses in "
                "tests/scaler/autoscaler/conftest.py.",
                id="test-prefix-conftest",
            ),
            pytest.param(
                "tests/foo_test.py",
                "(tests/foo/test_<feature>.py)",
                id="test-suffix-package",
            ),
            pytest.param(
                "conformance_tests/src/conformance_tests/test_api.py",
                "(conformance_tests/src/conformance_tests/api/test_<feature>.py)",
                id="conformance-tests-package",
            ),
            pytest.param(
                "tests/scaler/conftest.py",
                "Split it by moving each fixture into the conftest.py of the "
                "subpackage whose tests use it "
                "(tests/scaler/<subpackage>/conftest.py)",
                id="conftest",
            ),
            pytest.param(
                "tests/scaler/conftest.py",
                "keeping here only the fixtures that test modules beside it, or "
                "tests in more than one subpackage, use.",
                id="conftest-keeps-shared-fixtures",
            ),
            pytest.param(
                "tests/scaler/__init__.py",
                "Split it by responsibility into modules of its package "
                "(tests/scaler/)",
                id="test-package-init",
            ),
            pytest.param(
                "tests/scenario_harness.py",
                "Split it by responsibility into sibling modules or a package "
                "(tests/scenario_harness/)",
                id="test-helper",
            ),
            pytest.param(
                "src/foo_test.py",
                "Split it by responsibility into sibling modules or a package "
                "(src/foo_test/)",
                id="test-named-source-file",
            ),
            pytest.param(
                "notification_common/scaler/autoscaler.py",
                "Split it by responsibility into sibling modules or a package "
                "(notification_common/scaler/autoscaler/)",
                id="source-file",
            ),
            pytest.param(
                "notification_common/scaler/__init__.py",
                "Split it by responsibility into modules of its package "
                "(notification_common/scaler/)",
                id="source-package-init",
            ),
            pytest.param(
                "notification_common/scaler/autoscaler.py",
                "re-export its public names from the original import path so "
                "existing imports keep working",
                id="source-re-export",
            ),
            pytest.param(
                "notification_common/scaler/autoscaler.py",
                "a test that patches a moved name must patch it in the module that "
                "now uses it, because patching the original path no longer reaches "
                "that code.",
                id="source-patch-target",
            ),
        ],
    )
    def test_advice_names_the_target(self, path, expected):
        assert expected in file_length._split_advice(path)


class TestCheckEntry:
    """Tests for ``file_length._check_entry``: the rule for one baseline entry."""

    def test_entry_equal_to_the_length_passes(self):
        lengths = {"tests/test_a.py": 1005}
        assert file_length._check_entry("tests/test_a.py", 1005, lengths) is None

    def test_grown_file_names_its_length_baseline_and_limit(self):
        message = file_length._check_entry(
            "tests/test_a.py", 1005, {"tests/test_a.py": 1010}
        )
        assert message.startswith(
            "tests/test_a.py: 1010 lines, over its baseline of 1005 (the limit "
            "for test files is 1000). A file in the baseline must not grow."
        )

    def test_grown_file_gets_split_advice(self):
        message = file_length._check_entry(
            "tests/test_a.py", 1005, {"tests/test_a.py": 1010}
        )
        assert "(tests/a/test_<feature>.py)" in message

    def test_shrunk_file_names_its_length_baseline_and_limit(self):
        message = file_length._check_entry("src/big.py", 700, {"src/big.py": 650})
        assert message.startswith(
            "src/big.py: 650 lines, under its baseline of 700 (the limit for "
            "source files is 600)."
        )

    def test_shrunk_file_gives_the_exact_number_to_write(self):
        message = file_length._check_entry("src/big.py", 700, {"src/big.py": 650})
        assert message.endswith(f"Lower its entry in {BASELINE_TABLE} to 650.")

    @pytest.mark.parametrize(
        ("path", "lines", "limit", "kind"),
        [
            ("src/mod.py", SOURCE_LIMIT, SOURCE_LIMIT, "source files"),
            ("tests/test_mod.py", TEST_LIMIT, TEST_LIMIT, "test files"),
            ("tests/test_mod.py", 700, TEST_LIMIT, "test files"),
        ],
    )
    def test_file_within_its_limit_must_be_removed(self, path, lines, limit, kind):
        message = file_length._check_entry(path, 1500, {path: lines})
        assert message == (
            f"{path}: {lines} lines, within the {limit}-line limit for {kind}. "
            f"Remove its entry from {BASELINE_TABLE}."
        )

    def test_unknown_path_must_be_removed(self):
        message = file_length._check_entry("gone.py", 700, {})
        assert message == (
            f"gone.py: listed in {BASELINE_TABLE}, but the check covers no such "
            "file (moved or deleted, generated or in an excluded directory, or "
            "not a path relative to the project root with forward slashes). "
            "Remove its entry."
        )


class TestReadBaseline:
    """Tests for ``file_length._read_baseline``: the baseline and its errors."""

    def test_missing_pyproject_means_no_baseline(self, tmp_path):
        assert file_length._read_baseline(tmp_path) == (None, [])

    def test_pyproject_without_the_table_means_no_baseline(
        self, tmp_path, write_pyproject
    ):
        write_pyproject('[tool.notification-common.attributions]\nextra = ["x"]\n')
        assert file_length._read_baseline(tmp_path) == (None, [])

    def test_empty_table_means_no_baseline(self, tmp_path, write_baseline):
        write_baseline({})
        assert file_length._read_baseline(tmp_path) == (None, [])

    def test_valid_table_is_returned(self, tmp_path, write_baseline):
        write_baseline({"src/big.py": 700, "tests/test_a.py": 1200})
        expected = {"src/big.py": 700, "tests/test_a.py": 1200}
        assert file_length._read_baseline(tmp_path) == (expected, [])

    @pytest.mark.parametrize(
        ("value", "shown"),
        [
            pytest.param('"700"', "'700'", id="string"),
            pytest.param("700.0", "700.0", id="float"),
            pytest.param("true", "True", id="bool"),
            pytest.param("0", "0", id="zero"),
            pytest.param("-5", "-5", id="negative"),
            pytest.param("{ lines = 700 }", "{'lines': 700}", id="table"),
        ],
    )
    def test_invalid_value_is_a_configuration_error(
        self, tmp_path, write_pyproject, value, shown
    ):
        write_pyproject(f'{BASELINE_TABLE}\n"src/big.py" = {value}\n')
        _, errors = file_length._read_baseline(tmp_path)
        assert [error.message for error in errors] == [
            f'pyproject.toml: {BASELINE_TABLE} entry "src/big.py" must be a '
            f"positive whole number of lines, not {shown}."
        ]

    def test_invalid_value_is_left_out_of_the_baseline(self, tmp_path, write_pyproject):
        write_pyproject(f'{BASELINE_TABLE}\n"src/big.py" = 0\n"src/ok.py" = 700\n')
        baseline, _ = file_length._read_baseline(tmp_path)
        assert baseline == {"src/ok.py": 700}

    def test_flat_form_is_a_configuration_error(self, tmp_path, write_pyproject):
        write_pyproject('[tool.notification-common.file-length]\n"src/big.py" = 700\n')
        _, errors = file_length._read_baseline(tmp_path)
        assert [error.message for error in errors] == [
            "pyproject.toml: [tool.notification-common.file-length] allows only a "
            '"baseline" table, not "src/big.py".'
        ]

    def test_unknown_key_beside_a_baseline_keeps_the_baseline(
        self, tmp_path, write_pyproject
    ):
        write_pyproject(
            "[tool.notification-common.file-length]\nlimit = 900\n"
            f'{BASELINE_TABLE}\n"src/big.py" = 700\n'
        )
        baseline, _ = file_length._read_baseline(tmp_path)
        assert baseline == {"src/big.py": 700}

    def test_file_length_that_is_not_a_table_is_an_error(
        self, tmp_path, write_pyproject
    ):
        write_pyproject("[tool.notification-common]\nfile-length = 5\n")
        _, errors = file_length._read_baseline(tmp_path)
        assert [error.message for error in errors] == [
            "pyproject.toml: [tool.notification-common.file-length] must be a "
            "table, not 5."
        ]

    def test_baseline_that_is_not_a_table_is_an_error(self, tmp_path, write_pyproject):
        write_pyproject("[tool.notification-common.file-length]\nbaseline = 3\n")
        _, errors = file_length._read_baseline(tmp_path)
        assert [error.message for error in errors] == [
            f"pyproject.toml: {BASELINE_TABLE} must be a table, not 3."
        ]

    def test_malformed_pyproject_raises(self, tmp_path, write_pyproject):
        write_pyproject("[tool.notification-common.file-length.baseline\n")
        with pytest.raises(tomllib.TOMLDecodeError):
            file_length._read_baseline(tmp_path)


class TestFindViolations:
    """Tests for ``file_length.find_violations``: the scan of a project tree."""

    def test_empty_project_has_no_violations(self, tmp_path):
        assert file_length.find_violations(tmp_path) == []

    @pytest.mark.parametrize(
        ("path", "lines"),
        [
            pytest.param("src/mod.py", SOURCE_LIMIT, id="source-at-limit"),
            pytest.param("mod.py", SOURCE_LIMIT, id="source-at-root"),
            pytest.param("tests/test_mod.py", TEST_LIMIT, id="test-at-limit"),
            pytest.param("tests/test_mod.py", 700, id="test-over-source-limit"),
            pytest.param("x/tests/test_y.py", TEST_LIMIT, id="nested-tests"),
            pytest.param(
                "conformance_tests/src/conformance_tests/test_x.py",
                TEST_LIMIT,
                id="conformance-tests",
            ),
            pytest.param(
                "helm/chart/files/tests/test_z.py", TEST_LIMIT, id="deep-tests"
            ),
            pytest.param("tests/conftest.py", TEST_LIMIT, id="test-conftest"),
        ],
    )
    def test_file_within_its_limit_passes(self, tmp_path, write_lines, path, lines):
        write_lines(path, lines)
        assert file_length.find_violations(tmp_path) == []

    @pytest.mark.parametrize(
        ("path", "lines"),
        [
            pytest.param("src/mod.py", SOURCE_LIMIT + 1, id="source"),
            pytest.param("tests/test_mod.py", TEST_LIMIT + 1, id="tests"),
            pytest.param("x/tests/test_y.py", TEST_LIMIT + 1, id="nested-tests"),
            pytest.param(
                "conformance_tests/test_x.py", TEST_LIMIT + 1, id="conformance"
            ),
            pytest.param(
                "pkg/test_tools/x.py", SOURCE_LIMIT + 1, id="test-tools-is-source"
            ),
            pytest.param("src/tests.py", SOURCE_LIMIT + 1, id="file-named-tests"),
            pytest.param("src/stub.pyi", SOURCE_LIMIT + 1, id="hand-written-pyi"),
            pytest.param("pkg/pb2_helpers.py", SOURCE_LIMIT + 1, id="pb2-helpers"),
            pytest.param("nvidia/x.py", SOURCE_LIMIT + 1, id="nvidia-not-exempt"),
            pytest.param(
                "conformance_tests/src/nvidia/x.py",
                TEST_LIMIT + 1,
                id="nested-nvidia-not-exempt",
            ),
            pytest.param("builder/x.py", SOURCE_LIMIT + 1, id="near-pruned-name"),
            pytest.param("my.venv/x.py", SOURCE_LIMIT + 1, id="venv-not-a-prefix"),
        ],
    )
    def test_file_one_line_over_its_limit_fails(
        self, tmp_path, write_lines, path, lines
    ):
        write_lines(path, lines)
        assert violation_paths(tmp_path) == [path]

    def test_source_message_names_the_path_length_and_limit(self, tmp_path, offender):
        (message,) = violation_messages(tmp_path)
        assert message.startswith(
            "src/big.py: 601 lines, over the 600-line limit for source files. "
            "Split it by responsibility"
        )

    def test_test_message_names_the_path_length_and_limit(self, tmp_path, write_lines):
        write_lines("tests/scaler/test_big.py", TEST_LIMIT + 1)
        (message,) = violation_messages(tmp_path)
        assert message.startswith(
            "tests/scaler/test_big.py: 1001 lines, over the 1000-line limit for "
            "test files. Split it into a feature-based test package"
        )

    @pytest.mark.parametrize(
        "path",
        [
            *[f"src/{name}" for name in GENERATED_NAMES],
            "nvidia/omniverse/discovery/v2alpha/x_pb2.py",
            "conformance_tests/src/nvidia/x_pb2_grpc.py",
        ],
    )
    def test_generated_file_is_exempt(self, tmp_path, write_lines, path):
        write_lines(path, 5000)
        assert file_length.find_violations(tmp_path) == []

    @pytest.mark.parametrize(
        "path",
        # ``src/py`` has no dot, so only a ``.py`` suffix match leaves it out.
        ["src/notes.txt", "src/data.json", "src/mod.pyc", "src/mod.pyx", "src/py"],
    )
    def test_non_python_file_is_ignored(self, tmp_path, write_lines, path):
        write_lines(path, 5000)
        assert file_length.find_violations(tmp_path) == []

    @pytest.mark.parametrize("name", PRUNED_DIR_NAMES + PRUNED_PATTERN_NAMES)
    @pytest.mark.parametrize("parent", ["", "pkg/sub/"])
    def test_pruned_directory_is_skipped(self, tmp_path, write_lines, parent, name):
        write_lines(f"{parent}{name}/big.py", 5000)
        assert file_length.find_violations(tmp_path) == []

    def test_directory_holding_pyvenv_cfg_is_skipped(self, tmp_path, write_lines):
        write_lines("anyenv/pyvenv.cfg", 1)
        write_lines("anyenv/lib/python3.12/site-packages/big.py", 5000)
        assert file_length.find_violations(tmp_path) == []

    @pytest.mark.parametrize("git_entry", ["file", "directory"])
    def test_nested_repository_is_skipped(
        self, tmp_path, write_py, write_lines, git_entry
    ):
        if git_entry == "file":
            write_py("vendor/sub/.git", "gitdir: ../../.git/modules/sub\n")
        else:
            write_py("vendor/sub/.git/HEAD", "ref: refs/heads/main\n")
        write_lines("vendor/sub/tools/big.py", 5000)
        assert file_length.find_violations(tmp_path) == []

    def test_root_holding_git_and_pyvenv_cfg_is_still_scanned(
        self, tmp_path, write_py, offender
    ):
        write_py(".git/HEAD", "ref: refs/heads/main\n")
        write_py("pyvenv.cfg", "home = /usr/bin\n")
        assert violation_paths(tmp_path) == [OFFENDER]

    @pytest.mark.parametrize("ancestor", ["tests", "conformance_tests", "build"])
    def test_root_ancestors_do_not_change_the_result(
        self, tmp_path, write_lines, ancestor
    ):
        write_lines(f"{ancestor}/project/pkg/mod.py", SOURCE_LIMIT + 1)
        assert violation_paths(tmp_path / ancestor / "project") == ["pkg/mod.py"]

    def test_symlinked_directory_is_not_followed(self, tmp_path, write_lines):
        write_lines("outside/big.py", 5000)
        root = tmp_path / "project"
        root.mkdir()
        (root / "link").symlink_to(tmp_path / "outside", target_is_directory=True)
        assert file_length.find_violations(root) == []

    def test_flake8_exclude_is_not_consulted(self, tmp_path, write_py, write_lines):
        write_py(".flake8", "[flake8]\nexclude = conformance_tests\n")
        write_lines("conformance_tests/test_x.py", TEST_LIMIT + 1)
        assert violation_paths(tmp_path) == ["conformance_tests/test_x.py"]

    def test_unreadable_file_raises(self, tmp_path):
        # A dangling symlink is listed as a file but cannot be read, whoever
        # runs the test.
        (tmp_path / "gone.py").symlink_to(tmp_path / "missing.py")
        with pytest.raises(OSError):
            file_length.find_violations(tmp_path)

    def test_unlistable_directory_raises(self, tmp_path, write_lines, mocker):
        # A chmod-based test would pass vacuously as root, which CI's python
        # images run as, so the listing itself is made to fail. Python 3.12's
        # ``Path.walk`` and 3.14's ``os.walk`` both list through ``os.scandir``.
        write_lines("locked/mod.py", 1)
        real_scandir = os.scandir

        def _scandir(path="."):
            if os.path.basename(os.fspath(path)) == "locked":
                raise PermissionError(13, "Permission denied", os.fspath(path))
            return real_scandir(path)

        mocker.patch.object(os, "scandir", side_effect=_scandir)
        with pytest.raises(PermissionError):
            file_length.find_violations(tmp_path)

    def test_violations_are_sorted_by_path(self, tmp_path, write_lines):
        for path in ["tests/test_b.py", "a/z.py", "tests/test_a.py", "b.py"]:
            write_lines(path, TEST_LIMIT + 1)
        expected = ["a/z.py", "b.py", "tests/test_a.py", "tests/test_b.py"]
        assert violation_paths(tmp_path) == expected

    @pytest.mark.parametrize(
        "pyproject",
        [
            pytest.param(None, id="no-pyproject"),
            pytest.param("[project]\nname = 'x'\n", id="no-table"),
            pytest.param(f"{BASELINE_TABLE}\n", id="empty-table"),
        ],
    )
    def test_no_baseline_leaves_an_offender_failing(
        self, tmp_path, write_pyproject, offender, pyproject
    ):
        if pyproject is not None:
            write_pyproject(pyproject)
        assert violation_paths(tmp_path) == [OFFENDER]

    def test_entry_equal_to_the_length_passes(self, tmp_path, write_baseline, offender):
        write_baseline({OFFENDER: SOURCE_LIMIT + 1})
        assert file_length.find_violations(tmp_path) == []

    @pytest.mark.parametrize(
        ("recorded", "lines"),
        [
            pytest.param(1005, 1010, id="grew"),
            pytest.param(1010, 1005, id="shrank-still-over"),
            pytest.param(1010, TEST_LIMIT, id="now-within-limit"),
        ],
    )
    def test_entry_not_equal_to_the_length_fails(
        self, tmp_path, write_baseline, write_lines, recorded, lines
    ):
        write_lines("tests/test_a.py", lines)
        write_baseline({"tests/test_a.py": recorded})
        assert violation_paths(tmp_path) == ["tests/test_a.py"]

    @pytest.mark.parametrize(
        ("key", "exists"),
        [
            pytest.param("src/gone.py", False, id="nonexistent"),
            pytest.param("src/x_pb2.py", True, id="generated"),
            pytest.param(".venv/big.py", True, id="pruned"),
        ],
    )
    def test_entry_for_no_checked_file_fails(
        self, tmp_path, write_baseline, write_lines, key, exists
    ):
        if exists:
            write_lines(key, 5000)
        write_baseline({key: 5000})
        assert violation_paths(tmp_path) == [key]

    def test_dot_slash_key_fails_and_so_does_its_file(
        self, tmp_path, write_baseline, offender
    ):
        write_baseline({f"./{OFFENDER}": SOURCE_LIMIT + 1})
        assert violation_paths(tmp_path) == [f"./{OFFENDER}", OFFENDER]

    def test_invalidly_listed_file_is_checked_as_unlisted(
        self, tmp_path, write_pyproject, offender
    ):
        write_pyproject(f'{BASELINE_TABLE}\n"{OFFENDER}" = true\n')
        assert violation_paths(tmp_path) == ["pyproject.toml", OFFENDER]

    def test_configuration_errors_come_before_problems(
        self, tmp_path, write_pyproject, write_lines
    ):
        # "a.py" sorts before "pyproject.toml", so only a configuration-first
        # order puts the error ahead of it.
        write_lines("a.py", SOURCE_LIMIT + 1)
        write_pyproject("[tool.notification-common.file-length]\nlimit = 900\n")
        assert violation_paths(tmp_path) == ["pyproject.toml", "a.py"]


class TestTomlBasicString:
    """Tests for ``file_length._toml_basic_string``: TOML key escaping."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            pytest.param("src/mod.py", '"src/mod.py"', id="plain"),
            pytest.param('a"b.py', '"a\\"b.py"', id="quote"),
            pytest.param("a\\b.py", '"a\\\\b.py"', id="backslash"),
            pytest.param("a\tb.py", '"a\\u0009b.py"', id="tab"),
            pytest.param("a\x1fb.py", '"a\\u001Fb.py"', id="unit-separator"),
            pytest.param("a\x7fb.py", '"a\\u007Fb.py"', id="delete"),
            pytest.param("café.py", '"café.py"', id="non-ascii"),
        ],
    )
    def test_escapes_what_toml_requires(self, value, expected):
        assert file_length._toml_basic_string(value) == expected

    @pytest.mark.parametrize("value", ['a"b\\c\td\x7feé', "x\ny\rz"])
    def test_round_trips_through_tomllib(self, value):
        document = f"{file_length._toml_basic_string(value)} = 1\n"
        assert tomllib.loads(document) == {value: 1}


class TestFormatBaseline:
    """Tests for ``file_length.format_baseline``: the ``--print-baseline`` table."""

    @pytest.fixture
    def mixed_tree(self, clean_tree, write_lines, write_baseline):
        """Write two offenders beside exempt, within-limit and pruned files.

        A stale baseline is written too, which the table must ignore.
        """
        write_lines("tests/test_big.py", 1200)
        write_lines(OFFENDER, 650)
        write_lines("tests/test_ok.py", TEST_LIMIT)
        write_lines("src/x_pb2.py", 5000)
        write_lines(".venv/lib/big.py", 5000)
        write_lines("notes.txt", 5000)
        write_baseline({OFFENDER: 999, "src/gone.py": 700})

    def test_table_lists_exactly_the_offenders(self, tmp_path, mixed_tree):
        table = tomllib.loads(file_length.format_baseline(tmp_path))
        baseline = table["tool"]["notification-common"]["file-length"]["baseline"]
        assert baseline == {OFFENDER: 650, "tests/test_big.py": 1200}

    def test_table_is_the_header_then_sorted_entries(self, tmp_path, mixed_tree):
        assert file_length.format_baseline(tmp_path) == (
            f'{BASELINE_TABLE}\n"{OFFENDER}" = 650\n"tests/test_big.py" = 1200\n'
        )

    def test_printed_table_clears_the_check(
        self, tmp_path, write_lines, write_pyproject, offender
    ):
        write_lines("tests/test_big.py", 1200)
        write_pyproject(file_length.format_baseline(tmp_path))
        assert file_length.find_violations(tmp_path) == []

    def test_escaped_key_matches_its_file(self, tmp_path, write_lines, write_pyproject):
        name = 'odd"na\\me\tx.py'
        write_lines(name, SOURCE_LIMIT + 1)
        write_pyproject(file_length.format_baseline(tmp_path))
        assert file_length.find_violations(tmp_path) == []

    def test_no_offender_gives_an_empty_string(self, tmp_path, clean_tree):
        assert file_length.format_baseline(tmp_path) == ""


class TestCheckFileLengths:
    """Tests for ``file_length.check_file_lengths``: the runner lint calls."""

    def test_clean_tree_returns_none(self, tmp_path, clean_tree):
        assert file_length.check_file_lengths(tmp_path) is None

    def test_clean_tree_prints_nothing(self, tmp_path, clean_tree, capsys):
        file_length.check_file_lengths(tmp_path)
        assert capsys.readouterr() == ("", "")

    def test_problem_exits_with_status_1(self, tmp_path, offender):
        with pytest.raises(SystemExit) as excinfo:
            file_length.check_file_lengths(tmp_path)
        assert excinfo.value.code == 1

    def test_problem_is_printed_to_stderr_under_the_header(
        self, offender, failing_stderr
    ):
        lines = failing_stderr().splitlines()
        assert lines[:2] == [
            "File-length check failed (limits: 600 lines for source files, 1000 "
            "for files in a tests/ or conformance_tests/ directory; generated "
            "protobuf code (*_pb2*.py/.pyi) is exempt):",
            "  src/big.py: 601 lines, over the 600-line limit for source files. "
            + file_length._split_advice(OFFENDER),
        ]

    def test_every_problem_is_printed(self, write_lines, failing_stderr):
        write_lines("a.py", SOURCE_LIMIT + 1)
        write_lines("tests/test_b.py", TEST_LIMIT + 1)
        problems = [
            line.split(":")[0]
            for line in failing_stderr().splitlines()
            if line.startswith("  ")
        ]
        assert problems == ["  a.py", "  tests/test_b.py"]

    def test_nothing_goes_to_stdout(self, tmp_path, offender, capsys):
        with pytest.raises(SystemExit):
            file_length.check_file_lengths(tmp_path)
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize(
        "pyproject",
        [
            pytest.param(None, id="no-pyproject"),
            pytest.param(f"{BASELINE_TABLE}\n", id="empty-table"),
        ],
    )
    def test_adoption_footer_appears_without_a_baseline(
        self, write_pyproject, offender, failing_stderr, pyproject
    ):
        if pyproject is not None:
            write_pyproject(pyproject)
        assert failing_stderr().endswith(f"\n\n{file_length.ADOPTION_FOOTER}\n")

    def test_adoption_footer_names_the_print_baseline_command(self):
        assert (
            "python -m notification_common.scripts.file_length --print-baseline"
            in file_length.ADOPTION_FOOTER
        )

    def test_adoption_footer_is_absent_with_a_baseline(
        self, write_lines, write_baseline, offender, failing_stderr
    ):
        write_lines("src/listed.py", 700)
        write_baseline({"src/listed.py": 700})
        assert "--print-baseline" not in failing_stderr()

    def test_adoption_footer_is_absent_for_baseline_problems_alone(
        self, write_baseline, offender, failing_stderr
    ):
        write_baseline({OFFENDER: 700})
        assert "--print-baseline" not in failing_stderr()

    def test_default_root_is_the_current_directory(
        self, tmp_path, offender, monkeypatch, capsys
    ):
        monkeypatch.chdir(tmp_path)
        with pytest.raises(SystemExit):
            file_length.check_file_lengths()
        assert f"  {OFFENDER}: 601 lines" in capsys.readouterr().err


class TestMain:
    """Tests for ``file_length.main``: the ``python -m`` command line."""

    @pytest.fixture(autouse=True)
    def in_project(self, tmp_path, monkeypatch):
        """Run each test from ``tmp_path``, the project root ``main`` reads."""
        monkeypatch.chdir(tmp_path)

    def test_no_flag_runs_the_check(self, offender):
        with pytest.raises(SystemExit) as excinfo:
            file_length.main([])
        assert excinfo.value.code == 1

    def test_no_flag_on_a_clean_tree_returns_none(self, clean_tree):
        assert file_length.main([]) is None

    def test_print_baseline_prints_the_table_to_stdout(
        self, tmp_path, offender, capsys
    ):
        file_length.main(["--print-baseline"])
        assert capsys.readouterr().out == file_length.format_baseline(tmp_path)

    def test_print_baseline_exits_zero_with_offenders(self, offender):
        assert file_length.main(["--print-baseline"]) is None

    def test_print_baseline_edits_nothing(self, tmp_path, write_baseline, offender):
        pyproject = write_baseline({"src/gone.py": 700})
        before = pyproject.read_bytes()
        file_length.main(["--print-baseline"])
        assert pyproject.read_bytes() == before

    def test_print_baseline_without_offenders_prints_no_table(self, clean_tree, capsys):
        file_length.main(["--print-baseline"])
        assert capsys.readouterr().out == ""

    def test_print_baseline_without_offenders_says_so_on_stderr(
        self, clean_tree, capsys
    ):
        file_length.main(["--print-baseline"])
        assert capsys.readouterr().err == (
            "No Python file is over its limit; no baseline is needed.\n"
        )


class TestModuleEntryPoint:
    """Tests for running ``python -m notification_common.scripts.file_length``."""

    def test_print_baseline_runs_as_a_module(
        self, tmp_path, offender, monkeypatch, mocker, capsys
    ):
        monkeypatch.chdir(tmp_path)
        mocker.patch.object(sys, "argv", ["file_length", "--print-baseline"])
        # Without this, runpy warns that the module is already imported; the
        # entry is restored after the test.
        monkeypatch.delitem(sys.modules, file_length.__name__)
        runpy.run_module(file_length.__name__, run_name="__main__")
        assert capsys.readouterr().out == f'{BASELINE_TABLE}\n"{OFFENDER}" = 601\n'
