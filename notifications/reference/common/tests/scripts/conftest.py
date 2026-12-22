# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Fixtures and helpers shared by the tests of the scripts."""

import zlib

import pytest

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
"""The 8-byte signature every PNG starts with; its first byte is not UTF-8."""


def png_chunk(chunk_type, data):
    """Return a PNG chunk: its data length, type, data and a correct CRC."""
    crc = zlib.crc32(chunk_type + data)
    return len(data).to_bytes(4, "big") + chunk_type + data + crc.to_bytes(4, "big")


_PNG_IHDR = png_chunk(b"IHDR", b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x00\x00\x00\x00")
"""The header chunk of a 1x1, 8-bit greyscale image."""

_PNG_IDAT = png_chunk(b"IDAT", zlib.compress(b"\x00\x00"))
"""The pixel data of a 1x1 image: one filter byte and one black pixel."""

_PNG_IEND = png_chunk(b"IEND", b"")
"""The chunk that ends every PNG."""


def png_bytes(*chunks):
    """Return a well-formed minimal PNG with ``chunks`` inserted before ``IEND``."""
    return PNG_SIGNATURE + _PNG_IHDR + _PNG_IDAT + b"".join(chunks) + _PNG_IEND


PNG_BYTES = png_bytes()
"""A well-formed 1x1 PNG with no text metadata, which does not decode as UTF-8."""


def write_file(root, relpath, content):
    """Write a file at ``relpath`` under ``root`` and return its path.

    Text is written as UTF-8 and bytes as they are. Any missing parent
    directories are created first.
    """
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


@pytest.fixture
def write_py(tmp_path):
    """Return a helper that writes a text file under ``tmp_path``.

    The helper takes a path relative to ``tmp_path`` (normally a ``.py``
    module, though any text file works) and the file's content, creates any
    missing parent directories and returns the written path, so tests build a
    mini project tree without hardcoding line numbers.
    """

    def _write(relpath, content):
        return write_file(tmp_path, relpath, content)

    return _write
