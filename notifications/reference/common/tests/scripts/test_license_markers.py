# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the license_markers module."""

import zlib

import pytest

from notification_common.scripts.license_markers import (
    PROPRIETARY_LICENSE_MARKERS,
    find_compressed_png_text,
    find_proprietary_markers,
    is_png,
    is_utf8_text,
)
from tests.scripts.conftest import PNG_BYTES, PNG_SIGNATURE, png_bytes, png_chunk

APACHE_TEXT = (
    "                                 Apache License\n"
    "                           Version 2.0, January 2004\n"
    "                        http://www.apache.org/licenses/\n"
    "\n"
    "   TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION\n"
    "\n"
    '   Licensed under the Apache License, Version 2.0 (the "License");\n'
    "   you may not use this file except in compliance with the License.\n"
    "   SPDX-License-Identifier: Apache-2.0\n"
)
"""Apache-2.0 license text, which must never read as proprietary."""

UNDECODABLE_BYTES = b"\xff\xfe\x80\x81"
"""Bytes that are not valid UTF-8 in any position."""


@pytest.fixture
def write_bytes(tmp_path):
    """Return a helper that writes raw bytes to a file under ``tmp_path``."""

    def _write(name, content):
        path = tmp_path / name
        path.write_bytes(content)
        return path

    return _write


class TestFindProprietaryMarkers:
    """Tests for the find_proprietary_markers function."""

    @pytest.mark.parametrize("marker", PROPRIETARY_LICENSE_MARKERS)
    def test_detects_each_marker(self, write_py, marker):
        path = write_py("terms.txt", f"Preamble.\nThis is the {marker}.\n")

        assert find_proprietary_markers(path) == [marker]

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param(
                "This Agreement is an exhibit to the NVIDIA Software License "
                "Agreement and is incorporated as an integral part of it.\n",
                id="sla-running-text",
            ),
            pytest.param(
                "These Product-Specific Terms for NVIDIA Omniverse govern use.\n",
                id="product-terms-running-text",
            ),
            pytest.param(
                "# SPDX-License-Identifier: LicenseRef-NvidiaProprietary\n",
                id="proprietary-spdx-header",
            ),
        ],
    )
    def test_detects_real_proprietary_phrasing(self, write_py, text):
        # Literal phrasing from the real documents, independent of the marker
        # tuple: a marker deleted from it or mistyped there fails here.
        path = write_py("terms.txt", text)

        assert find_proprietary_markers(path) != []

    def test_matches_uppercase_heading(self, write_py):
        # The Omniverse Product-Specific Terms print their title in capitals.
        path = write_py("terms.txt", "PRODUCT-SPECIFIC TERMS FOR NVIDIA OMNIVERSE\n")

        assert find_proprietary_markers(path) == ["Product-Specific Terms"]

    @pytest.mark.parametrize(
        "wrapped",
        [
            pytest.param("Product-\nSpecific Terms", id="at-hyphen"),
            pytest.param("Product-Specific\n   Terms", id="between-words"),
            pytest.param("Product-Specific\r\n\tTerms", id="crlf-and-tab"),
        ],
    )
    def test_matches_marker_wrapped_across_lines(self, write_py, wrapped):
        # A re-wrapped copy moves a line break into the phrase. A wrap at the
        # hyphen leaves no space between the halves, so collapsing whitespace
        # to one space would miss it; deleting whitespace must not.
        path = write_py("terms.txt", f"These are the {wrapped} of the exhibit.\n")

        assert find_proprietary_markers(path) == ["Product-Specific Terms"]

    @pytest.mark.parametrize(
        "text, marker",
        [
            pytest.param(
                "Product\u00adSpecific Terms",
                "Product-Specific Terms",
                id="soft-hyphen-for-hyphen",
            ),
            pytest.param(
                "Prod\u00aduct-Specific Terms",
                "Product-Specific Terms",
                id="soft-hyphen-inside-word",
            ),
            pytest.param(
                "Product\u2011Specific Terms",
                "Product-Specific Terms",
                id="non-breaking-hyphen",
            ),
            pytest.param(
                "Product\u2015Specific Terms",
                "Product-Specific Terms",
                id="horizontal-bar",
            ),
            pytest.param(
                "Product\u2212Specific Terms",
                "Product-Specific Terms",
                id="minus-sign",
            ),
            pytest.param(
                "ProductSpecific Terms",
                "Product-Specific Terms",
                id="no-hyphen",
            ),
            pytest.param(
                "NVI\u200dDIA Software License Agreement",
                "NVIDIA Software License Agreement",
                id="zero-width-joiner-in-word",
            ),
            pytest.param(
                "SPDX-License-Identifier: LicenseRef-Nvidia\ufeffProprietary",
                "LicenseRef-NvidiaProprietary",
                id="byte-order-mark-in-word",
            ),
        ],
    )
    def test_matches_marker_with_hyphen_variant_or_invisible_character(
        self, write_py, text, marker
    ):
        # Literal phrasing, independent of the marker tuple. Text copied out of
        # a word processor or a PDF spells the hyphen another way, or none, and
        # can carry a zero-width character inside a word.
        path = write_py("terms.txt", f"These are the {text} of the exhibit.\n")

        assert find_proprietary_markers(path) == [marker]

    def test_returns_every_marker_in_declaration_order(self, write_py):
        path = write_py("terms.txt", "\n".join(reversed(PROPRIETARY_LICENSE_MARKERS)))

        assert find_proprietary_markers(path) == list(PROPRIETARY_LICENSE_MARKERS)

    def test_returns_empty_for_apache_text(self, write_py):
        path = write_py("LICENSE", APACHE_TEXT)

        assert find_proprietary_markers(path) == []

    def test_returns_empty_for_undecodable_bytes(self, write_bytes):
        path = write_bytes("logo.png", UNDECODABLE_BYTES)

        assert find_proprietary_markers(path) == []

    def test_detects_marker_beside_undecodable_bytes(self, write_bytes):
        # The replacement characters do not hide a marker in a non-UTF-8 file.
        marker = PROPRIETARY_LICENSE_MARKERS[0]
        path = write_bytes(
            "terms.bin", UNDECODABLE_BYTES + marker.encode() + UNDECODABLE_BYTES
        )

        assert find_proprietary_markers(path) == [marker]


