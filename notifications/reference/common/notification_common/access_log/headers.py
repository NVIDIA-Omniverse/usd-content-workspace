# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The header map: request headers copied onto every access record of a call.

``common_settings.access_log_headers`` (env OMNI_EVENTS_ACCESS_LOG_HEADERS)
maps a record field name to a request header name. ``effective_header_map``
reads it once and applies the specification's rules:

- an entry whose field is one of the reserved record keys (``transport``,
  ``operation``, ``endpoint``, ``request``, ``response``) is dropped, so the
  map can never override them;
- an entry whose header is a credential (``authorization``,
  ``proxy-authorization``, ``cookie``, ``set-cookie``, matched
  case-insensitively) is dropped, so a credential is never copied;
- each dropped entry logs one WARNING that names the field and the header,
  never a value.

At request time, a header is looked up case-insensitively and its first
occurrence is copied. A header that is absent or empty omits the field, and so
does one whose value is longer than ``ACCESS_LOG_MAX_HEADER_FIELD_LENGTH``
characters as written (see that constant). Such a value is omitted, never
truncated; the call's other mapped headers are copied as usual.
"""

import base64
import functools
import logging
from collections.abc import Iterable
from typing import Any, Final

from notification_common.access_log import records
from notification_common.config.common_settings import common_settings

logger = logging.getLogger(__name__)

RESERVED_FIELDS: Final = frozenset(
    {"transport", "operation", "endpoint", "request", "response"}
)
CREDENTIAL_HEADERS: Final = frozenset(
    {"authorization", "proxy-authorization", "cookie", "set-cookie"}
)

# The longest header-map value copied onto a record, counted as written
# (records.written_length: the JSON string without its quotes, with every
# escape counted in full, so a non-ASCII character counts 6 or 12). A longer
# value omits its field, never truncated. The bound stops one long header from
# pushing a record past the 16 KiB line length at which the container runtime
# (CRI) splits a stdout line, which some log collectors then fail to rejoin,
# breaking the record's JSON. Header values are client-controlled and can each
# be several KiB, while the services budget 8192 for what their params
# extractors add, so a few mapped headers at this bound still leave a record
# well under the split.
ACCESS_LOG_MAX_HEADER_FIELD_LENGTH: Final = 1024

_BINARY_METADATA_SUFFIX: Final = "-bin"

# The mapped header names already reported by a WARNING for a value omitted for
# its length, so each is reported at most once per process. It holds header
# names from the configured map only, so it never grows past the map's size.
# Tests reset it with ``_omitted_for_length.clear()``.
_omitted_for_length: set[str] = set()


@functools.cache
def effective_header_map() -> tuple[tuple[str, str], ...]:
    """
    Return the header map in effect, read once from the settings.

    The result is cached, so the settings are read and the WARNINGs for dropped
    entries are logged only on the first call. Both access-log adapters call it
    when they are built with access logs on, so the warnings appear at startup.

    :return: ``(field, lower-cased header name)`` pairs in configuration order
    """
    pairs = []
    for field, header in common_settings.access_log_headers.items():
        header_name = header.lower()
        if field in RESERVED_FIELDS:
            logger.warning(
                "Dropping access-log header map entry %r -> %r: %r is a "
                "reserved access record field",
                field,
                header,
                field,
            )
            continue
        if header_name in CREDENTIAL_HEADERS:
            logger.warning(
                "Dropping access-log header map entry %r -> %r: credential "
                "headers are never copied into access records",
                field,
                header,
            )
            continue
        pairs.append((field, header_name))
    return tuple(pairs)


def rest_header_fields(headers: Iterable[tuple[bytes, bytes]]) -> list[tuple[str, str]]:
    """
    Return the header fields of a REST request's access records.

    :param headers: The raw ``scope["headers"]`` of the request
    :return: ``(field, value)`` pairs, in header-map order, for each mapped
        header that is present, non-empty and within
        ``ACCESS_LOG_MAX_HEADER_FIELD_LENGTH`` as written; values are decoded
        as latin-1
    """
    header_map = effective_header_map()
    if not header_map:
        return []
    first: dict[str, bytes] = {}
    for name, value in headers:
        first.setdefault(name.decode("latin-1").lower(), value)
    fields = []
    for field, header in header_map:
        value = first.get(header)
        if value:
            _append_bounded(fields, field, header, value.decode("latin-1"))
    return fields


def grpc_header_fields(metadata: Iterable[Any] | None) -> list[tuple[str, str]]:
    """
    Return the header fields of a gRPC call's access records.

    gRPC metadata keys are lower case on the wire, so the configured header name
    is matched against the lower-cased key. The runtime has already decoded the
    base64 of a binary (``-bin``) value into bytes, so such a value is
    re-encoded and recorded in its base64 wire form; an ASCII value is copied
    as received.

    :param metadata: The call's ``invocation_metadata``, ``(key, value)`` pairs
    :return: ``(field, value)`` pairs, in header-map order, for each mapped key
        that is present, non-empty and within
        ``ACCESS_LOG_MAX_HEADER_FIELD_LENGTH`` as written
    """
    header_map = effective_header_map()
    if not header_map or not metadata:
        return []
    first: dict[str, Any] = {}
    for key, value in metadata:
        first.setdefault(str(key).lower(), value)
    fields = []
    for field, header in header_map:
        value = first.get(header)
        if not value:
            continue
        if isinstance(value, (bytes, bytearray, memoryview)):
            if header.endswith(_BINARY_METADATA_SUFFIX):
                value = base64.b64encode(bytes(value)).decode("ascii")
            else:
                value = bytes(value).decode("latin-1")
        _append_bounded(fields, field, header, str(value))
    return fields


def _append_bounded(
    fields: list[tuple[str, str]], field: str, header: str, value: str
) -> None:
    """
    Append a header field, unless its value is too long as written.

    An omitted value logs one WARNING per header name per process, naming the
    header and the written length, never the value.
    """
    length = records.written_length(value)
    if length <= ACCESS_LOG_MAX_HEADER_FIELD_LENGTH:
        fields.append((field, value))
        return
    if header not in _omitted_for_length:
        _omitted_for_length.add(header)
        logger.warning(
            "Omitting access-log header %r from a record: its value is %d "
            "characters as written, over the limit of %d; it is reported once",
            header,
            length,
            ACCESS_LOG_MAX_HEADER_FIELD_LENGTH,
        )
