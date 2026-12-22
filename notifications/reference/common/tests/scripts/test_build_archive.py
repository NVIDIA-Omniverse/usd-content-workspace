# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the build_archive module."""

import re
import shutil
import zipfile
import zlib

import pytest

from notification_common.scripts import build_archive
from notification_common.scripts.build_archive import (
    create_archive,
    get_project_info_from_pyproject,
    main,
)
from notification_common.scripts.license_markers import PROPRIETARY_LICENSE_MARKERS
from tests.scripts.conftest import PNG_BYTES, png_bytes, png_chunk, write_file

LICENSE_TEXT = "Apache License, Version 2.0 (from LICENSE)"
"""The content the mock project's ``LICENSE`` file is written with."""

LICENSE_TXT_TEXT = "Apache License, Version 2.0 (from LICENSE.txt)"
"""The content a test writes to ``LICENSE.txt``, distinct from LICENSE_TEXT."""

LATIN1_LICENSE_BYTES = "Apache-Lizenz, Version 2.0, für alle Dateien\n".encode(
    "latin-1"
)
"""License text in Latin-1, whose ``ü`` byte does not decode as UTF-8."""

PDF_BYTES = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"
"""A PDF header with its binary-marker comment, which does not decode as UTF-8."""

NOT_TEXT_PREFIX = (
    "Files that are not UTF-8 text and so cannot be scanned for proprietary "
    "license text: "
)
"""The text that introduces the refusal's list of files that are not UTF-8."""

DOCS_DIR = "notification_protos/docs"
"""The submodule's docs directory, which holds the docs tooling and the guide."""

GUIDE_DIR = f"{DOCS_DIR}/docs"
"""The guide's source directory, relative to the project root."""

INDEX_PAGE_TEXT = "# Guide\n\nThe event flow: ![Flow](images/used.png)\n"
"""The mock guide's root page, which references the one image that ships."""

NESTED_PAGE_TEXT = "# Nested page: Grüße\n\nBack to [the guide](../index.md).\n"
"""The mock guide's nested page, with non-ASCII text to pin its exact bytes."""

PAGE_LINE_COUNT = 3
"""The number of lines in each mock page, so an appended line is this plus one."""

EXPECTED_DOCS_MEMBERS = {
    "docs/index.md",
    "docs/guide/nested.md",
    "docs/images/used.png",
}
"""The archive's ``docs/`` members for the mock guide: its pages and used image."""


JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\xff\xd9"
"""A JPEG start and end, which is neither UTF-8 nor a PNG."""

ICO_BYTES = b"\x00\x00\x01\x00\x01\x00\x10\x10\x00\x00\x01\x00\x20\x00\xff\xfe"
"""An icon file header, which does not decode as UTF-8."""

ZTXT_PNG_BYTES = png_bytes(
    png_chunk(b"zTXt", b"Copyright\x00\x00" + zlib.compress(b"Terms"))
)
"""A well-formed PNG with a compressed ``zTXt`` text chunk."""

PNG_TEXT_PREFIX = (
    "PNG images whose text metadata cannot be scanned for proprietary license text: "
)
"""The text that introduces the refusal's list of PNGs that cannot be scanned."""

UNSUPPORTED_PAGES_PREFIX = "Guide pages in a format other than Markdown found at "
"""The text that introduces the refusal's list of non-Markdown pages."""


def _png_with_text_chunk(text):
    """Return a well-formed PNG with an uncompressed ``tEXt`` chunk of ``text``."""
    return png_bytes(png_chunk(b"tEXt", b"Copyright\x00" + text.encode()))


DOCS_TOOLING_DECOYS = {
    f"{DOCS_DIR}/repo.toml": (
        '[repo_docs]\nproject = "notification-api"\nversion = "1.0"\n'
        'docs_root = "docs"\n'
    ),
    f"{DOCS_DIR}/repo.sh": "#!/bin/bash\nexit 1\n",
    f"{DOCS_DIR}/repo.bat": "@exit /b 1\n",
    f"{DOCS_DIR}/build_pdf.sh": "#!/bin/bash\nexit 1\n",
    f"{DOCS_DIR}/tools/packman/packman": "#!/bin/bash\nexit 1\n",
    f"{DOCS_DIR}/fonts/sans/x.ttf": PNG_BYTES,
    f"{DOCS_DIR}/deps/repo-deps.packman.xml": "<project/>\n",
    f"{DOCS_DIR}/images/nvidia-logo-white.png": PNG_BYTES,
    f"{DOCS_DIR}/docs.pdf": PDF_BYTES,
    f"{GUIDE_DIR}/README.md": (
        "Run ./repo.sh docs; see images/unused.png.\n"
        "#only internal\n"
        f"{PROPRIETARY_LICENSE_MARKERS[0]}\n"
        "#endonly\n"
    ),
    f"{GUIDE_DIR}/guide/Readme.md": f"{PROPRIETARY_LICENSE_MARKERS[1]}\n",
    f"{GUIDE_DIR}/images/unused.png": _png_with_text_chunk(
        PROPRIETARY_LICENSE_MARKERS[2]
    ),
    f"{DOCS_DIR}/_build/docs/notification-api/1.0/index.html": "<html>Docs</html>",
    f"{DOCS_DIR}/_build/docs/notification-api/1.0/_static/custom.css": (
        "/* SPDX-License-Identifier: LicenseRef-NvidiaProprietary */\n"
    ),
}
"""Files under the docs directory that the archive must neither ship nor scan.

They are the docs tooling, the theme images outside the guide, the maintainers'
READMEs (one spelled ``Readme.md``), an image no page references and a rendered
build whose theme CSS carries a proprietary marker. The READMEs and the
unreferenced image carry a marker too, and the root README a conditional block,
so scanning any of them refuses the build.
"""