class TestIsUtf8Text:
    """Tests for the is_utf8_text function."""

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param("Grüße, Apache-2.0\n".encode("utf-8"), id="utf-8"),
            pytest.param("Apache-2.0\n".encode("utf-8-sig"), id="utf-8-with-bom"),
            pytest.param(b"", id="empty"),
        ],
    )
    def test_returns_true_for_utf8_text(self, write_bytes, content):
        path = write_bytes("NOTICE.txt", content)

        assert is_utf8_text(path) is True

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", id="png-header"),
            pytest.param("Grüße, Apache-2.0\n".encode("latin-1"), id="latin-1"),
            pytest.param(UNDECODABLE_BYTES, id="undecodable-bytes"),
        ],
    )
    def test_returns_false_for_invalid_utf8(self, write_bytes, content):
        path = write_bytes("NOTICE.bin", content)

        assert is_utf8_text(path) is False


ZTXT_CHUNK = png_chunk(b"zTXt", b"Copyright\x00\x00" + zlib.compress(b"Terms"))
"""A ``zTXt`` chunk: keyword, compression method and compressed text."""

COMPRESSED_ITXT_CHUNK = png_chunk(
    b"iTXt", b"Copyright\x00\x01\x00en\x00\x00" + zlib.compress(b"Terms")
)
"""An ``iTXt`` chunk whose compression flag, after the keyword, is set."""

ZTXT_FINDING = "zTXt chunk"
COMPRESSED_ITXT_FINDING = "compressed iTXt chunk"
MALFORMED_FINDING = "not a well-formed PNG"


def _with_bad_crc(chunk):
    """Return ``chunk`` with the last byte of its CRC changed."""
    return chunk[:-1] + bytes([chunk[-1] ^ 0xFF])


