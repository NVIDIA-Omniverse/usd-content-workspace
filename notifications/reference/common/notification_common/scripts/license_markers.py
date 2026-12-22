# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Detection of proprietary NVIDIA license text in files that are about to ship.

Every artifact built from this library, and every API archive a consuming
service builds with ``build_archive``, must carry Apache-2.0 text only. The
markers in :data:`PROPRIETARY_LICENSE_MARKERS` identify the text that must not
ship: the NVIDIA Software License Agreement (SLA), the Omniverse
Product-Specific Terms that are an exhibit to it, and the proprietary SPDX
identifier that marked NVIDIA-proprietary source files before the Apache-2.0
relicensing.

Matching ignores case, whitespace, invisible characters and hyphens. Before the
marker and the file text are compared, both are normalized: every whitespace
run is deleted, the zero-width characters (U+200B to U+200D, and U+FEFF) are
deleted, every hyphen is deleted (the ASCII ``-``, the soft hyphen U+00AD, the
Unicode hyphens and dashes U+2010 to U+2015, and the minus sign U+2212), and the
result is casefolded. So "Product-Specific Terms" and a copy that spells its
hyphen any of those ways both become "productspecificterms".
A license document is often re-wrapped when it is copied, which moves a line
break into the middle of a marker phrase, and a wrap at a hyphen leaves
"Product-" and "Specific" on separate lines. Text copied out of a word processor
or a PDF often carries a soft hyphen, a non-breaking hyphen or a zero-width
character inside a word, and PDF text extraction often turns the hyphen at a
line-end break into a soft hyphen that replaces the original hyphen. The
Product-Specific Terms also print their title in capitals. All of these copies
must still match.

Callers scan license files, the ``oss/`` attribution material and the API
archive's developer-guide sources (its pages and the files they reference),
never a changelog. A changelog legitimately mentions the SLA when it records
the relicensing, and this project's own ``CHANGELOG.md`` does, so a scan of
every shipped file would refuse a correct build.

A content scan only sees text. A license stored in a compressed or binary
format, such as a PDF or a ``.docx``, never shows the marker bytes, so
:func:`find_proprietary_markers` reports no markers for it. A caller that must
fail closed therefore also checks :func:`is_utf8_text` and refuses a file that
does not decode as UTF-8, rather than treating a clean scan of it as proof.
``build_archive`` does this for the license, every ``oss/`` file and every
guide page and referenced asset, except a referenced raster image: an image is
binary by nature, so it is still scanned but not refused for failing to decode.
The scan does see an image's uncompressed text metadata, such as a PNG
``tEXt`` chunk, but not compressed text metadata, so ``build_archive`` also
walks every referenced image whose bytes are a PNG (see :func:`is_png`), or
that is named ``.png``, and refuses one that :func:`find_compressed_png_text`
reports on.

