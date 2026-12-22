# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The file-length check that the shared ``lint`` command runs.

The rule: a Python file (``*.py`` or ``*.pyi``) may have at most 600 lines, or
at most 1,000 lines when any directory in its path relative to the project
root is named ``tests`` or ``conformance_tests``, at any depth. Every other file
counts as source, including ``notification_common/test_tools/``. The limits are
fixed and cannot be changed per project.

A line is counted the way ``wc -l`` counts it: the number of newline bytes in
the file. A final line with no newline is not counted (black and flake8's W292
already require one), a CRLF line counts once, and nothing is decoded. A file
that cannot be read, or a directory the walk cannot list, raises, so lint fails
loudly rather than skipping it.

The project root is the current directory, the same scope as ``black .`` and
``flake8 .``. The walk does not follow symlinked directories, and prunes these
directories inside the root (never the root's own ancestors, so a checkout
under a directory called ``build`` or ``tests`` gets the same result):

- a fixed set of names at any depth (:data:`PRUNED_DIR_NAMES`), such as
  ``.git``, ``__pycache__``, ``build`` and ``dist``;
- any name that starts with ``.venv`` or ends with ``.egg-info``;
- any directory that holds a ``pyvenv.cfg``, which is a virtual environment
  under any name;
- any directory that holds a ``.git`` entry, which is a submodule or a nested
  repository.

Generated protobuf code is exempt by file name only: a file whose name ends
with ``_pb2.py``, ``_pb2.pyi``, ``_pb2_grpc.py`` or ``_pb2_grpc.pyi``. No
directory is exempt by its name, so a hand-written ``nvidia/x.py`` is checked
like any other file.

flake8's ``exclude`` is deliberately not read. A path a project excludes from
flake8 would escape the limit for good, with no record and no ratchet, which is
the permanent per-file opt-out this check exists to avoid. Services also exclude
``conformance_tests`` from flake8, the very tree the test limit names.

A project may list the files that were over a limit when it adopted the check in
a baseline table in its ``pyproject.toml``. Each key is a path relative to the
project root with forward slashes, exactly as the check prints it, and each
value is that file's length in lines::

    [tool.notification-common.file-length.baseline]
    "tests/scaler/test_autoscaler.py" = 3306

A missing ``pyproject.toml``, a missing table and an empty table all mean that
there is no baseline. An entry must record its file's exact current length: lint
fails when a listed file grows, when it shrinks (lower the entry to the number
the message gives), when it is within its limit, and when the key names no
checked file (remove the entry in those last two cases). So an entry can only
ever hold a file at its current over-limit length, and the table only shrinks.
``[tool.notification-common.file-length]`` allows only the ``baseline`` table,
and each value must be a positive whole number; anything else is a
configuration error that fails lint. The baseline is for adoption only: never
add a file to it, and remove the table once it is empty.

``python -m notification_common.scripts.file_length --print-baseline`` prints
the table for every file currently over its limit, ignoring any existing
baseline, and edits nothing. With no flag the module runs the check.