class TestIsPng:
    """Tests for the is_png function."""

    @pytest.mark.parametrize(
        "name, content",
        [
            pytest.param("image.png", PNG_BYTES, id="png"),
            pytest.param("image.jpg", PNG_BYTES, id="png-bytes-named-jpg"),
            pytest.param("image.png", PNG_SIGNATURE, id="signature-only"),
        ],
    )
    def test_returns_true_for_png_signature(self, write_bytes, name, content):
        """Test that a file starting with the PNG signature is a PNG."""
        assert is_png(write_bytes(name, content)) is True

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(b"", id="empty"),
            pytest.param(PNG_SIGNATURE[:-1], id="short-signature"),
            pytest.param(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00", id="jpeg"),
            pytest.param(b"Not an image\n", id="text"),
        ],
    )
    def test_returns_false_without_png_signature(self, write_bytes, content):
        """Test that a file not starting with the PNG signature is not a PNG."""
        assert is_png(write_bytes("image.png", content)) is False


class TestFindCompressedPngText:
    """Tests for the find_compressed_png_text function."""

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(PNG_BYTES, id="no-text"),
            pytest.param(
                png_bytes(png_chunk(b"tEXt", b"Copyright\x00Terms")), id="text"
            ),
            pytest.param(
                png_bytes(png_chunk(b"iTXt", b"Copyright\x00\x00\x00en\x00\x00Terms")),
                id="uncompressed-itxt",
            ),
            pytest.param(
                png_bytes(png_chunk(b"iTXt", b"\x00\x00\x00\x00\x00Terms")),
                id="uncompressed-itxt-empty-keyword",
            ),
            # The CRC is not checked: the walk needs only the lengths.
            pytest.param(
                png_bytes(_with_bad_crc(png_chunk(b"tEXt", b"Copyright\x00Terms"))),
                id="bad-crc",
            ),
        ],
    )
    def test_returns_empty_for_scannable_png(self, write_bytes, content):
        """Test that a PNG whose text chunks are all uncompressed is clean."""
        assert find_compressed_png_text(write_bytes("image.png", content)) == []

    @pytest.mark.parametrize(
        "chunk, finding",
        [
            pytest.param(ZTXT_CHUNK, ZTXT_FINDING, id="ztxt"),
            pytest.param(
                COMPRESSED_ITXT_CHUNK, COMPRESSED_ITXT_FINDING, id="compressed-itxt"
            ),
            # An iTXt chunk too short to hold the flag is reported, not passed.
            pytest.param(
                png_chunk(b"iTXt", b"Copyright\x00"),
                COMPRESSED_ITXT_FINDING,
                id="itxt-keyword-only",
            ),
            pytest.param(
                png_chunk(b"iTXt", b"Copyright"),
                COMPRESSED_ITXT_FINDING,
                id="itxt-without-keyword-end",
            ),
        ],
    )
    def test_reports_compressed_text_chunk(self, write_bytes, chunk, finding):
        """Test that a compressed text chunk is reported by its kind."""
        path = write_bytes("image.png", png_bytes(chunk))

        assert find_compressed_png_text(path) == [finding]

    def test_reports_each_finding_once_in_order_met(self, write_bytes):
        """Test that the findings are distinct and in the order first met."""
        path = write_bytes(
            "image.png", png_bytes(COMPRESSED_ITXT_CHUNK, ZTXT_CHUNK, ZTXT_CHUNK)
        )

        assert find_compressed_png_text(path) == [
            COMPRESSED_ITXT_FINDING,
            ZTXT_FINDING,
        ]

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(b"", id="empty"),
            pytest.param(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00", id="no-signature"),
            pytest.param(PNG_SIGNATURE, id="signature-only"),
            pytest.param(PNG_SIGNATURE + b"\x00\x00\x00", id="truncated-header"),
            pytest.param(PNG_BYTES[:-2], id="truncated-chunk"),
            pytest.param(
                PNG_SIGNATURE + png_chunk(b"IHDR", b"\x00" * 13), id="no-iend"
            ),
            pytest.param(PNG_BYTES + b"\x00", id="trailing-byte"),
            pytest.param(PNG_BYTES + ZTXT_CHUNK, id="chunk-after-iend"),
        ],
    )
    def test_reports_png_that_cannot_be_walked(self, write_bytes, content):
        """Test that bytes that are not exactly a PNG chunk list are reported."""
        path = write_bytes("image.png", content)

        assert find_compressed_png_text(path) == [MALFORMED_FINDING]
