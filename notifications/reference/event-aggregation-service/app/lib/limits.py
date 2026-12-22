# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Request limits shared by the REST and gRPC entry points.

Both APIs publish into the same RabbitMQ channel pool, so they have to agree
on how much work a single request may enqueue. REST applies these through its
Pydantic models; gRPC applies them in the servicer, refusing with
INVALID_ARGUMENT.
"""

import json
import re
from typing import Optional

MAX_BATCH_EVENTS = 1000

# Lengths in characters, as Pydantic's ``max_length`` counts them.
MAX_EVENT_TYPE_LENGTH = 256
MAX_RESOURCE_ID_LENGTH = 2048
MAX_OCCURRED_AT_LENGTH = 64

# The grammar of an event type. Both APIs enforce it, together with
# ``MAX_EVENT_TYPE_LENGTH``: REST declares both in its ``Event`` model, so they
# also appear in the OpenAPI document, and gRPC applies them in the servicer
# through ``event_type_violation``. Access records record only an event type
# that passes the same check (see ``app.lib.observability.access_log_hooks``).
# Match with ``re.fullmatch``: Python's ``$`` also matches before a trailing
# newline.
EVENT_TYPE_PATTERN = r"^[a-zA-Z0-9._-]+$"

_EVENT_TYPE_RE = re.compile(EVENT_TYPE_PATTERN)

MAX_EVENT_MESSAGE_BYTES = 64 * 1024


def message_size_violation(message: dict) -> Optional[str]:
    """Return why ``message`` is over the size limit, or ``None`` if it is not.

    The size is that of ``json.dumps(message)`` with the stdlib defaults, which
    is how ``OmniEvent`` serializes the message when it is published, so the
    limit bounds the bytes the message adds to the published event. The
    defaults include ``ensure_ascii=True``, which escapes every non-ASCII
    character, so the encoding is pure ASCII and its character count is its
    UTF-8 byte count.
    """
    size = len(json.dumps(message))
    if size <= MAX_EVENT_MESSAGE_BYTES:
        return None
    return (
        f"must be at most {MAX_EVENT_MESSAGE_BYTES} bytes when encoded as JSON, "
        f"but is {size}"
    )


def length_violation(value: str, limit: int) -> Optional[str]:
    """Return why ``value`` is longer than ``limit`` characters, or ``None``."""
    if len(value) <= limit:
        return None
    return f"must be at most {limit} characters, but is {len(value)}"


def event_type_violation(event_type: str) -> Optional[str]:
    """Return why ``event_type`` is not a valid event type, or ``None`` if it is.

    The checks run in this order, and the first that fails is reported:

    1. an empty type ``must be specified``, the wording the gRPC servicer also
       gives an unset ``occurred_at``, since proto3 sends an unset string as
       empty;
    2. a type over ``MAX_EVENT_TYPE_LENGTH`` characters gets the
       ``length_violation`` message, as REST checks length before the pattern;
    3. a type that is not a full match of ``EVENT_TYPE_PATTERN`` ``must match``
       it. ``fullmatch`` rather than ``match``, because the pattern's ``$`` also
       matches before a trailing newline.

    The result names the rule and never quotes ``event_type``. A caller embeds
    it in a ``BadRequestError``, whose text notification-common renders into
    its ERROR log line, the span's exception event and the access record, and
    a type outside the grammar can be anything a caller sent, an email address
    included.
    """
    if not event_type:
        return "must be specified"
    violation = length_violation(event_type, MAX_EVENT_TYPE_LENGTH)
    if violation:
        return violation
    if not _EVENT_TYPE_RE.fullmatch(event_type):
        return f"must match {EVENT_TYPE_PATTERN}"
    return None