The scan (:func:`find_violations`) and the table formatter
(:func:`format_baseline`) are pure, so the tests drive them against temporary
project trees; :func:`check_file_lengths` is the runner that prints and exits.
"""

import argparse
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

SOURCE_LIMIT = 600
TEST_LIMIT = 1000

# A file gets the test limit when any directory in its path relative to the
# project root has one of these names.
TEST_DIR_NAMES = frozenset({"tests", "conformance_tests"})

CHECKED_SUFFIXES = (".py", ".pyi")

# Generated protobuf modules and stubs. A suffix match, so ``pb2_helpers.py`` is
# still checked.
GENERATED_SUFFIXES = ("_pb2.py", "_pb2.pyi", "_pb2_grpc.py", "_pb2_grpc.pyi")

# Directory names pruned at any depth inside the project root: version-control
# metadata, tool caches, virtual environments and build output.
PRUNED_DIR_NAMES = frozenset(
    {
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
    }
)

PYPROJECT = "pyproject.toml"
CONFIG_TABLE = "[tool.notification-common.file-length]"
BASELINE_TABLE = "[tool.notification-common.file-length.baseline]"

FAILURE_HEADER = (
    f"File-length check failed (limits: {SOURCE_LIMIT} lines for source files, "
    f"{TEST_LIMIT} for files in a tests/ or conformance_tests/ directory; "
    "generated protobuf code (*_pb2*.py/.pyi) is exempt):"
)

ADOPTION_FOOTER = (
    "If these files were over the limit before this project adopted the check, "
    "list them in a baseline instead: python -m "
    "notification_common.scripts.file_length --print-baseline prints the table "
    "to add to pyproject.toml. The baseline is for adoption only; split any file "
    "that passes the limit later."
)

NO_BASELINE_NEEDED = "No Python file is over its limit; no baseline is needed."


@dataclass(frozen=True)
class Violation:
    """One problem the check reports.

    Attributes:
        path: The file the problem is about, relative to the project root with
            forward slashes, or ``pyproject.toml`` for a configuration error.
        message: The full message, starting with the path.
    """

    path: str
    message: str


def _is_pruned(directory: Path) -> bool:
    """Return whether the walk skips ``directory``, a directory inside the root."""
    name = directory.name
    return (
        name in PRUNED_DIR_NAMES
        or name.startswith(".venv")
        or name.endswith(".egg-info")
        or (directory / "pyvenv.cfg").exists()
        or (directory / ".git").exists()
    )


def _is_checked(name: str) -> bool:
    """Return whether a file with this name is subject to the limits."""
    return name.endswith(CHECKED_SUFFIXES) and not name.endswith(GENERATED_SUFFIXES)


def _raise(error: OSError) -> None:
    """Re-raise a walk error, so lint fails rather than skipping a directory."""
    raise error


def _count_lines(path: Path) -> int:
    """Return the number of newline bytes in ``path``, as ``wc -l`` counts."""
    return path.read_bytes().count(b"\n")


def _checked_files(root: Path) -> dict[str, int]:
    """Return every checked file under ``root``, mapped to its line count.

    Keys are paths relative to ``root`` with forward slashes. Pruning compares
    only the names of directories inside ``root``, never its ancestors.
    """
    lengths: dict[str, int] = {}
    # ``Path.walk`` skips a directory it cannot list unless ``on_error`` raises,
    # which would silently drop every file under it from the check.
    for dirpath, dirnames, filenames in root.walk(on_error=_raise):
        # Pruning ``dirnames`` in place stops the top-down walk from descending.
        dirnames[:] = [name for name in dirnames if not _is_pruned(dirpath / name)]
        for name in filenames:
            if _is_checked(name):
                path = dirpath / name
                lengths[path.relative_to(root).as_posix()] = _count_lines(path)
    return lengths


def _is_test_file(path: str) -> bool:
    """Return whether the test limit applies to ``path``, a relative path."""
    return not TEST_DIR_NAMES.isdisjoint(PurePosixPath(path).parent.parts)


def _limit(path: str) -> int:
    return TEST_LIMIT if _is_test_file(path) else SOURCE_LIMIT


def _kind(path: str) -> str:
    return "test files" if _is_test_file(path) else "source files"


def _split_advice(path: str) -> str:
    """Return how to split ``path``, with the target package derived from it."""
    file = PurePosixPath(path)
    # Only a test module (named test_*.py or *_test.py, pytest's default
    # python_files patterns) splits into a test package; any other file under a
    # test directory (a conftest.py, an __init__.py or a helper) gets the advice
    # below.
    if _is_test_file(path) and (
        file.stem.startswith("test_") or file.stem.endswith("_test")
    ):
        if file.stem.startswith("test_"):
            package = file.parent / file.stem.removeprefix("test_")
        else:
            package = file.parent / file.stem.removesuffix("_test")
        return (
            "Split it into a feature-based test package that mirrors the source "
            f"layout ({package}/test_<feature>.py), and put fixtures that more "
            f"than one of the new modules uses in {package}/conftest.py."
        )
    if file.name == "conftest.py":
        return (
            "Split it by moving each fixture into the conftest.py of the "
            f"subpackage whose tests use it ({file.parent}/<subpackage>/"
            "conftest.py), keeping here only the fixtures that test modules beside "
            "it, or tests in more than one subpackage, use."
        )
    if file.stem == "__init__":
        target = f"modules of its package ({file.parent}/)"
    else:
        target = f"sibling modules or a package ({file.parent / file.stem}/)"
    return (
        f"Split it by responsibility into {target}, and re-export its public "
        "names from the original import path so existing imports keep working; "
        "a test that patches a moved name must patch it in the module that now "
        "uses it, because patching the original path no longer reaches that code."
    )


def _read_baseline(root: Path) -> tuple[dict[str, int] | None, list[Violation]]:
    """Read the baseline table from ``root``'s ``pyproject.toml``.

    Returns:
        The valid entries, or ``None`` when the project has no baseline (no
        ``pyproject.toml``, no table, an empty table, or a ``file-length`` or
        ``baseline`` value that is not a table), and the configuration errors.
        An invalid entry is reported and left out, so its file is checked as if
        it were not listed.
    """
    pyproject = root / PYPROJECT
    if not pyproject.exists():
        return None, []
    config = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    section = config.get("tool", {}).get("notification-common", {})
    if "file-length" not in section:
        return None, []

    errors: list[Violation] = []

    def error(message: str) -> None:
        errors.append(Violation(PYPROJECT, f"{PYPROJECT}: {message}"))

    file_length = section["file-length"]
    if not isinstance(file_length, dict):
        error(f"{CONFIG_TABLE} must be a table, not {file_length!r}.")
        return None, errors
    for key in sorted(file_length.keys() - {"baseline"}):
        error(f'{CONFIG_TABLE} allows only a "baseline" table, not "{key}".')

    table = file_length.get("baseline", {})
    if not isinstance(table, dict):
        error(f"{BASELINE_TABLE} must be a table, not {table!r}.")
        return None, errors
    if not table:
        return None, errors

    baseline: dict[str, int] = {}
    for key, value in table.items():
        # ``bool`` is a subclass of ``int``, so ``true`` must be ruled out
        # explicitly.
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            baseline[key] = value
        else:
            error(
                f'{BASELINE_TABLE} entry "{key}" must be a positive whole number '
                f"of lines, not {value!r}."
            )
    return baseline, errors


def _check_entry(path: str, recorded: int, lengths: dict[str, int]) -> str | None:
    """Return the problem with one baseline entry, or ``None`` if it matches."""
    if path not in lengths:
        return (
            f"{path}: listed in {BASELINE_TABLE}, but the check covers no such "
            "file (moved or deleted, generated or in an excluded directory, or "
            "not a path relative to the project root with forward slashes). "
            "Remove its entry."
        )
    lines, limit, kind = lengths[path], _limit(path), _kind(path)
    if lines <= limit:
        return (
            f"{path}: {lines} lines, within the {limit}-line limit for {kind}. "
            f"Remove its entry from {BASELINE_TABLE}."
        )
    if lines > recorded:
        return (
            f"{path}: {lines} lines, over its baseline of {recorded} (the limit "
            f"for {kind} is {limit}). A file in the baseline must not grow. "
            f"{_split_advice(path)}"
        )
    if lines < recorded:
        return (
            f"{path}: {lines} lines, under its baseline of {recorded} (the limit "
            f"for {kind} is {limit}). Lower its entry in {BASELINE_TABLE} to "
            f"{lines}."
        )
    return None


def _scan(root: Path) -> tuple[list[Violation], bool]:
    """Return the violations under ``root`` and whether to add the adoption footer.

    The footer applies when the project has no baseline and at least one file
    is over its limit.
    """
    lengths = _checked_files(root)
    baseline, errors = _read_baseline(root)
    entries = baseline or {}

    problems: list[Violation] = []
    for path, recorded in entries.items():
        message = _check_entry(path, recorded, lengths)
        if message is not None:
            problems.append(Violation(path, message))

    unlisted_over_limit = False
    for path, lines in lengths.items():
        limit = _limit(path)
        if lines > limit and path not in entries:
            unlisted_over_limit = True
            problems.append(
                Violation(
                    path,
                    f"{path}: {lines} lines, over the {limit}-line limit for "
                    f"{_kind(path)}. {_split_advice(path)}",
                )
            )

    problems.sort(key=lambda violation: violation.path)
    return errors + problems, baseline is None and unlisted_over_limit


def find_violations(root: Path) -> list[Violation]:
    """Return every file-length problem in the project at ``root``.

    Configuration errors in the baseline come first, then the problems sorted by
    path. Pure: no printing and no process exit.
    """
    return _scan(root)[0]


def _toml_basic_string(value: str) -> str:
    """Return ``value`` as a TOML basic string, escaping what TOML requires."""
    escaped = []
    for char in value:
        if char in ('"', "\\"):
            escaped.append("\\" + char)
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            escaped.append(f"\\u{ord(char):04X}")
        else:
            escaped.append(char)
    return '"' + "".join(escaped) + '"'


def format_baseline(root: Path) -> str:
    """Return the baseline table for every file under ``root`` over its limit.

    Any existing baseline is ignored. Returns an empty string when no file is
    over its limit. Pure: no printing and no file is written.
    """
    over_limit = {
        path: lines
        for path, lines in sorted(_checked_files(root).items())
        if lines > _limit(path)
    }
    if not over_limit:
        return ""
    entries = "".join(
        f"{_toml_basic_string(path)} = {lines}\n" for path, lines in over_limit.items()
    )
    return f"{BASELINE_TABLE}\n{entries}"


def check_file_lengths(root: Path | None = None) -> None:
    """CLI runner: check the project and exit non-zero on any problem.

    Args:
        root: The project root. Defaults to the current directory.

    Prints every problem to stderr and raises ``SystemExit(1)`` so the
    enclosing ``lint`` command fails. Silent when the project complies.
    """
    violations, show_footer = _scan(Path.cwd() if root is None else root)
    if not violations:
        return
    print(FAILURE_HEADER, file=sys.stderr)
    for violation in violations:
        print(f"  {violation.message}", file=sys.stderr)
    if show_footer:
        print(f"\n{ADOPTION_FOOTER}", file=sys.stderr)
    sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    """Run the check, or print a baseline table, for the current directory."""
    parser = argparse.ArgumentParser(
        prog="python -m notification_common.scripts.file_length",
        description=(
            "Check that no Python file is over its length limit: "
            f"{SOURCE_LIMIT} lines for source files, {TEST_LIMIT} for files in a "
            "tests/ or conformance_tests/ directory."
        ),
    )
    parser.add_argument(
        "--print-baseline",
        action="store_true",
        help=(
            f"print the {BASELINE_TABLE} table for every file currently over its "
            "limit, ignoring any existing baseline, to add to pyproject.toml when "
            "adopting the check; prints the table and edits nothing"
        ),
    )
    args = parser.parse_args(argv)
    if not args.print_baseline:
        check_file_lengths()
        return
    table = format_baseline(Path.cwd())
    if table:
        print(table, end="")
    else:
        print(NO_BASELINE_NEEDED, file=sys.stderr)


if __name__ == "__main__":
    main()
