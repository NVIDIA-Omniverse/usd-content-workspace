# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Selection of the developer-guide sources that ``build_archive`` ships.

The API archive carries the guide as its authored sources, the Markdown pages
and the files they reference, taken from :data:`DOCS_SOURCE_ROOT` in the
``notification_protos`` submodule. It does not carry the rendered site: the
docs build injects theme assets that carry proprietary NVIDIA license text and
bundles third-party libraries without their notices, so shipping the build
output ships whatever the tooling adds. The rendered guide is published online
only.

Selecting by rule rather than copying the whole source tree keeps out the
files a reader of the archive should not get. A file named ``README.md``, in
any case, is the maintainers' note on building the guide, not a guide page. A
non-Markdown file ships only when a page references it, which matches what the
docs build itself publishes, so screenshots kept beside the pages for other
purposes stay out.

Pages are Markdown only. The docs build also renders reStructuredText and
notebook pages, but a page in either format would be left out of the archive
(a table of contents names a page without its suffix, so no page references
it as an asset). :func:`find_unsupported_pages` lets ``build_archive`` refuse
the build instead, so a page added in one of those formats cannot silently go
missing.

The sources ship as written. The docs build strips repo_docs conditional
blocks (an ``#only <tag>`` line through its ``#endonly`` line) when it renders,
so such a block can hold content meant for an internal edition only.
:func:`find_conditional_lines` lets ``build_archive`` refuse a page, or a
referenced text asset, that has one rather than ship that content raw.
"""

import re
from pathlib import Path

DOCS_SOURCE_ROOT = Path("notification_protos", "docs", "docs")
"""The guide's source directory, relative to the consuming service's root.

It matches ``docs_root`` in the submodule's ``docs/repo.toml``. It is a constant
rather than read from that file, so the archive reads no docs tooling file at
all; if the sources move, :func:`select_docs_sources` finds no pages and
``build_archive`` refuses the build.
"""

RASTER_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})
"""Suffixes, in lower case, of the referenced assets that may be binary.

A raster image never decodes as UTF-8, so ``build_archive`` exempts these
assets from its UTF-8 refusal while still scanning them for proprietary
license markers. The scan cannot read compressed text metadata, so
``build_archive`` walks every one of these assets whose bytes are a PNG, or
that is named ``.png``, and refuses one that carries any, or that is not a
well-formed PNG and so cannot be checked (see
:func:`~notification_common.scripts.license_markers.find_compressed_png_text`).
JPEG, GIF, WebP and BMP have no standard compressed text metadata. An ``.ico``
is left out of this set because it can embed PNG images, which the check does
not walk, so it is refused as not UTF-8 text. Every other asset, such as an
SVG, a PDF or a ``.docx``, must be UTF-8 text so that the marker scan sees all
of it.
"""

UNSUPPORTED_PAGE_SUFFIXES = frozenset({".rst", ".ipynb"})
"""Suffixes, in lower case, of page formats the docs build renders but the archive
does not ship (see :func:`find_unsupported_pages`)."""

_PAGE_SUFFIX = ".md"
"""The page suffix, in lower case; a file's suffix is compared ignoring case."""

_META_README_NAME = "readme.md"
"""The meta-README's name, in lower case; a file's name is compared ignoring case."""

_CONDITIONAL_LINE = re.compile(r"^\s*#(only|endonly)(\s|$)")
"""A repo_docs conditional line.

The match is case-sensitive and allows no space after ``#``, so a code-block
comment such as ``# Only receive events`` in a page is not taken for one.
"""


def _read_text(path: Path) -> str:
    """Return a file's text, replacing bytes that do not decode as UTF-8.

    Selection runs before ``build_archive`` refuses a page that is not UTF-8
    text, so it must read such a page without raising.
    """
    return path.read_bytes().decode("utf-8", errors="replace")


def select_docs_sources(root: Path) -> tuple[list[Path], list[Path]]:
    """Return the guide pages and the assets they reference under ``root``.

    Pages are every Markdown file under ``root``, at any depth, except files
    named ``README.md``. Both the ``.md`` suffix and the ``README.md`` name
    are matched ignoring case, so a ``Notes.MD`` is a page and a
    ``Readme.md`` is not. Assets are the other files under ``root`` that some
    page references: a file is an asset when its POSIX path, relative either to
    ``root`` or to the page's own directory, occurs anywhere in that page's
    text. A page at ``root`` that names ``images/a.png`` and a page in
    ``guide/`` that names ``../images/a.png`` both select ``images/a.png``; a
    page that names only ``a.png`` does not. A Markdown file is never an asset,
    so a ``README.md`` linked from a page still does not ship.

    Args:
        root: The guide's source directory, normally the consuming
            service's root joined with :data:`DOCS_SOURCE_ROOT`.

    Returns:
        ``(pages, assets)``, each sorted. Both are empty when ``root`` does not
        exist.
    """
    if not root.is_dir():
        return [], []
    files = sorted(p for p in root.rglob("*") if p.is_file())
    markdown = [p for p in files if p.suffix.lower() == _PAGE_SUFFIX]
    pages = [p for p in markdown if p.name.lower() != _META_README_NAME]
    candidates = [p for p in files if p.suffix.lower() != _PAGE_SUFFIX]
    referenced = set()
    for page in pages:
        text = _read_text(page)
        for candidate in candidates:
            spellings = (
                candidate.relative_to(root).as_posix(),
                candidate.relative_to(page.parent, walk_up=True).as_posix(),
            )
            if any(spelling in text for spelling in spellings):
                referenced.add(candidate)
    assets = [p for p in candidates if p in referenced]
    return pages, assets


def find_conditional_lines(page: Path) -> list[int]:
    """Return the line numbers of a page's repo_docs conditional lines.

    A conditional line is an ``#only <tag>`` or ``#endonly`` line, with
    optional leading whitespace (see the module docstring for why the archive
    refuses a page that has one).

    Args:
        page: The page, or the referenced text asset, to scan.

    Returns:
        The 1-based numbers of the matching lines, in ascending order. An empty
        list means the page has none.
    """
    lines = _read_text(page).split("\n")
    return [
        number
        for number, line in enumerate(lines, start=1)
        if _CONDITIONAL_LINE.match(line)
    ]


def find_unsupported_pages(root: Path) -> list[Path]:
    """Return the files under ``root`` in a page format the archive does not ship.

    A file is reported when its suffix, compared ignoring case, is in
    :data:`UNSUPPORTED_PAGE_SUFFIXES`, at any depth and whether or not a page
    references it (see the module docstring for why).

    Args:
        root: The guide's source directory.

    Returns:
        The matching files, sorted. The list is empty when ``root`` does not
        exist.
    """
    if not root.is_dir():
        return []
    return sorted(
        p
        for p in root.rglob("*")
        if p.is_file() and p.suffix.lower() in UNSUPPORTED_PAGE_SUFFIXES
    )