The marker phrases appear in this module's own source, which ships in the
wheel. Naming a phrase in order to detect it does not ship the proprietary text
it identifies, so this module is not itself a hit.
"""

import re
from collections.abc import Iterator
from pathlib import Path

PROPRIETARY_LICENSE_MARKERS: tuple[str, ...] = (
    "NVIDIA Software License Agreement",
    "Product-Specific Terms",
    "LicenseRef-NvidiaProprietary",
)
"""Phrases whose presence marks a file as proprietary NVIDIA license text."""

_WHITESPACE_RUN = re.compile(r"\s+")

_INVISIBLE_AND_HYPHEN_MAP = {
    # The zero-width space, non-joiner and joiner, and the zero-width no-break
    # space (byte-order mark).
    **{codepoint: None for codepoint in (0x200B, 0x200C, 0x200D, 0xFEFF)},
    # Every hyphen, so that whichever one a copy uses, or none, the marker still
    # matches: the ASCII hyphen-minus, the soft hyphen, the Unicode hyphens and
    # dashes U+2010 to U+2015, and the minus sign.
    **{codepoint: None for codepoint in (0x002D, 0x00AD, 0x2212)},
    **{codepoint: None for codepoint in range(0x2010, 0x2016)},
}


def _normalize(text: str) -> str:
    """Normalize text for marker matching.

    Deletes every whitespace run, the zero-width characters and every hyphen
    (the ASCII hyphen, the soft hyphen, the Unicode hyphens and dashes U+2010
    to U+2015, and the minus sign U+2212), and casefolds the result.
    """
    text = text.translate(_INVISIBLE_AND_HYPHEN_MAP)
    return _WHITESPACE_RUN.sub("", text).casefold()


def is_utf8_text(path: Path) -> bool:
    """Return whether a file decodes as UTF-8, so a marker scan of it is complete.

    Args:
        path: The file to check.

    Returns:
        ``True`` when every byte of the file decodes as UTF-8, and ``False``
        otherwise, for example for a PDF, a ``.docx`` or a Latin-1 text file.
    """
    try:
        path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def find_proprietary_markers(path: Path) -> list[str]:
    """Return the proprietary license markers that a file contains.

    The file is read as bytes and decoded as UTF-8 with undecodable bytes
    replaced, so a binary or non-UTF-8 file is scanned rather than raising. An
    empty result for such a file proves little, because a compressed format
    hides the marker bytes; use :func:`is_utf8_text` to refuse it instead.
    Matching ignores case, whitespace, invisible characters and hyphens: the
    marker and the file text are normalized as the module docstring describes
    before they are compared, so a marker still matches when it is wrapped
    across lines, including at its hyphen, carries a zero-width character, or
    spells its hyphen as a soft hyphen, a Unicode hyphen or dash, or a minus
    sign.

    Args:
        path: The file to scan.

    Returns:
        The entries of :data:`PROPRIETARY_LICENSE_MARKERS` found in the file,
        in the order they are declared there. An empty list means the file
        carries none of them.
    """
    content = _normalize(path.read_bytes().decode("utf-8", errors="replace"))
    return [
        marker
        for marker in PROPRIETARY_LICENSE_MARKERS
        if _normalize(marker) in content
    ]


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

_PNG_ZTXT = "zTXt chunk"
_PNG_COMPRESSED_ITXT = "compressed iTXt chunk"
_PNG_MALFORMED = "not a well-formed PNG"


def is_png(path: Path) -> bool:
    """Return whether a file's bytes start with the PNG signature.

    The check reads the content, not the name, so PNG bytes saved under another
    image suffix are still identified.

    Args:
        path: The file to check.

    Returns:
        ``True`` when the file starts with the 8-byte PNG signature.
    """
    with path.open("rb") as file:
        return file.read(len(_PNG_SIGNATURE)) == _PNG_SIGNATURE


def find_compressed_png_text(path: Path) -> list[str]:
    """Return what hides a PNG's text metadata from the marker scan.

    A PNG stores text metadata in ``tEXt``, ``zTXt`` and ``iTXt`` chunks. A
    ``tEXt`` chunk is plain text, which :func:`find_proprietary_markers` sees.
    A ``zTXt`` chunk is always compressed, and an ``iTXt`` chunk is compressed
    when its compression flag is set, so a marker in either never shows its
    bytes. The file is walked chunk by chunk, so the result does not depend on
    bytes that merely look like a chunk type. A file whose bytes
    are not exactly a PNG signature followed by a chunk list ending at an
    ``IEND`` chunk cannot be walked, so it is reported rather than taken as
    clean.

    Only text metadata is covered. Other compressed data in an image, such as
    its pixel data or a compressed ICC profile, is not text metadata and is not
    reported.

    Args:
        path: The PNG file to check.

    Returns:
        The distinct findings, in the order first met: ``"zTXt chunk"``,
        ``"compressed iTXt chunk"``, and ``"not a well-formed PNG"`` when the
        walk fails. An empty list means every text chunk in the file is
        uncompressed.
    """
    try:
        chunks = list(_png_chunks(path.read_bytes()))
    except _MalformedPng:
        return [_PNG_MALFORMED]
    findings = []
    for chunk_type, chunk_data in chunks:
        if chunk_type == b"zTXt":
            finding = _PNG_ZTXT
        elif chunk_type == b"iTXt" and _itxt_is_compressed(chunk_data):
            finding = _PNG_COMPRESSED_ITXT
        else:
            continue
        if finding not in findings:
            findings.append(finding)
    return findings


class _MalformedPng(Exception):
    """The bytes are not a PNG signature followed by a complete chunk list."""


def _png_chunks(data: bytes) -> Iterator[tuple[bytes, bytes]]:
    """Yield each chunk's type and data, through the ``IEND`` chunk.

    Raises:
        _MalformedPng: The signature is missing, a chunk runs past the end of
            the data, the data ends before an ``IEND`` chunk, or bytes follow
            it. Bytes after ``IEND`` are outside the chunk list and could hold
            anything, so a file that does not end there is not taken as clean.
    """
    if not data.startswith(_PNG_SIGNATURE):
        raise _MalformedPng
    offset = len(_PNG_SIGNATURE)
    while True:
        # A chunk is a 4-byte big-endian data length, a 4-byte type, the data
        # and a 4-byte CRC.
        length_end = offset + 4
        header_end = length_end + 4
        if header_end > len(data):
            raise _MalformedPng
        data_end = header_end + int.from_bytes(data[offset:length_end], "big")
        chunk_type = data[length_end:header_end]
        offset = data_end + 4
        if offset > len(data):
            raise _MalformedPng
        yield chunk_type, data[header_end:data_end]
        if chunk_type == b"IEND":
            if offset != len(data):
                raise _MalformedPng
            return


def _itxt_is_compressed(chunk_data: bytes) -> bool:
    """Return whether an ``iTXt`` chunk's compression flag is set.

    The chunk data starts with a null-terminated keyword, then the compression
    flag byte: 0 for plain text, 1 for compressed. A chunk too short to hold
    the flag is treated as compressed, so that it is reported, not passed.
    """
    keyword_end = chunk_data.find(b"\x00")
    if keyword_end < 0 or keyword_end + 1 >= len(chunk_data):
        return True
    return chunk_data[keyword_end + 1] != 0