def _append_to_page(root, page, text):
    """Append ``text`` to the guide page at ``page``, relative to the guide."""
    with (root / GUIDE_DIR / page).open("a", encoding="utf-8") as stream:
        stream.write(text)


def _remove_license(root):
    """Delete the mock project's only license file."""
    (root / "LICENSE").unlink()


def _add_marked_oss_file(root):
    """Add an ``oss/`` file that carries a proprietary license marker."""
    (root / "oss" / "TERMS.txt").write_text(PROPRIETARY_LICENSE_MARKERS[0])


def _mark_license(root):
    """Append a proprietary license marker to the mock project's LICENSE."""
    license_file = root / "LICENSE"
    license_file.write_text(f"{LICENSE_TEXT}\n{PROPRIETARY_LICENSE_MARKERS[0]}\n")


def _add_oss_license(root):
    """Add ``oss/LICENSE``, which lands on the archive's own LICENSE entry."""
    (root / "oss" / "LICENSE").write_text(LICENSE_TEXT)


def _add_oss_changelog(root):
    """Add ``oss/CHANGELOG.md``, which lands on the archive's CHANGELOG entry."""
    (root / "oss" / "CHANGELOG.md").write_text("# Changelog\n")


def _add_lowercase_oss_license(root):
    """Add ``oss/license``, a case variant of the archive's LICENSE entry."""
    (root / "oss" / "license").write_text(LICENSE_TEXT)


def _add_mixed_case_oss_changelog(root):
    """Add ``oss/Changelog.MD``, a case variant of the CHANGELOG.md entry."""
    (root / "oss" / "Changelog.MD").write_text("# Changelog\n")


def _add_binary_oss_file(root):
    """Add ``oss/logo.png``, a binary file the marker scan cannot read."""
    (root / "oss" / "logo.png").write_bytes(PNG_BYTES)


def _write_latin1_license(root):
    """Rewrite the mock project's LICENSE as Latin-1, which is not UTF-8."""
    (root / "LICENSE").write_bytes(LATIN1_LICENSE_BYTES)


def _remove_guide(root):
    """Delete the guide's source directory, as when the submodule is absent."""
    shutil.rmtree(root / GUIDE_DIR)


def _leave_only_meta_readme(root):
    """Replace the guide's sources with only the maintainers' ``README.md``."""
    _remove_guide(root)
    write_file(root, f"{GUIDE_DIR}/README.md", "# Building the guide\n")


def _mark_guide_page(root):
    """Append a proprietary license marker to the mock guide's nested page."""
    _append_to_page(root, "guide/nested.md", f"{PROPRIETARY_LICENSE_MARKERS[0]}\n")


def _write_latin1_guide_page(root):
    """Rewrite the mock guide's nested page as Latin-1, which is not UTF-8."""
    (root / GUIDE_DIR / "guide" / "nested.md").write_bytes(
        NESTED_PAGE_TEXT.encode("latin-1")
    )


def _reference_from_index(root, relpath, content):
    """Write ``content`` at ``relpath`` in the guide and link it from the root page."""
    write_file(root, f"{GUIDE_DIR}/{relpath}", content)
    _append_to_page(root, "index.md", f"[Asset]({relpath})\n")


def _add_referenced_pdf(root):
    """Add a PDF that the root page references, which the scan cannot read."""
    _reference_from_index(root, "files/terms.pdf", PDF_BYTES)


def _add_referenced_marked_svg(root):
    """Add an SVG that the root page references and that carries a marker."""
    _reference_from_index(
        root,
        "images/logo.svg",
        f"<svg><!-- SPDX-License-Identifier: {PROPRIETARY_LICENSE_MARKERS[2]} -->"
        "</svg>\n",
    )


