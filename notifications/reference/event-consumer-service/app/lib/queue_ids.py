# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The contract for client-supplied queue ids and reconnect tokens.

A durable queue id and a non-durable stream's reconnect token both end up in a
broker queue name, so both are bounded here, once. The gRPC surface checks
them through ``validate_queue_id`` and ``validate_reconnect_token``, the REST
surface through a declarative ``pattern=`` built from ``QUEUE_ID_PATTERN`` and
``RECONNECT_TOKEN_PATTERN``, and the core applies the queue-id bound where
every durable operation funnels.
"""

import re

from notification_common.errors.errors import UnprocessableError

# Single source of truth for client-supplied `queue_id` validation, shared by
# the gRPC servicer (through `validate_queue_id` below) and the REST Pydantic
# models and query parameters (through a declarative `pattern=`). The pattern
# excludes `:` (the `_queue_name` separator) and its `{1,200}` length bound
# keeps the full broker name under RabbitMQ's 255-byte limit: `event-queue:`
# plus a 200-byte id is 212 bytes for a durable queue, and 215 for a
# non-durable one once the `:nd` suffix is appended.
#
# The bound is enforced where every surface funnels rather than surface by
# surface: `DurableQueueConsumer` applies it in `create_queue` and in its
# `get_queue` override, which is the one door the consume, update, and delete
# paths all go through. The gRPC servicer and the REST Pydantic models check
# it again at their own boundary, so a malformed id is refused before it
# reaches a log line or a span attribute, and so the REST constraint appears
# in the generated OpenAPI document -- but those boundary checks are now a
# fast fail in front of the invariant rather than the invariant itself.
QUEUE_ID_PATTERN = r"^[A-Za-z0-9._-]{1,200}$"

# How much of an over-long queue id is echoed back in the rejection message.
# The value is client-controlled and unbounded until this check runs, and the
# message travels: the rejection is a `NotificationBaseException`, whose text
# `describe_exception` renders, so `ExceptionInterceptor` logs it in its ERROR
# line and records it on the call's span before it is returned. Echoing
# enough to recognise the id costs nothing; echoing all of it turns one
# rejected request into a log line as large as the request was.
_QUEUE_ID_ECHO_LIMIT = 64


def validate_queue_id(queue_id: str) -> None:
    """
    Reject a client-supplied durable queue id that fails the shared pattern.

    This is the gRPC half of the enforcement described above; the REST half is
    declarative, so both halves reject the same ids for the same reason.
    ``UnprocessableError`` is the class create has always raised here, and the
    shared error mapping renders it as gRPC ``INVALID_ARGUMENT`` (HTTP 422),
    matching what the Pydantic ``pattern`` produces on the REST surfaces.

    Validation always runs before the broker is contacted, and at the API
    boundary it runs before a channel is checked out to talk to it. An
    over-long id would otherwise die building the AMQP frame, where pamqp
    raises a bare ``ValueError("Max length exceeded for queue")`` -- a
    message about a broker-name limit the caller never chose, arriving from
    a layer that names neither the field nor the rule it broke.

    The rejected id is echoed, because a caller with several queues needs to
    know which one it got wrong, but only its first
    ``_QUEUE_ID_ECHO_LIMIT`` characters, with the real length appended so a
    length problem is still diagnosable from the message alone.

    :param queue_id: The client-supplied id to check.
    :raises UnprocessableError: If the id does not match ``QUEUE_ID_PATTERN``.
    """
    if not re.fullmatch(QUEUE_ID_PATTERN, queue_id):
        raise UnprocessableError(
            f"Invalid queue_id '{_truncate_queue_id(queue_id)}': "
            f"must match {QUEUE_ID_PATTERN}"
        )


def _truncate_queue_id(queue_id: str) -> str:
    """
    Render a rejected queue id short enough to log.

    :param queue_id: The client-supplied id being reported.

    :return: The id itself when it is already short, otherwise its first
        ``_QUEUE_ID_ECHO_LIMIT`` characters followed by an ellipsis and the
        length that was actually submitted.
    """
    if len(queue_id) <= _QUEUE_ID_ECHO_LIMIT:
        return queue_id
    return f"{queue_id[:_QUEUE_ID_ECHO_LIMIT]}... ({len(queue_id)} characters)"


# Single source of truth for the client-supplied `reconnect_token` bound,
# shared by the gRPC servicer (through `validate_reconnect_token` below) and
# the REST query parameter and header (through a declarative `pattern=`).
# A reconnect token IS a non-durable queue id, so it lands in a broker name
# the same way a durable id does: `event-queue:` plus the token plus `:nd` is
# 215 bytes at this bound, inside RabbitMQ's 255-byte limit. The number
# deliberately matches the `{1,200}` bound in QUEUE_ID_PATTERN so both kinds
# of id spend the same share of that byte budget.
RECONNECT_TOKEN_MAX_LENGTH = 200

# The full constraint: printable ASCII, within the bound above. The alphabet
# is deliberately wide -- a token is opaque to the client, which only ever
# echoes back one the server minted (a 36-char uuid4), so a token that is
# merely unrecognized must still reach the lookup and fail as "queue not
# found" rather than be rejected as malformed. What it rules out is the
# character a broker queue name cannot carry at all: RabbitMQ's queue name is
# a shortstr, and pamqp's `Queue.Declare.validate()` rejects anything outside
# printable ASCII with a bare `ValueError('Invalid value for queue')` --
# raised deep in the AMQP frame build, after a channel has been checked out,
# and naming neither the field nor the rule it broke. Constraining the
# alphabet here is what keeps a token this service cannot possibly have
# minted an INVALID_ARGUMENT that says which field and why, and keeps "an
# unrecognized token of legal shape is reported NOT_FOUND" true.
#
# The length bound is interpolated from the constant above so there is one
# number, not two that can drift.
RECONNECT_TOKEN_PATTERN = rf"^[\x21-\x7e]{{1,{RECONNECT_TOKEN_MAX_LENGTH}}}$"


def validate_reconnect_token(reconnect_token: str) -> None:
    """
    Reject a client-supplied reconnect token that fails the shared pattern.

    This is the gRPC half of the enforcement described above; the REST half is
    declarative, so both halves reject the same tokens for the same reason.
    ``UnprocessableError`` is what the shared error mapping renders as gRPC
    ``INVALID_ARGUMENT``, matching the 422 the REST ``pattern`` produces.

    As with an over-long queue id, this runs before a channel is checked out
    to talk to the broker. A token the broker cannot name a queue with would
    otherwise die building the AMQP frame, where pamqp raises a bare
    ``ValueError`` -- a message about a broker-name limit the caller never
    chose, naming neither the field nor the rule it broke.

    Unlike the queue-id message, this one does not echo the offending value.
    A reconnect token is not a credential: presenting it requires a valid
    bearer token and every delivered event is authorized per principal by the
    permissions policy. It is the queue's identifier, though, so an authorized
    principal that obtains it could attach to the same stream and take a share
    of its events; it is kept out of telemetry as defense in depth -- and an
    error message travels into logs on both sides of the call. Everywhere else
    that needs to name a token -- a log line, a span attribute, a metric
    attribute -- goes
    through ``app.lib.queue_names.redact_reconnect_token`` for the same
    reason. The message therefore names the field and the rule instead, which
    is everything a caller needs and nothing a log reader should not see.

    A caller whose surface cannot tell an absent token from an empty one --
    proto3, where a string field defaults to "" -- must not call this for an
    absent token: the empty string names no queue and is rejected here, so
    the gRPC servicer checks for a token before asking whether it is a valid
    one.

    :param reconnect_token: The client-supplied token to check.
    :raises UnprocessableError: If the token does not match
        ``RECONNECT_TOKEN_PATTERN``.
    """
    if not re.fullmatch(RECONNECT_TOKEN_PATTERN, reconnect_token):
        raise UnprocessableError(
            f"Invalid reconnect_token: must be 1 to "
            f"{RECONNECT_TOKEN_MAX_LENGTH} printable ASCII characters "
            f"(no spaces, no control or non-ASCII characters)"
        )
