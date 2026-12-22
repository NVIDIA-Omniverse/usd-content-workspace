# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the archive_docs module."""

import pytest

from notification_common.scripts.archive_docs import (
    find_conditional_lines,
    find_unsupported_pages,
    select_docs_sources,
)
from tests.scripts.conftest import PNG_BYTES, write_file


@pytest.fixture
def root(tmp_path):
    """Return the guide's source directory, which no test has created yet."""
    return tmp_path / "guide-sources"


@pytest.fixture
def write_source(root):
    """Return a helper that writes a file, text or bytes, under ``root``.

    The helper takes a path relative to ``root`` and the content and returns
    the written path (see :func:`tests.scripts.conftest.write_file`).
    """

    def _write(relpath, content):
        return write_file(root, relpath, content)

    return _write


class TestSelectDocsSources:
    """Tests for the select_docs_sources function."""

    def test_returns_nothing_for_missing_root(self, root):
        """Test that a root that does not exist selects no pages and no assets."""
        assert select_docs_sources(root) == ([], [])

    def test_selects_pages_at_any_depth_except_readme(self, root, write_source):
        """Test that every Markdown file except a README.md is a page, sorted."""
        for relpath in (
            "index.md",
            "README.md",
            "guide/nested.md",
            "guide/README.md",
            "guide/deeper/leaf.md",
        ):
            write_source(relpath, "# Page\n")

        pages, _ = select_docs_sources(root)

        assert pages == [
            root / "guide" / "deeper" / "leaf.md",
            root / "guide" / "nested.md",
            root / "index.md",
        ]

    @pytest.mark.parametrize("name", ["Readme.md", "README.MD", "readme.md"])
    def test_excludes_readme_in_any_case(self, root, write_source, name):
        """Test that a README.md spelled in another case is not a page."""
        write_source("index.md", "# Page\n")
        write_source(name, "# Building the guide\n")

        pages, _ = select_docs_sources(root)

        assert pages == [root / "index.md"]

    @pytest.mark.parametrize("name", ["Notes.MD", "notes.Md"])
    def test_selects_page_with_upper_case_suffix(self, root, write_source, name):
        """Test that a Markdown file whose suffix is not lower case is a page."""
        page_path = write_source(name, "# Notes\n")

        pages, _ = select_docs_sources(root)

        assert pages == [page_path]

    @pytest.mark.parametrize(
        "page, text, asset",
        [
            pytest.param(
                "index.md", "![Flow](images/a.png)", "images/a.png", id="root-page"
            ),
            # Only the page-relative spelling matches here: the root-relative
            # one, guide/images/a.png, does not occur in the page.
            pytest.param(
                "guide/a/nested.md",
                "![Flow](../images/a.png)",
                "guide/images/a.png",
                id="nested-page-walking-up",
            ),
            pytest.param(
                "guide/nested.md",
                "![Flow](shots/a.png)",
                "guide/shots/a.png",
                id="nested-page-beside-it",
            ),
            pytest.param(
                "guide/nested.md",
                "The diagram is images/a.png in the guide.",
                "images/a.png",
                id="nested-page-root-relative",
            ),
        ],
    )
    def test_selects_referenced_asset(self, root, write_source, page, text, asset):
        """Test that a page referencing a file by a relative path selects it."""
        write_source(page, f"# Page\n\n{text}\n")
        asset_path = write_source(asset, PNG_BYTES)

        _, assets = select_docs_sources(root)

        assert assets == [asset_path]

    @pytest.mark.parametrize(
        "page, text",
        [
            pytest.param("index.md", "See a.png.", id="basename-only"),
            pytest.param("index.md", "No images here.", id="unreferenced"),
            pytest.param(
                "README.md", "![Flow](images/a.png)", id="referenced-by-readme-only"
            ),
        ],
    )
    def test_does_not_select_unreferenced_asset(self, root, write_source, page, text):
        """Test that a file no page references by a relative path is not selected."""
        write_source(page, f"# Page\n\n{text}\n")
        write_source("images/a.png", PNG_BYTES)

        _, assets = select_docs_sources(root)

        assert assets == []

    def test_never_selects_markdown_as_asset(self, root, write_source):
        """Test that linked Markdown files are never assets, whatever the case.

        The linked ``README.md`` is not a page either, and the linked
        ``Notes.MD`` is a page.
        """
        write_source(
            "index.md", "See [the build notes](README.md) and [notes](Notes.MD).\n"
        )
        write_source("README.md", "# Building the guide\n")
        write_source("Notes.MD", "# Notes\n")

        assert select_docs_sources(root) == (
            [root / "Notes.MD", root / "index.md"],
            [],
        )

    def test_sorts_assets(self, root, write_source):
        """Test that the assets are returned sorted, not in reference order."""
        write_source("index.md", "![B](images/b.png) ![A](images/a.png)\n")
        b_path = write_source("images/b.png", PNG_BYTES)
        a_path = write_source("images/a.png", PNG_BYTES)

        _, assets = select_docs_sources(root)

        assert assets == [a_path, b_path]

    def test_reads_page_that_is_not_utf8(self, root, write_source):
        """Test that a Latin-1 page is read for references rather than raising."""
        write_source("index.md", "Grüße: ![Flow](images/a.png)\n".encode("latin-1"))
        asset_path = write_source("images/a.png", PNG_BYTES)

        _, assets = select_docs_sources(root)

        assert assets == [asset_path]