def _add_referenced_ico(root):
    """Add an icon that the root page references; an icon is not a raster image."""
    _reference_from_index(root, "images/favicon.ico", ICO_BYTES)


def _mark_referenced_png(root):
    """Give the referenced PNG a ``tEXt`` metadata chunk that carries a marker."""
    write_file(
        root,
        f"{GUIDE_DIR}/images/used.png",
        _png_with_text_chunk(PROPRIETARY_LICENSE_MARKERS[1]),
    )


def _add_ztxt_to_referenced_png(root):
    """Give the referenced PNG a compressed ``zTXt`` chunk the scan cannot read."""
    write_file(root, f"{GUIDE_DIR}/images/used.png", ZTXT_PNG_BYTES)


def _add_referenced_jpg_holding_ztxt_png(root):
    """Add PNG bytes with a ``zTXt`` chunk, named ``.jpg`` and referenced."""
    _reference_from_index(root, "images/photo.jpg", ZTXT_PNG_BYTES)


def _write_jpeg_bytes_to_referenced_png(root):
    """Replace the referenced PNG's bytes with a JPEG's."""
    write_file(root, f"{GUIDE_DIR}/images/used.png", JPEG_BYTES)


def _empty_referenced_png(root):
    """Replace the referenced PNG with an empty file."""
    write_file(root, f"{GUIDE_DIR}/images/used.png", b"")


def _add_only_line(root):
    """Append a repo_docs ``#only internal`` line to the root page."""
    _append_to_page(root, "index.md", "#only internal\n")


def _add_endonly_line(root):
    """Append a repo_docs ``#endonly`` line to the nested page."""
    _append_to_page(root, "guide/nested.md", "#endonly\n")


def _add_upper_case_suffix_page_with_only_line(root):
    """Add a ``Notes.MD`` page, a page despite its suffix's case, with ``#only``."""
    write_file(root, f"{GUIDE_DIR}/Notes.MD", "#only internal\n")


def _add_referenced_txt_with_only_line(root):
    """Add a text file that the root page references, with an ``#only`` line."""
    _reference_from_index(root, "files/snippet.txt", "Intro\n#only internal\n")


def _add_referenced_svg_with_endonly_line(root):
    """Add an SVG that the root page references, with an ``#endonly`` line."""
    _reference_from_index(root, "images/diagram.svg", "<svg>\n#endonly\n</svg>\n")


def _add_unreferenced_rst_page(root):
    """Add a reStructuredText page that no page references."""
    write_file(root, f"{GUIDE_DIR}/guide/legacy.rst", "Legacy\n======\n")


def _add_upper_case_notebook_page(root):
    """Add a notebook page whose suffix is in upper case."""
    write_file(root, f"{GUIDE_DIR}/Tour.IPYNB", "{}\n")


def _replace_guide_with_rst_page(root):
    """Replace the guide's sources with a single reStructuredText page."""
    _remove_guide(root)
    write_file(root, f"{GUIDE_DIR}/index.rst", "Guide\n=====\n")


