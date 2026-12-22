# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Script to build the API archive zip file for NGC distribution.

A consuming service runs this from its project root. The archive carries the
service's protos, the developer guide's sources (the Markdown pages and the
files they reference, selected by :mod:`notification_common.scripts.archive_docs`;
the rendered site is never built or shipped), ``openapi.yaml``, the contents of
``oss/`` at the archive root, the project license as ``LICENSE``, and
``CHANGELOG.md``.

The archive must carry Apache-2.0 text only. Before the zip is opened,
:func:`create_archive` refuses to build when the guide's source directory holds
a page in a format other than Markdown (``.rst`` or ``.ipynb``), when the guide
has no pages, when the license is missing, when the license, an ``oss/`` file,
a guide page or a referenced asset is not UTF-8 text (a PDF or a ``.docx``
would hide proprietary terms from the content scan; a referenced raster image
is exempt from this rule only), when a referenced PNG has compressed text
metadata or is not a well-formed PNG, when any of those files carries
proprietary NVIDIA license text (see
:mod:`notification_common.scripts.license_markers`), when a guide page or a
referenced text asset has a repo_docs ``#only``/``#endonly`` line, or when an
``oss/`` file would land on a root entry the script writes itself. A refused
run writes no zip.
"""

import sys
import tomllib
import zipfile
from collections.abc import Collection
from pathlib import Path

from notification_common.scripts.archive_docs import (
    DOCS_SOURCE_ROOT,
    RASTER_IMAGE_SUFFIXES,
    UNSUPPORTED_PAGE_SUFFIXES,
    find_conditional_lines,
    find_unsupported_pages,
    select_docs_sources,
)
from notification_common.scripts.license_markers import (
    find_compressed_png_text,
    find_proprietary_markers,
    is_png,
    is_utf8_text,
)

ARCHIVE_LICENSE_NAME = "LICENSE"
"""The archive entry the project license is written to, whatever its source name."""

ARCHIVE_CHANGELOG_NAME = "CHANGELOG.md"
"""The archive entry ``CHANGELOG.md`` is written to."""

LICENSE_SOURCE_NAMES = ("LICENSE", "LICENSE.txt")
"""License file names looked up in the project root, in order of preference."""


def get_project_info_from_pyproject() -> tuple[str, str, str]:
    """Extract the project name, version, and proto subdirectory from pyproject.toml.

    Returns:
        tuple: (project_name, version, proto_subdir)
               e.g., ("event-consumer-service", "1.2.9", "consumer")
                     or ("event-aggregation-service", "1.2.2", "publisher")
    """
    pyproject_path = Path.cwd() / "pyproject.toml"
    with open(pyproject_path, "rb") as f:
        data = tomllib.load(f)

    project_name = data["project"]["name"]
    version = data["project"]["version"]

    # Derive proto subdirectory from project name
    # event-consumer-service -> consumer
    # event-aggregation-service -> publisher
    if "consumer" in project_name:
        proto_subdir = "consumer"
    elif "aggregation" in project_name:
        proto_subdir = "publisher"
    else:
        raise ValueError(f"Unknown project type: {project_name}")

    return project_name, version, proto_subdir


def _resolve_license_file(base_path: Path) -> Path:
    """Return the project license file, preferring ``LICENSE`` to ``LICENSE.txt``.

    Args:
        base_path: The project root to look in.

    Returns:
        The first file of :data:`LICENSE_SOURCE_NAMES` that exists in
        ``base_path``.

    Raises:
        RuntimeError: Neither file exists. An archive without the project
            license would ship the code with no license terms.
    """
    for name in LICENSE_SOURCE_NAMES:
        candidate = base_path / name
        if candidate.is_file():
            return candidate
    raise RuntimeError(
        f"No license file found in {base_path}: expected one of "
        f"{', '.join(LICENSE_SOURCE_NAMES)}."
    )


def _check_shipped_license_text(
    paths: list[Path], base_path: Path, binary_ok: Collection[Path] = ()
) -> None:
    """Refuse to ship any file that is not scannable text or carries proprietary text.

    A file that does not decode as UTF-8 is refused because the marker scan
    cannot see inside it: proprietary terms in a PDF or a ``.docx`` would pass
    a content scan and ship. A file that decodes is then scanned for the
    proprietary license markers. A file in ``binary_ok`` skips only the UTF-8
    refusal: it is still scanned, which decodes it with undecodable bytes
    replaced, so a marker in a raster image's uncompressed text metadata, such
    as a PNG ``tEXt`` chunk, still refuses the build. The scan cannot read
    compressed text metadata (a PNG ``zTXt`` chunk or a compressed ``iTXt``
    chunk), so every file in ``binary_ok`` whose bytes are a PNG, or that is
    named ``.png``, is walked, and one that carries any, or that is not a
    well-formed PNG and so cannot be checked, is refused (see
    :func:`~notification_common.scripts.license_markers.find_compressed_png_text`).
    Checking the content means PNG bytes under a ``.jpg`` or any other image
    name are still walked; checking the name means a ``.png`` whose bytes are
    not a PNG is refused rather than shipped unchecked.

    Args:
        paths: The files the archive would carry that must hold Apache-2.0 text
            only: the license file, the ``oss/`` files, and the guide pages
            and referenced assets.
        base_path: The project root, used to name each offending file.
        binary_ok: The files of ``paths`` that may be binary, which are the
            referenced raster images (see
            :data:`~notification_common.scripts.archive_docs.RASTER_IMAGE_SUFFIXES`).

    Raises:
        RuntimeError: At least one file is not UTF-8 text and not in
            ``binary_ok``; is in ``binary_ok``, is a PNG by content or by its
            ``.png`` name, and has compressed text metadata or is not a
            well-formed PNG; or carries a proprietary license marker (see
            :mod:`notification_common.scripts.license_markers`). One error
            names every offending file: each such file that is not UTF-8
            text, each such PNG together with what was found in it, and each
            file with a marker together with the markers it carries.
    """
    not_text = []
    hidden_text = []
    marked = []
    for path in paths:
        rel_path = path.relative_to(base_path)
        if path in binary_ok:
            if is_png(path) or path.suffix.lower() == ".png":
                findings = find_compressed_png_text(path)
                if findings:
                    hidden_text.append(f"{rel_path} ({', '.join(findings)})")
        elif not is_utf8_text(path):
            not_text.append(str(rel_path))
            continue
        markers = find_proprietary_markers(path)
        if markers:
            marked.append(f"{rel_path} ({', '.join(markers)})")
    problems = []
    if not_text:
        problems.append(
            "Files that are not UTF-8 text and so cannot be scanned for "
            f"proprietary license text: {'; '.join(not_text)}."
        )
    if hidden_text:
        problems.append(
            "PNG images whose text metadata cannot be scanned for proprietary "
            f"license text: {'; '.join(hidden_text)}. In notification_protos, "
            "remove the compressed text chunks, or re-save the image as a "
            "well-formed PNG."
        )
    if marked:
        problems.append(f"Proprietary license text found in {'; '.join(marked)}.")
    if problems:
        raise RuntimeError(
            f"Refusing to build the archive. {' '.join(problems)} "
            "The archive must carry Apache-2.0 text only."
        )


def _check_oss_root_collisions(oss_files: list[Path], oss_dir: Path) -> None:
    """Refuse an ``oss/`` file that would overwrite a root entry the script writes.

    ``oss/`` is copied to the archive root, where the script also writes
    :data:`ARCHIVE_LICENSE_NAME` and :data:`ARCHIVE_CHANGELOG_NAME`. A file at
    either path in ``oss/`` would produce a duplicate zip member. The comparison
    ignores case: an ``oss/license`` is a distinct zip member, but extracting
    the archive on a case-insensitive file system, as on macOS or Windows,
    makes it overwrite ``LICENSE`` or be overwritten by it.

    Args:
        oss_files: The files under ``oss_dir`` that the archive would carry.
        oss_dir: The ``oss/`` directory the files are copied from.

    Raises:
        RuntimeError: At least one ``oss/`` file collides with a root entry.
            The message names each colliding file by its own spelling.
    """
    reserved = {ARCHIVE_LICENSE_NAME, ARCHIVE_CHANGELOG_NAME}
    reserved_folded = {name.casefold() for name in reserved}
    collisions = sorted(
        path.relative_to(oss_dir).as_posix()
        for path in oss_files
        if path.relative_to(oss_dir).as_posix().casefold() in reserved_folded
    )
    if collisions:
        raise RuntimeError(
            "Refusing to build the archive: oss/ files "
            f"{', '.join(collisions)} would collide with the archive root "
            f"entries the script writes ({', '.join(sorted(reserved))})."
        )


def _check_unsupported_pages(docs_root: Path, base_path: Path) -> None:
    """Refuse a guide page in a format other than Markdown.

    The archive ships Markdown pages only, and a page in another format is not
    picked up as an asset, so it would be silently missing from the archive.

    Args:
        docs_root: The guide's source directory.
        base_path: The project root, used to name each offending file.

    Raises:
        RuntimeError: At least one file under ``docs_root`` has a suffix in
            :data:`~notification_common.scripts.archive_docs.UNSUPPORTED_PAGE_SUFFIXES`,
            compared ignoring case. One error names every such file.
    """
    found = [
        str(path.relative_to(base_path)) for path in find_unsupported_pages(docs_root)
    ]
    if found:
        raise RuntimeError(
            "Refusing to build the archive. Guide pages in a format other than "
            f"Markdown found at {'; '.join(found)}. The archive ships the "
            "guide's Markdown pages only, so these would be missing from it. In "
            "notification_protos, convert each to a Markdown (.md) page. "
            f"Checked suffixes: {', '.join(sorted(UNSUPPORTED_PAGE_SUFFIXES))}."
        )


def _check_conditional_lines(sources: list[Path], base_path: Path) -> None:
    """Refuse a guide source that has a repo_docs ``#only`` or ``#endonly`` line.

    The online guide is rendered with those blocks stripped, so a block can
    hold content meant for an internal edition only. The archive ships the
    sources as written and would carry that content raw. Every page and every
    referenced asset that decodes as UTF-8 is checked, so a block in a text
    file that a page references is caught too.

    Args:
        sources: The guide pages and referenced assets the archive would carry.
        base_path: The project root, used to name each offending file.

    Raises:
        RuntimeError: At least one source has a conditional line. One error
            names every such line as ``<file>:<line number>``.
    """
    found = [
        f"{source.relative_to(base_path)}:{number}"
        for source in sources
        if is_utf8_text(source)
        for number in find_conditional_lines(source)
    ]
    if found:
        raise RuntimeError(
            "Refusing to build the archive. repo_docs conditional lines "
            f"(#only or #endonly) found at {'; '.join(found)}. The archive ships "
            "the guide's sources as written, so the content such a block "
            "hides from the online guide would ship as is. In "
            "notification_protos, delete each block from its file, or delete "
            "just its #only and #endonly lines if every reader may see its "
            "content."
        )


def create_archive():
    """Create the API archive zip file.

    The zip is written to the current directory. The guide pages and the files
    they reference are written under ``docs/`` at their paths relative to
    :data:`~notification_common.scripts.archive_docs.DOCS_SOURCE_ROOT`. Every
    refusal happens before the zip is opened, so a refused run leaves no
    archive behind: a ``.rst`` or ``.ipynb`` file under the guide's source
    directory, no guide page, a missing license (``LICENSE``, else
    ``LICENSE.txt``), a license, ``oss/`` file, guide page or referenced asset
    that is not UTF-8 text (a referenced raster image is exempt from this
    rule only), a referenced PNG with compressed text metadata or that is not
    well formed, proprietary license text in any of those files, a guide page
    or referenced text asset with a repo_docs ``#only``/``#endonly`` line, and
    an ``oss/`` file that collides with the ``LICENSE`` or ``CHANGELOG.md``
    root entry. A missing proto directory, ``openapi.yaml``, ``oss/``
    directory or ``CHANGELOG.md`` is only a warning.

    Returns:
        The file name of the archive written.

    Raises:
        RuntimeError: One of the refusals above.
    """
    project_name, version, proto_subdir = get_project_info_from_pyproject()

    # Create a generic archive name based on project name
    # event-consumer-service -> notifications-consumer-api-{version}.zip
    # event-aggregation-service -> notifications-aggregation-api-{version}.zip
    api_name = project_name.replace("-service", "-api").replace(
        "event-", "notifications-"
    )
    archive_name = f"{api_name}-{version}.zip"

    # Define base paths
    base_path = Path.cwd()
    protos_base = base_path / "notification_protos" / "protos"
    docs_root = base_path / DOCS_SOURCE_ROOT
    openapi_file = base_path / "openapi.yaml"
    oss_dir = base_path / "oss"
    changelog_file = base_path / "CHANGELOG.md"

    # The archive is a documentation deliverable, so a guide with no page is a
    # hard error: an empty docs/ once shipped to NGC unnoticed when the docs
    # path drifted. The guide ships as its sources, never as the rendered site,
    # whose theme assets carry proprietary license text (see archive_docs).
    #
    # A page in a format the archive does not ship is refused first, so that a
    # guide converted to such a format gets that error, not the no-pages one.
    _check_unsupported_pages(docs_root, base_path)
    pages, assets = select_docs_sources(docs_root)
    if not pages:
        raise RuntimeError(
            f"No guide pages found under {docs_root} (Markdown files other "
            "than README.md); is the notification_protos submodule checked out, "
            "or have the guide's sources moved from DOCS_SOURCE_ROOT in "
            "notification_common.scripts.archive_docs?"
        )

    # The archive ships to NGC as Apache-2.0 material, so a missing license, a
    # license, oss/ file or guide source that is not UTF-8 text (and so cannot
    # be scanned; a referenced raster image is exempt), a referenced PNG whose
    # text metadata the scan cannot read, proprietary license text in any of
    # them, a guide source with a conditional block, or an oss/ file that would
    # overwrite a root entry is a hard error. Every check runs before the zip
    # is created, so a refused run leaves no archive behind.
    license_file = _resolve_license_file(base_path)
    oss_files = (
        [p for p in oss_dir.rglob("*") if p.is_file()] if oss_dir.exists() else []
    )
    raster_images = {p for p in assets if p.suffix.lower() in RASTER_IMAGE_SUFFIXES}
    _check_shipped_license_text(
        [license_file, *oss_files, *pages, *assets],
        base_path,
        binary_ok=raster_images,
    )
    _check_conditional_lines([*pages, *assets], base_path)
    _check_oss_root_collisions(oss_files, oss_dir)

    # Create the zip file
    with zipfile.ZipFile(archive_name, "w", zipfile.ZIP_DEFLATED) as zipf:
        # Add the proto files for this service
        service_proto_path = (
            protos_base / "nvidia" / "omniverse" / "notifications" / proto_subdir
        )

        if service_proto_path.exists():
            for proto_file in service_proto_path.rglob("*.proto"):
                # Calculate the archive path relative to protos/
                archive_path = (
                    Path("protos")
                    / "nvidia"
                    / "omniverse"
                    / "notifications"
                    / proto_subdir
                    / proto_file.relative_to(service_proto_path)
                )
                zipf.write(proto_file, archive_path)
                print(f"Added: {archive_path}")
        else:
            print(f"Warning: Proto path not found: {service_proto_path}")

        # Add the guide's sources (validated above) under docs/, keeping their
        # paths so that the pages' relative links and image references resolve
        for doc_file in [*pages, *assets]:
            archive_path = Path("docs") / doc_file.relative_to(docs_root)
            zipf.write(doc_file, archive_path)
            print(f"Added: {archive_path}")

        # Add openapi.yaml at openapi/v1beta/openapi.yaml
        if openapi_file.exists():
            archive_path = Path("openapi") / "v1beta" / "openapi.yaml"
            zipf.write(openapi_file, archive_path)
            print(f"Added: {archive_path}")
        else:
            print(f"Warning: OpenAPI file not found: {openapi_file}")

        # Add the oss directory contents (validated above) to the archive root
        if oss_dir.exists():
            for oss_file in oss_files:
                rel_path = oss_file.relative_to(oss_dir)
                zipf.write(oss_file, rel_path)
                print(f"Added: {rel_path}")
        else:
            print(f"Warning: OSS directory not found: {oss_dir}")

        # Add the license (LICENSE, else LICENSE.txt; validated above) as
        # LICENSE, whichever name it has in the project
        zipf.write(license_file, Path(ARCHIVE_LICENSE_NAME))
        print(f"Added: {ARCHIVE_LICENSE_NAME}")

        # Add CHANGELOG.md from the root
        if changelog_file.exists():
            zipf.write(changelog_file, Path(ARCHIVE_CHANGELOG_NAME))
            print(f"Added: {ARCHIVE_CHANGELOG_NAME}")
        else:
            print(f"Warning: CHANGELOG.md file not found: {changelog_file}")

    print(f"\nArchive created successfully: {archive_name}")
    return archive_name


def main():
    """Main entry point for the script."""
    try:
        archive_name = create_archive()
        print(f"Success! Created: {archive_name}")
        return 0
    except Exception as e:
        print(f"Error creating archive: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