class TestFindConditionalLines:
    """Tests for the find_conditional_lines function."""

    @pytest.mark.parametrize(
        "line",
        [
            pytest.param("#only internal", id="only-with-tag"),
            pytest.param("#endonly", id="endonly"),
            pytest.param("#only", id="only-alone"),
            pytest.param("   #only internal", id="indented-with-spaces"),
            pytest.param("\t#endonly", id="indented-with-tab"),
            pytest.param("#endonly   ", id="trailing-spaces"),
        ],
    )
    def test_finds_conditional_line(self, write_source, line):
        """Test that an #only or #endonly line is reported by its line number."""
        page = write_source("index.md", f"Intro\n{line}\nOutro\n")

        assert find_conditional_lines(page) == [2]

    @pytest.mark.parametrize(
        "line",
        [
            pytest.param("# Only receive events for this user", id="code-comment"),
            pytest.param("# only internal", id="space-after-hash"),
            pytest.param("#Only internal", id="capitalized"),
            pytest.param("#ENDONLY", id="upper-case"),
            pytest.param("#onlyinternal", id="no-separator"),
            pytest.param("#endonly-block", id="endonly-with-suffix"),
            pytest.param("##only internal", id="double-hash"),
            pytest.param("Use #only internal to hide text.", id="mid-line"),
        ],
    )
    def test_ignores_other_hash_lines(self, write_source, line):
        """Test that a line that only resembles a conditional line is ignored."""
        page = write_source("index.md", f"Intro\n{line}\nOutro\n")

        assert find_conditional_lines(page) == []

    def test_returns_every_line_in_order(self, write_source):
        """Test that each conditional line of a page is reported, in order."""
        page = write_source(
            "index.md",
            "#only internal\nSecret.\n#endonly\n#only beta\nPreview.\n#endonly",
        )

        assert find_conditional_lines(page) == [1, 3, 4, 6]

    def test_finds_line_with_crlf_ending(self, write_source):
        """Test that a page with Windows line endings still has its lines found."""
        page = write_source("index.md", b"Intro\r\n#endonly\r\nOutro\r\n")

        assert find_conditional_lines(page) == [2]

    def test_reads_page_that_is_not_utf8(self, write_source):
        """Test that a Latin-1 page is scanned rather than raising."""
        page = write_source("index.md", "Grüße\n#only internal\n".encode("latin-1"))

        assert find_conditional_lines(page) == [2]


class TestFindUnsupportedPages:
    """Tests for the find_unsupported_pages function."""

    def test_returns_nothing_for_missing_root(self, root):
        """Test that a root that does not exist has no unsupported pages."""
        assert find_unsupported_pages(root) == []

    def test_finds_rst_and_notebook_files_in_any_case_and_depth(
        self, root, write_source
    ):
        """Test that each .rst or .ipynb file is reported, sorted, referenced or not."""
        write_source("index.md", "See [the legacy page](legacy.rst).\n")
        legacy = write_source("legacy.rst", "Legacy\n======\n")
        tour = write_source("guide/Tour.IPYNB", "{}\n")
        old = write_source("guide/deeper/old.Rst", "Old\n===\n")

        assert find_unsupported_pages(root) == [tour, old, legacy]

    def test_ignores_markdown_and_assets(self, root, write_source):
        """Test that Markdown pages and other files are not reported."""
        write_source("index.md", "# Guide\n")
        write_source("README.md", "# Building the guide\n")
        write_source("images/a.png", PNG_BYTES)
        write_source("files/notes.txt", "rst and ipynb are mentioned here.\n")

        assert find_unsupported_pages(root) == []