REFUSAL_MESSAGES = [
    pytest.param(_remove_license, "No license file found", id="missing-license"),
    pytest.param(_add_oss_license, "oss/ files LICENSE would", id="oss-license"),
    pytest.param(
        _add_oss_changelog, "oss/ files CHANGELOG.md would", id="oss-changelog"
    ),
    pytest.param(
        _add_lowercase_oss_license, "oss/ files license would", id="oss-license-lower"
    ),
    pytest.param(
        _add_mixed_case_oss_changelog,
        "oss/ files Changelog.MD would",
        id="oss-changelog-mixed-case",
    ),
    pytest.param(
        _add_binary_oss_file, f"{NOT_TEXT_PREFIX}oss/logo.png.", id="oss-binary"
    ),
    pytest.param(
        _write_latin1_license, f"{NOT_TEXT_PREFIX}LICENSE.", id="license-latin-1"
    ),
    pytest.param(_remove_guide, "No guide pages found", id="guide-missing"),
    pytest.param(
        _leave_only_meta_readme, "No guide pages found", id="guide-readme-only"
    ),
    pytest.param(
        _write_latin1_guide_page,
        f"{NOT_TEXT_PREFIX}{GUIDE_DIR}/guide/nested.md.",
        id="guide-page-latin-1",
    ),
    pytest.param(
        _add_referenced_pdf,
        f"{NOT_TEXT_PREFIX}{GUIDE_DIR}/files/terms.pdf.",
        id="guide-pdf",
    ),
    pytest.param(
        _add_referenced_ico,
        f"{NOT_TEXT_PREFIX}{GUIDE_DIR}/images/favicon.ico.",
        id="guide-ico",
    ),
    pytest.param(
        _add_referenced_marked_svg,
        f"{GUIDE_DIR}/images/logo.svg ({PROPRIETARY_LICENSE_MARKERS[2]})",
        id="guide-svg-marker",
    ),
    pytest.param(
        _mark_referenced_png,
        f"{GUIDE_DIR}/images/used.png ({PROPRIETARY_LICENSE_MARKERS[1]})",
        id="guide-png-text-chunk-marker",
    ),
    pytest.param(
        _add_ztxt_to_referenced_png,
        f"{PNG_TEXT_PREFIX}{GUIDE_DIR}/images/used.png (zTXt chunk).",
        id="guide-png-ztxt",
    ),
    pytest.param(
        _add_referenced_jpg_holding_ztxt_png,
        f"{PNG_TEXT_PREFIX}{GUIDE_DIR}/images/photo.jpg (zTXt chunk).",
        id="guide-png-ztxt-named-jpg",
    ),
    pytest.param(
        _write_jpeg_bytes_to_referenced_png,
        f"{PNG_TEXT_PREFIX}{GUIDE_DIR}/images/used.png (not a well-formed PNG).",
        id="guide-png-not-png-bytes",
    ),
    pytest.param(
        _empty_referenced_png,
        f"{PNG_TEXT_PREFIX}{GUIDE_DIR}/images/used.png (not a well-formed PNG).",
        id="guide-png-empty",
    ),
    pytest.param(
        _add_only_line,
        f"{GUIDE_DIR}/index.md:{PAGE_LINE_COUNT + 1}",
        id="guide-only-line",
    ),
    pytest.param(
        _add_endonly_line,
        f"{GUIDE_DIR}/guide/nested.md:{PAGE_LINE_COUNT + 1}",
        id="guide-endonly-line",
    ),
    pytest.param(
        _add_upper_case_suffix_page_with_only_line,
        f"{GUIDE_DIR}/Notes.MD:1",
        id="guide-upper-case-suffix-page-only-line",
    ),
    pytest.param(
        _add_referenced_txt_with_only_line,
        f"{GUIDE_DIR}/files/snippet.txt:2",
        id="guide-txt-asset-only-line",
    ),
    pytest.param(
        _add_referenced_svg_with_endonly_line,
        f"{GUIDE_DIR}/images/diagram.svg:2",
        id="guide-svg-asset-endonly-line",
    ),
    pytest.param(
        _add_unreferenced_rst_page,
        f"{UNSUPPORTED_PAGES_PREFIX}{GUIDE_DIR}/guide/legacy.rst.",
        id="guide-rst-page",
    ),
    pytest.param(
        _add_upper_case_notebook_page,
        f"{UNSUPPORTED_PAGES_PREFIX}{GUIDE_DIR}/Tour.IPYNB.",
        id="guide-notebook-page-upper-case",
    ),
    # The unsupported-format refusal comes first, so a guide converted to
    # reStructuredText is not reported as having no pages.
    pytest.param(
        _replace_guide_with_rst_page,
        f"{UNSUPPORTED_PAGES_PREFIX}{GUIDE_DIR}/index.rst.",
        id="guide-only-rst-page",
    ),
]
"""Refusal setups with the text the error carries.

The license, ``oss/`` and guide-page marker refusals are left out: the
per-marker tests assert their stricter ``"<path> (<marker>)"`` message.
"""

REFUSAL_SETUPS = [
    pytest.param(param.values[0], id=param.id) for param in REFUSAL_MESSAGES
] + [
    pytest.param(_add_marked_oss_file, id="oss-marker"),
    pytest.param(_mark_license, id="license-marker"),
    pytest.param(_mark_guide_page, id="guide-page-marker"),
]
"""Every license, ``oss/`` and guide refusal setup."""


def _create_mock_project_structure(tmp_path, service_name, proto_subdir):
    """Helper to create a mock project structure for testing.

    The guide is its sources only: a root page that references
    ``images/used.png``, that image (binary, as a raster image is) and a nested
    page. There is no docs tooling and no rendered build.

    Args:
        tmp_path: Temporary directory path
        service_name: Name of the service (e.g., "event-consumer-service")
        proto_subdir: Proto subdirectory name (e.g., "consumer" or "publisher")

    Returns:
        The temporary path with the mock structure created
    """
    # Create pyproject.toml
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(f'[project]\nname = "{service_name}"\nversion = "1.2.3"\n')

    # Create notification_protos structure
    protos_dir = (
        tmp_path
        / "notification_protos"
        / "protos"
        / "nvidia"
        / "omniverse"
        / "notifications"
        / proto_subdir
    )
    protos_dir.mkdir(parents=True)
    (protos_dir / "test.proto").write_text("syntax = 'proto3';")

    # Create the guide's sources
    write_file(tmp_path, f"{GUIDE_DIR}/index.md", INDEX_PAGE_TEXT)
    write_file(tmp_path, f"{GUIDE_DIR}/guide/nested.md", NESTED_PAGE_TEXT)
    write_file(tmp_path, f"{GUIDE_DIR}/images/used.png", PNG_BYTES)

    # Create openapi.yaml
    openapi = tmp_path / "openapi.yaml"
    openapi.write_text("openapi: 3.0.0\n")

    # Create oss directory
    oss_dir = tmp_path / "oss"
    oss_dir.mkdir()
    (oss_dir / "OSS_LICENSE.txt").write_text("OSS License")

    # Create LICENSE
    (tmp_path / "LICENSE").write_text(LICENSE_TEXT)

    # Create CHANGELOG.md
    (tmp_path / "CHANGELOG.md").write_text("# Changelog\n")

    return tmp_path


