# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Build access records and write them to stdout.

Each record is written as one JSON line, ``{"type": "access", "access": {...}}``,
in both log formats. Within ``access`` the keys are, in order: ``transport``,
the header-map fields, ``operation`` (when the call matched a business
endpoint), ``endpoint``, ``request`` and ``response``. A record carries no
timestamp, ``service.name``, principal or trace ids of its own; the container
runtime and the log pipeline timestamp each line.

The six shapes are:

- **combined**: ``request: {params}`` and ``response: {status[, detail]}``;
- **item** (one of an unwound call's combined records, one per item):
  ``request: {index, params}`` and ``response: {status[, detail]}``, whose
  ``status`` is the call's, repeated on every item record; only ``detail``
  can differ between them, when the handler set each item's own detail
  (``set_response_detail``) on a call that succeeded;
- **call-level** (a call rejected before its handler, or an unknown route or
  method): ``response: {status[, detail]}`` only;
- **opening** (a stream's first request): ``request: {index: 0, params}``
  only;
- **request message** (a later request message of a gRPC client- or
  bidirectional-streaming call, written when its handler calls
  ``record_request_message``): ``request: {index, params}`` only, where
  ``index`` is the message's position in the inbound stream;
- **closing** (how a stream ended): ``response: {final: true, status[,
  detail]}`` only.

``response.detail`` is omitted when it is empty. The records a call writes at
one moment (all the item records of an unwound call, for example) go out in
one write.
"""

import json
import logging
import sys
from collections.abc import Iterable, Mapping
from typing import Any, Final

logger = logging.getLogger(__name__)

# The json.dumps settings every access record is written with. written_length
# measures a value with the same settings, so a length bound counts exactly
# what is written (ensure_ascii is on: a non-ASCII character takes 6 or 12
# bytes as a \uXXXX escape).
_JSON_SETTINGS: Final[dict[str, Any]] = {"default": str}


def access_record(
    transport: str,
    endpoint: str,
    *,
    header_fields: Iterable[tuple[str, str]] = (),
    operation: str | None = None,
    request: Mapping[str, Any] | None = None,
    response: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Return the ``access`` object of one record, with its keys in order.

    :param transport: ``"REST"`` or ``"gRPC"``
    :param endpoint: ``{METHOD} {route template}`` or the raw ``{METHOD}
        {path}`` for REST; the full method path for gRPC
    :param header_fields: The call's header-map fields
    :param operation: The reported operation name; omitted when None
    :param request: The ``request`` object; omitted when None
    :param response: The ``response`` object; omitted when None
    :return: The ``access`` object
    """
    access: dict[str, Any] = {"transport": transport}
    for field, value in header_fields:
        access[field] = value
    if operation is not None:
        access["operation"] = operation
    access["endpoint"] = endpoint
    if request is not None:
        access["request"] = dict(request)
    if response is not None:
        access["response"] = dict(response)
    return access


def response_object(
    status: int, detail: Mapping[str, Any] | None = None, *, final: bool = False
) -> dict[str, Any]:
    """
    Return a record's ``response`` object.

    :param status: The HTTP status code, or the numeric gRPC status code
    :param detail: The ``detail`` object; omitted when None or empty
    :param final: True only for a stream's closing record
    :return: The ``response`` object
    """
    response: dict[str, Any] = {"final": True} if final else {}
    response["status"] = status
    if detail:
        response["detail"] = dict(detail)
    return response


def indexed_request(index: int, params: Mapping[str, Any]) -> dict[str, Any]:
    """Return a ``request`` object that carries ``index`` and then ``params``."""
    return {"index": index, "params": dict(params)}


def opening_request(params: Mapping[str, Any]) -> dict[str, Any]:
    """Return the ``request`` object of a stream's opening record."""
    return indexed_request(0, params)


def combined_request(params: Mapping[str, Any]) -> dict[str, Any]:
    """Return the ``request`` object of a combined record."""
    return {"params": dict(params)}


def combined_requests(
    items: Iterable[Mapping[str, Any]], *, indexed: bool
) -> list[dict[str, Any]]:
    """
    Return the ``request`` objects of a call's combined records.

    :param items: The params of each record, in order
    :param indexed: True for an unwound call, whose item records each carry
        ``request.index`` (their 0-based position); False for unindexed ones
    :return: One ``request`` object per item
    """
    if indexed:
        return [indexed_request(index, params) for index, params in enumerate(items)]
    return [combined_request(params) for params in items]


def write_records(accesses: Iterable[Mapping[str, Any]]) -> None:
    """
    Write a call's access records to stdout, one complete JSON line each.

    Every line is built in full first, then all of them are written with a
    single ``write`` call on the ``sys.stdout`` of the moment, and flushed
    once. The logging ``StreamHandler`` shares ``sys.stdout`` but not its lock
    with this function, and one write of whole lines keeps the two from
    interleaving within a line; it also keeps the item records of an unwound
    call together, with one flush instead of one per item.

    No logger is involved, so records are written whatever the log level and
    whatever any logger's level or propagation: when access logs are on, the
    enable switch is the only thing that turns records off. ``json.dumps``
    escapes newlines and non-ASCII characters, so each line holds exactly one
    newline, at its end. A value that is not JSON-serializable is written with
    ``str``.

    This function never raises: a failure, including one record that cannot be
    serialized, writes none of the records and is reported by one WARNING that
    names the exception class only, so writing records can never fail a call.

    :param accesses: The records' ``access`` objects, in order
    """
    try:
        text = "".join(
            json.dumps({"type": "access", "access": access}, **_JSON_SETTINGS) + "\n"
            for access in accesses
        )
        stream = sys.stdout
        stream.write(text)
        stream.flush()
    except Exception as exc:
        logger.warning("Could not write an access record: %s", type(exc).__name__)


def written_length(value: str) -> int:
    """
    Return the length a string value takes in a written access record.

    The measure is ``len(json.dumps(value, <the record writer's settings>)) -
    2``: the length of the value's JSON string without its two quotes, with
    every escape counted in full, so a non-ASCII character counts 6 or 12
    (one or two ``\\uXXXX`` escapes) and a newline 2. It matches the record
    writer exactly, because ``write_records`` and this function both use the
    same ``json.dumps`` settings. Use it to bound what a params extractor or
    ``set_response_detail`` adds to a record, so the bound counts what is
    written.

    It measures a ``str`` only. Call it on a value already known to be a
    ``str``: anything else raises ``TypeError``, and a params extractor that
    raises has its record carry ``params: {}``, with a WARNING.

    :param value: The string to measure
    :return: Its written length, in characters
    :raises TypeError: If ``value`` is not a ``str``
    """
    if not isinstance(value, str):
        raise TypeError(f"written_length measures a str, not {type(value).__name__}")
    return len(json.dumps(value, **_JSON_SETTINGS)) - 2


def write_record(access: Mapping[str, Any]) -> None:
    """
    Write one access record to stdout as one complete JSON line.

    This is ``write_records`` with a single record: one ``write``, one flush,
    no logger, and never an exception.

    :param access: The record's ``access`` object
    """
    write_records((access,))
