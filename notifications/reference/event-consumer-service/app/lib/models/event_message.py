# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
import re
import time
from typing import Optional

# Every exception class `EventMessage.from_body` raises for a body that is not a
# UTF-8 JSON object. `ValueError` covers a body that is not UTF-8
# (`UnicodeDecodeError`), is not JSON (`json.JSONDecodeError`), holds an integer
# longer than the interpreter's digit limit, or holds a string that cannot be
# encoded as UTF-8, such as a lone surrogate escape like `\ud800`
# (`UnicodeEncodeError`). A single leading UTF-8 byte-order mark is ignored, not
# raised for. `RecursionError` covers nesting deeper than the recursion limit; it
# subclasses `RuntimeError`, not `ValueError`. `TypeError` covers valid JSON whose top
# level is not an object. Any of them can quote the body in its message or attributes.
# Kept as a named constant so an except clause references it by name: Black 25 strips
# the parens from a one-line `except (A, B, C):`, and the parenless form fails to parse
# on Python 3.13.
UNPARSEABLE_BODY_EXC = (ValueError, TypeError, RecursionError)

# A JSON `\u` escape for a UTF-16 surrogate (U+D800 to U+DFFF), in either case.
# It is the only way a parsed value can hold a surrogate: the strict UTF-8
# decode rejects an encoded surrogate in the raw bytes. A match may be a valid
# escaped pair, or an escaped backslash followed by text that looks like one;
# `from_body` confirms with a round-trip only when this matches.
_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F]")


class EventMessage:
    def __init__(
        self,
        message: dict,
        processing_started_at: Optional[float] = None,
        delivery_tag: Optional[int] = None,
    ):
        self.message = message
        # Tracks when the event was first received from the message broker
        self.processing_started_at = processing_started_at or time.perf_counter()
        # Set when using client acks for durable consumption
        self.delivery_tag = delivery_tag

    @classmethod
    def from_body(cls, body: bytes) -> "EventMessage":
        """
        Parse a RabbitMQ delivery body into an ``EventMessage``.

        The body must be UTF-8 JSON whose top-level value is an object. It is
        decoded as UTF-8 explicitly rather than handed to ``json.loads`` as bytes, which
        would also accept UTF-16 and UTF-32. A single leading UTF-8 byte-order mark is
        ignored, as RFC 8259 allows; a second one is not, and fails the parse. The
        constructor accepts any value, so the top-level check is made here: an array,
        string, number, boolean or ``null`` would otherwise parse and fail later, where
        a reader calls ``.get`` on it.

        ``json.loads`` accepts a lone surrogate escape such as ``\\ud800`` and
        returns a string that cannot be encoded as UTF-8, so such a body is not
        a UTF-8 JSON object either; it would otherwise parse and fail later,
        wherever the object is re-encoded. It is rejected here, in a key or a
        value at any depth. The check re-serializes the parsed object only
        when the text holds a surrogate escape at all, so a body without one
        is parsed once.

        :param body: The raw delivery body.
        :returns: An ``EventMessage`` wrapping the parsed object.
        :raises: A member of ``UNPARSEABLE_BODY_EXC`` and nothing else for a
            body that cannot be parsed: ``ValueError`` (including
            ``UnicodeDecodeError``, ``json.JSONDecodeError``, and
            ``UnicodeEncodeError`` for a string that cannot be encoded as
            UTF-8, such as a lone surrogate escape), ``RecursionError``, or
            ``TypeError`` when the top-level value is not an object. The
            exception's message and attributes can quote the body -- a
            ``UnicodeDecodeError``'s or ``UnicodeEncodeError``'s ``.object``
            and a ``JSONDecodeError``'s ``.doc`` hold all of it -- so a caller
            must not keep the exception object, chain it, or log it; keep its
            class name at most.
        """
        text = body.decode("utf-8-sig")
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise TypeError(
                f"Event body must be a JSON object, not {type(parsed).__name__}"
            )
        if _SURROGATE_ESCAPE.search(text) is not None:
            # A strict UTF-8 encode raises UnicodeEncodeError for a lone
            # surrogate anywhere in the object; a valid pair was already
            # joined into one character by json.loads and encodes cleanly.
            json.dumps(parsed, ensure_ascii=False).encode("utf-8")
        return cls(parsed)

    @property
    def event_type(self) -> str:
        """Get the event type from the message, defaulting to 'unknown'."""
        return self.message.get("event_type") or "unknown"

    @property
    def processing_duration_ms(self) -> float:
        """Calculate processing duration from start time to now in milliseconds."""
        return (time.perf_counter() - self.processing_started_at) * 1000