@pytest.fixture
def mock_project_structure(tmp_path):
    """Create a mock project structure for testing (consumer service)."""
    return _create_mock_project_structure(
        tmp_path, "event-consumer-service", "consumer"
    )


@pytest.fixture
def mock_aggregation_project_structure(tmp_path):
    """Create a mock project structure for testing (aggregation service)."""
    return _create_mock_project_structure(
        tmp_path, "event-aggregation-service", "publisher"
    )


@pytest.fixture
def docs_tooling_decoys(mock_project_structure):
    """Add :data:`DOCS_TOOLING_DECOYS` to the consumer mock project."""
    for relpath, content in DOCS_TOOLING_DECOYS.items():
        write_file(mock_project_structure, relpath, content)
    return mock_project_structure


@pytest.fixture
def mock_cwd(tmp_path, monkeypatch):
    """Change the working directory to tmp_path, which Path.cwd() then returns."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def archive_names(mock_cwd):
    """Return a helper that builds the archive and lists its member names."""

    def _names():
        archive_name = create_archive()
        with zipfile.ZipFile(mock_cwd / archive_name, "r") as zipf:
            return zipf.namelist()

    return _names


@pytest.fixture
def read_archive_entry(mock_cwd):
    """Return a helper that builds the archive and reads one of its entries."""

    def _read(entry):
        archive_name = create_archive()
        with zipfile.ZipFile(mock_cwd / archive_name, "r") as zipf:
            return zipf.read(entry)

    return _read


@pytest.fixture
def refusal_message(mock_cwd):
    """Return a helper that runs a refused build and returns its error text."""

    def _message():
        with pytest.raises(RuntimeError) as excinfo:
            create_archive()
        return str(excinfo.value)

    return _message


class TestGetProjectInfoFromPyproject:
    """Tests for the get_project_info_from_pyproject function."""

    def test_extracts_consumer_info_correctly(self, mock_cwd, mock_project_structure):
        """Test that the function extracts consumer project info correctly."""
        project_name, version, proto_subdir = get_project_info_from_pyproject()

        assert project_name == "event-consumer-service"
        assert version == "1.2.3"
        assert proto_subdir == "consumer"

    def test_extracts_aggregation_info_correctly(
        self, mock_cwd, mock_aggregation_project_structure
    ):
        """Test that the function extracts aggregation project info correctly."""
        project_name, version, proto_subdir = get_project_info_from_pyproject()

        assert project_name == "event-aggregation-service"
        assert version == "1.2.3"
        assert proto_subdir == "publisher"

    def test_handles_missing_file(self, mock_cwd, tmp_path):
        """Test that the function handles missing pyproject.toml."""
        with pytest.raises(FileNotFoundError):
            get_project_info_from_pyproject()

    def test_handles_malformed_toml(self, mock_cwd, tmp_path):
        """Test that the function handles malformed TOML."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("invalid toml {{{")

        with pytest.raises(Exception):
            get_project_info_from_pyproject()

    def test_handles_unknown_project_type(self, mock_cwd, tmp_path):
        """Test that the function raises error for unknown project types."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "unknown-service"\nversion = "1.0.0"\n')

        with pytest.raises(ValueError, match="Unknown project type"):
            get_project_info_from_pyproject()


class TestCreateArchive:
    """Tests for the create_archive function."""

    def test_creates_consumer_archive_with_correct_name(
        self, mock_cwd, mock_project_structure
    ):
        """Test that the function creates consumer archive with correct name."""
        archive_name = create_archive()

        assert archive_name == "notifications-consumer-api-1.2.3.zip"
        assert (mock_project_structure / archive_name).exists()

    def test_creates_aggregation_archive_with_correct_name(
        self, mock_cwd, mock_aggregation_project_structure
    ):
        """Test that the function creates aggregation archive with the correct name."""
        archive_name = create_archive()

        assert archive_name == "notifications-aggregation-api-1.2.3.zip"
        assert (mock_aggregation_project_structure / archive_name).exists()

    def test_includes_consumer_proto_files(self, mock_project_structure, archive_names):
        """Test that the archive includes consumer proto files."""
        assert (
            "protos/nvidia/omniverse/notifications/consumer/test.proto"
            in archive_names()
        )

    def test_includes_publisher_proto_files(
        self, mock_aggregation_project_structure, archive_names
    ):
        """Test that the archive includes publisher proto files."""
        assert (
            "protos/nvidia/omniverse/notifications/publisher/test.proto"
            in archive_names()
        )

    def test_ships_exactly_the_guide_sources(self, docs_tooling_decoys, archive_names):
        """Test that docs/ holds the pages and their referenced images only.

        The decoys are the docs tooling, the outer theme images, the
        maintainers' READMEs, an unreferenced image and a rendered build. The
        READMEs, the unreferenced image and the rendered theme CSS carry
        proprietary markers, and the binary decoys are not UTF-8, so a build
        that scanned them would be refused rather than reach this comparison.
        """
        docs_members = {name for name in archive_names() if name.startswith("docs/")}

        assert docs_members == EXPECTED_DOCS_MEMBERS

    def test_ships_page_bytes_unchanged(
        self, mock_project_structure, read_archive_entry
    ):
        """Test that a page's archive entry carries its source bytes as written."""
        assert read_archive_entry("docs/guide/nested.md") == NESTED_PAGE_TEXT.encode()

    def test_ships_referenced_binary_image(
        self, mock_project_structure, read_archive_entry
    ):
        """Test that a referenced raster image is shipped despite not being UTF-8."""
        assert read_archive_entry("docs/images/used.png") == PNG_BYTES

    @pytest.mark.parametrize(
        "image, content, page, reference",
        [
            # The raster-image exemption ignores the suffix's case, and a clean
            # PNG under a JPEG name ships.
            pytest.param(
                "images/PHOTO.JPG",
                PNG_BYTES,
                "index.md",
                "![](images/PHOTO.JPG)",
                id="png-bytes-upper-case-jpg-suffix",
            ),
            # A JPEG is not walked as a PNG, so its bytes do not refuse it.
            pytest.param(
                "images/photo.jpg",
                JPEG_BYTES,
                "index.md",
                "![](images/photo.jpg)",
                id="jpeg-bytes",
            ),
            pytest.param(
                "images/flow.png",
                PNG_BYTES,
                "guide/nested.md",
                "![Flow](../images/flow.png)",
                id="from-nested-page",
            ),
        ],
    )
    def test_ships_referenced_binary_image_at_its_path(
        self,
        mock_project_structure,
        read_archive_entry,
        image,
        content,
        page,
        reference,
    ):
        """Test that a referenced binary image ships under docs/ at its path."""
        write_file(mock_project_structure, f"{GUIDE_DIR}/{image}", content)
        _append_to_page(mock_project_structure, page, f"{reference}\n")

        assert read_archive_entry(f"docs/{image}") == content

    def test_ships_non_utf8_asset_whose_text_has_conditional_line(
        self, mock_project_structure, read_archive_entry
    ):
        """Test that the conditional-line check skips an asset that is not UTF-8.

        The asset here is a PNG whose ``tEXt`` chunk holds an ``#only`` line.
        """
        image = _png_with_text_chunk("\n#only internal\n")
        write_file(mock_project_structure, f"{GUIDE_DIR}/images/used.png", image)

        assert read_archive_entry("docs/images/used.png") == image

    def test_does_not_ship_image_named_by_basename_only(
        self, mock_project_structure, archive_names
    ):
        """Test that a page naming only an image's basename does not ship it."""
        # This pins what ships; how sources are selected is tested in
        # test_archive_docs.py.
        write_file(mock_project_structure, f"{GUIDE_DIR}/images/flow.png", PNG_BYTES)
        _append_to_page(mock_project_structure, "index.md", "See flow.png.\n")

        assert "docs/images/flow.png" not in archive_names()

    def test_ships_page_with_code_comment_starting_only(
        self, mock_project_structure, read_archive_entry
    ):
        """Test that a ``# Only ...`` code comment is not a conditional line."""
        code_block = "```python\n# Only receive events for this user\n```\n"
        _append_to_page(mock_project_structure, "index.md", code_block)

        assert read_archive_entry("docs/index.md") == (
            INDEX_PAGE_TEXT + code_block
        ).encode("utf-8")

    def test_includes_openapi(self, mock_project_structure, archive_names):
        """Test that the archive includes OpenAPI spec."""
        assert "openapi/v1beta/openapi.yaml" in archive_names()

    def test_includes_oss_files(self, mock_project_structure, archive_names):
        """Test that the archive includes OSS files."""
        assert "OSS_LICENSE.txt" in archive_names()

    def test_includes_license(self, mock_project_structure, read_archive_entry):
        """Test that the archive's LICENSE entry carries the LICENSE file."""
        assert read_archive_entry("LICENSE") == LICENSE_TEXT.encode()

    @pytest.fixture
    def license_txt_only(self, mock_project_structure):
        """Replace the mock project's LICENSE with a LICENSE.txt."""
        _remove_license(mock_project_structure)
        (mock_project_structure / "LICENSE.txt").write_text(LICENSE_TXT_TEXT)
        return mock_project_structure

    def test_packs_license_txt_as_license(self, license_txt_only, read_archive_entry):
        """Test that a project with only LICENSE.txt ships it as LICENSE."""
        assert read_archive_entry("LICENSE") == LICENSE_TXT_TEXT.encode()

    def test_does_not_add_license_txt_entry(self, license_txt_only, archive_names):
        """Test that the license ships under one name, never as LICENSE.txt."""
        assert "LICENSE.txt" not in archive_names()

    def test_prefers_license_to_license_txt(
        self, mock_project_structure, read_archive_entry
    ):
        """Test that LICENSE wins when LICENSE.txt is also present."""
        (mock_project_structure / "LICENSE.txt").write_text(LICENSE_TXT_TEXT)

        assert read_archive_entry("LICENSE") == LICENSE_TEXT.encode()

    @pytest.mark.parametrize("refuse, message", REFUSAL_MESSAGES)
    def test_raises_on_refusal(self, mock_cwd, mock_project_structure, refuse, message):
        """Test that each refusal raises a RuntimeError that names its cause."""
        refuse(mock_project_structure)

        with pytest.raises(RuntimeError, match=re.escape(message)):
            create_archive()

    @pytest.mark.parametrize("refuse", REFUSAL_SETUPS)
    def test_writes_no_zip_on_refusal(self, mock_cwd, mock_project_structure, refuse):
        """Test that each refusal happens before the zip exists."""
        refuse(mock_project_structure)

        with pytest.raises(RuntimeError):
            create_archive()

        assert list(mock_project_structure.glob("*.zip")) == []

    @pytest.mark.parametrize("marker", PROPRIETARY_LICENSE_MARKERS)
    def test_refuses_oss_file_with_each_marker(
        self, mock_cwd, mock_project_structure, marker
    ):
        """Test that an oss/ file with any marker is refused by its path."""
        (mock_project_structure / "oss" / "TERMS.txt").write_text(
            f"These terms are the {marker}.\n"
        )

        with pytest.raises(RuntimeError, match=re.escape(f"oss/TERMS.txt ({marker})")):
            create_archive()

    @pytest.mark.parametrize("marker", PROPRIETARY_LICENSE_MARKERS)
    def test_refuses_license_with_each_marker(
        self, mock_cwd, mock_project_structure, marker
    ):
        """Test that a license file with any marker is refused by its name."""
        (mock_project_structure / "LICENSE").write_text(f"Licensed under the {marker}")

        with pytest.raises(RuntimeError, match=re.escape(f"LICENSE ({marker})")):
            create_archive()

    @pytest.mark.parametrize("marker", PROPRIETARY_LICENSE_MARKERS)
    def test_refuses_guide_page_with_each_marker(
        self, mock_cwd, mock_project_structure, marker
    ):
        """Test that a guide page with any marker is refused by its path."""
        _append_to_page(
            mock_project_structure, "guide/nested.md", f"Governed by the {marker}.\n"
        )

        with pytest.raises(
            RuntimeError, match=re.escape(f"{GUIDE_DIR}/guide/nested.md ({marker})")
        ):
            create_archive()

    def test_refusal_names_every_offending_file(
        self, mock_project_structure, refusal_message
    ):
        """Test that the refusal lists all offending files, not just the first."""
        offenders = ("oss/A_TERMS.txt", "oss/B_TERMS.txt")
        for offender in offenders:
            (mock_project_structure / offender).write_text(
                PROPRIETARY_LICENSE_MARKERS[1]
            )

        # The oss/ files are scanned in directory order, which varies by
        # filesystem, so each name is checked on its own rather than in order.
        message = refusal_message()
        assert [name for name in offenders if name not in message] == []

    def test_refusal_lists_unreadable_and_marked_files_together(
        self, mock_project_structure, refusal_message
    ):
        """Test that one refusal names a non-UTF-8 file, a PNG and a marker hit."""
        _add_binary_oss_file(mock_project_structure)
        _add_ztxt_to_referenced_png(mock_project_structure)
        _add_marked_oss_file(mock_project_structure)

        expected = (
            f"{NOT_TEXT_PREFIX}oss/logo.png.",
            f"{PNG_TEXT_PREFIX}{GUIDE_DIR}/images/used.png (zTXt chunk).",
            f"oss/TERMS.txt ({PROPRIETARY_LICENSE_MARKERS[0]})",
        )
        message = refusal_message()
        assert [text for text in expected if text not in message] == []

    def test_refusal_names_every_conditional_line(
        self, mock_project_structure, refusal_message
    ):
        """Test that the conditional-line refusal names each page and line."""
        _add_only_line(mock_project_structure)
        _add_endonly_line(mock_project_structure)

        expected = (
            f"{GUIDE_DIR}/index.md:{PAGE_LINE_COUNT + 1}",
            f"{GUIDE_DIR}/guide/nested.md:{PAGE_LINE_COUNT + 1}",
        )
        message = refusal_message()
        assert [text for text in expected if text not in message] == []

    def test_refusal_names_every_unsupported_page(
        self, mock_project_structure, refusal_message
    ):
        """Test that the unsupported-format refusal names each such page."""
        _add_unreferenced_rst_page(mock_project_structure)
        _add_upper_case_notebook_page(mock_project_structure)

        expected = (f"{GUIDE_DIR}/guide/legacy.rst", f"{GUIDE_DIR}/Tour.IPYNB")
        message = refusal_message()
        assert [text for text in expected if text not in message] == []

    def test_does_not_marker_scan_non_utf8_file(
        self, mock_project_structure, refusal_message
    ):
        """Test that a non-UTF-8 file is listed only as not UTF-8 text."""
        (mock_project_structure / "oss" / "TERMS.bin").write_bytes(
            PNG_BYTES + PROPRIETARY_LICENSE_MARKERS[0].encode()
        )

        # The positive check ties the error to this file, so an unrelated
        # refusal cannot pass the negative check on its own.
        message = refusal_message()
        assert f"{NOT_TEXT_PREFIX}oss/TERMS.bin." in message
        assert "Proprietary license text found" not in message

    def test_copies_non_ascii_utf8_oss_file(
        self, mock_project_structure, read_archive_entry
    ):
        """Test that a marker-free UTF-8 oss/ file with non-ASCII text is copied."""
        content = "Grüße an alle Mitwirkenden\n".encode("utf-8")
        (mock_project_structure / "oss" / "THANKS.txt").write_bytes(content)

        assert read_archive_entry("THANKS.txt") == content

    @pytest.mark.parametrize("name", ["LICENSE", "license"])
    def test_copies_nested_oss_file_named_license(
        self, mock_project_structure, read_archive_entry, name
    ):
        """Test that only a root-level oss/LICENSE collides, not a nested one."""
        (mock_project_structure / "oss" / "third_party").mkdir()
        (mock_project_structure / "oss" / "third_party" / name).write_text(
            "MIT License"
        )

        assert read_archive_entry(f"third_party/{name}") == b"MIT License"

    def test_does_not_include_attributions(self, mock_project_structure, archive_names):
        """Test that the archive does not include ATTRIBUTIONS.md."""
        assert "ATTRIBUTIONS.md" not in archive_names()

    def test_includes_changelog(self, mock_project_structure, archive_names):
        """Test that the archive includes CHANGELOG.md."""
        assert "CHANGELOG.md" in archive_names()

    def test_handles_missing_optional_files(
        self, mock_cwd, mock_project_structure, capsys
    ):
        """Test that the function handles missing optional files.

        The guide pages and the license are mandatory (at least one page under
        notification_protos/docs/docs/ and LICENSE or LICENSE.txt must be
        present), but the protos, openapi, oss and changelog are optional and
        only produce warnings when absent.
        """
        # Keep pyproject.toml, the guide's sources and LICENSE; remove every
        # optional input.
        shutil.rmtree(mock_project_structure / "notification_protos" / "protos")
        shutil.rmtree(mock_project_structure / "oss")
        (mock_project_structure / "openapi.yaml").unlink()
        (mock_project_structure / "CHANGELOG.md").unlink()

        archive_name = create_archive()

        # Should still create archive
        assert archive_name == "notifications-consumer-api-1.2.3.zip"
        assert (mock_project_structure / archive_name).exists()

        # Check for warning messages (missing protos/openapi/oss/changelog)
        captured = capsys.readouterr()
        assert "Warning" in captured.out


class TestMain:
    """Tests for the main function."""

    @pytest.fixture
    def mock_create_archive(self, mocker):
        """Fixture to mock create_archive."""
        return mocker.patch.object(
            build_archive, "create_archive", return_value="test-archive.zip"
        )

    def test_calls_create_archive(self, mock_create_archive):
        """Test that main builds the archive."""
        main()

        mock_create_archive.assert_called_once_with()

    def test_returns_zero_on_success(self, mock_create_archive):
        """Test that main returns 0 on success."""
        result = main()

        assert result == 0

    def test_returns_one_on_error(self, mock_create_archive):
        """Test that main returns 1 when create_archive raises."""
        mock_create_archive.side_effect = Exception("Archive error")

        result = main()

        assert result == 1
