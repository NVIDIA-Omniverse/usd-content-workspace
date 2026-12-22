# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The service's access-log hooks, shared by the gRPC and the REST server.

With access logs on (OMNI_EVENTS_ACCESS_LOG_ENABLED), notification-common
writes access records for every business call on both transports. Both
``GrpcServer.access_log_hooks()`` and ``RestServer.access_log_hooks()`` return
``ACCESS_LOG_HOOKS``, so the two transports name, extract, redact and exclude
alike:

- **Operation names.** A REST route and the gRPC method that serve the same
  request report the same name. Each REST business route declares its
  operation name, one of the constants below, as its ``operation_id``, which
  is also its OpenAPI operationId, and the library reports a route's
  ``operation_id``; the gRPC methods' default names are the same names, so
  nothing is renamed. ``consume_durable_events_with_acks`` and
  ``manage_dead_lettered_events`` are gRPC-only. ``PUBLISHED_OPERATIONS`` is
  the complete set of reported names. The library refuses to start while the
  operation filter (OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS or
  OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS) names anything else, and the
  Helm chart keeps its own copy of the set to refuse the same names at
  render. The health and channel-pool metrics routes declare an
  ``operation_id`` too, but write no record, so they are not operations.
- **Params.** Each operation records what identifies its request, on both
  transports, built by ``app.lib.observability.access_log_params``:

  - ``consume_non_durable_events``: the filter groups the opening request
    named (``filter_groups``, with ``filter_group_count`` and
    ``filter_count``). Its ``reconnect_token`` and ``previous_filter_groups``
    are never read. On gRPC, each later request message that names a filter
    set writes a request-message record with the new set.
  - ``consume_durable_events``, ``consume_durable_events_with_acks`` and
    ``delete_durable_queue``: the durable queue id (``queue_id``).
  - ``create_durable_queue``: the queue id, when the request names one, and
    the filter groups it creates the queue with.
  - ``update_durable_queue``: the queue id and the ``new_filter_groups``,
    recorded under the same ``filter_groups`` key. The
    ``current_filter_groups`` are never read.
  - ``manage_dead_lettered_events``: nothing, since the session names no
    queue, unless its opening message already carries REPLAY or DISCARD
    actions, which are then listed with their delivery tags. Each later
    request message carrying REPLAY or DISCARD actions writes a
    request-message record listing them, with each held dead letter's origin
    queue, event type and resource id.

  The lists are bounded; see ``access_log_params``.
- **Redaction.** ``reconnect_token`` is removed from every record's params.
  No extractor records it; the redaction is a backstop for any default params
  that would carry it.
- **Exclusions.** The channel-pool metrics routes, which the autoscaler
  scrapes, write no record. The library already excludes the health, docs
  and OpenAPI paths and the gRPC health, reflection and discovery methods.

A record therefore never carries an event body, a binding key or a reconnect
token, and the library writes no principal field. It does carry the folder
paths a client subscribed to and the resource ids of the dead letters it
acted on, so access to the records must be restricted. A durable queue id is
recorded verbatim, as the service's log lines and spans record it.
"""

import json
import re

from typing import Any

from notification_common.access_log import AccessLogHooks, ParamsInput

from app.config.app_metadata import api_path_prefix
from app.lib.observability.access_log_params import (
    dead_letter_actions_params,
    filter_groups_params,
)
from app.lib.queue_ids import QUEUE_ID_PATTERN

# The operation names, each the default name of the gRPC method that serves the
# operation. A REST route that serves one declares it as its ``operation_id``.
CONSUME_NON_DURABLE_EVENTS = "consume_non_durable_events"
CONSUME_DURABLE_EVENTS = "consume_durable_events"
CONSUME_DURABLE_EVENTS_WITH_ACKS = "consume_durable_events_with_acks"
CREATE_DURABLE_QUEUE = "create_durable_queue"
UPDATE_DURABLE_QUEUE = "update_durable_queue"
DELETE_DURABLE_QUEUE = "delete_durable_queue"
MANAGE_DEAD_LETTERED_EVENTS = "manage_dead_lettered_events"

#: Every operation name the service's access records report, on either
#: transport. The REST routes declare these constants as their
#: ``operation_id``, so each is also an OpenAPI operationId. The library
#: refuses an operation filter that names anything else, and the Helm chart's
#: accessLogOperations helper holds its own copy of this set: change both
#: together.
PUBLISHED_OPERATIONS = frozenset(
    {
        CONSUME_NON_DURABLE_EVENTS,
        CONSUME_DURABLE_EVENTS,
        CONSUME_DURABLE_EVENTS_WITH_ACKS,
        CREATE_DURABLE_QUEUE,
        UPDATE_DURABLE_QUEUE,
        DELETE_DURABLE_QUEUE,
        MANAGE_DEAD_LETTERED_EVENTS,
    }
)

# The key a durable-queue operation's queue id is recorded under, on both
# transports. It is the name of the REST query parameter and of the gRPC and
# REST request field.
_QUEUE_ID = "queue_id"

_VALID_QUEUE_ID = re.compile(QUEUE_ID_PATTERN)


# Marks a REST body that has not been parsed yet, as distinct from one that
# was parsed and is not a JSON object (``None``).
_UNPARSED: Any = object()


def _json_body(params: ParamsInput) -> dict | None:
    """
    Return a REST call's body as a JSON object, or ``None``.

    ``None`` when the call has no body, or its body is not a JSON object.
    Never raises.
    """
    if not params.body:
        return None
    try:
        body = json.loads(params.body)
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def _queue_id_params(params: ParamsInput, body: Any = _UNPARSED) -> dict[str, str]:
    """
    Return ``{"queue_id": <id>}`` for a durable-queue call, or ``{}``.

    The id is read from where the call carries it: on gRPC, the request
    message (the first message of ConsumeDurableEventsWithAcks); on REST, the
    ``queue_id`` query parameter of the consume and delete routes, or the JSON
    body of the create and update routes.

    Only a valid id (``QUEUE_ID_PATTERN``) is recorded in ``request.params``.
    A gRPC call's params are built from the request message before the
    servicer validates it, and until then the id is client-controlled and
    unbounded. A rejected id still shows up, cut to its first 64 characters,
    in the rejection message: on gRPC that message is the record's
    ``response.detail.message``, and the exception interceptor's log line
    carries it too. A create that names no id, whose id the service
    generates, records none.

    Never raises: the library would record ``{}`` and log a WARNING, and a
    body this cannot read simply carries no id.

    :param body: The REST body as ``_json_body`` returned it, from a caller
        that also reads other body fields, so the body is parsed once per
        call. Left out, the body is parsed here, and only when the query
        parameters carry no id.
    """
    queue_id = None
    try:
        if params.message is not None:
            queue_id = getattr(params.message, _QUEUE_ID, None)
        else:
            queue_id = params.default_params.get(_QUEUE_ID)
            if queue_id is None:
                if body is _UNPARSED:
                    body = _json_body(params)
                if body is not None:
                    queue_id = body.get(_QUEUE_ID)
    except Exception:
        return {}
    if isinstance(queue_id, str) and _VALID_QUEUE_ID.fullmatch(queue_id):
        return {_QUEUE_ID: queue_id}
    return {}


def _body_field(params: ParamsInput, body: dict | None, name: str) -> Any:
    """
    Return a request field: the gRPC message's, or the REST JSON body's.

    ``body`` is the REST body as ``_json_body`` returned it. ``None`` when the
    call does not carry the field, or its body is not a JSON object.
    """
    if params.message is not None:
        return getattr(params.message, name, None)
    if body is None:
        return None
    return body.get(name)


def _query_json(value: Any) -> Any:
    """
    Parse a REST query parameter that carries JSON, or return ``None``.

    The library gives a repeated parameter as a list of its values; the route
    reads the last one, and so does this. Never raises.
    """
    if isinstance(value, list):
        value = value[-1] if value else None
    if not isinstance(value, str) or not value:
        return None
    try:
        return json.loads(value)
    except Exception:
        return None


def _non_durable_stream_params(params: ParamsInput) -> dict[str, Any]:
    """
    Return the filter groups a non-durable stream's opening request named.

    Read from the first request message's ``filter_groups`` on gRPC, and from
    the ``filter_groups`` query parameter on REST. These are the groups the
    request named, even where the route ignores them: on a REST reconnect
    through ``Last-Event-ID`` without ``previous_filter_groups``, the route
    drops the URL's groups, and that header never reaches the extractor. The
    reconnect token and ``previous_filter_groups`` are never read.
    """
    if params.message is not None:
        groups = getattr(params.message, "filter_groups", None)
    else:
        groups = _query_json(params.default_params.get("filter_groups"))
    return filter_groups_params(groups)


def _create_durable_queue_params(params: ParamsInput) -> dict[str, Any]:
    """Return a create's valid queue id, if it names one, and its filter groups."""
    body = _json_body(params) if params.message is None else None
    return {
        **_queue_id_params(params, body),
        **filter_groups_params(_body_field(params, body, "filter_groups")),
    }


def _update_durable_queue_params(params: ParamsInput) -> dict[str, Any]:
    """
    Return an update's valid queue id and its ``new_filter_groups``.

    The new groups are recorded under ``filter_groups``, the key every other
    operation uses, so one query covers them all. ``current_filter_groups``
    is never read.
    """
    body = _json_body(params) if params.message is None else None
    return {
        **_queue_id_params(params, body),
        **filter_groups_params(_body_field(params, body, "new_filter_groups")),
    }


def _dead_letter_session_params(params: ParamsInput) -> dict[str, Any]:
    """
    Return the opening params of a ``ManageDeadLetteredEvents`` session.

    The session works the deployment-wide dead-letter queue, so its opening
    message names no queue and records ``{}``. An opening message that already
    carries REPLAY or DISCARD actions lists them with their action and delivery
    tag only: this extractor has no access to the session's tracker, so it
    cannot describe the dead letters the tags name, even when the session
    already holds them. Later messages' actions are recorded by the servicer,
    with those details, one request-message record per message.
    """
    if params.message is None:
        return {}
    actions = dead_letter_actions_params(
        getattr(params.message, "actions", ()), held=None
    )
    return actions or {}


ACCESS_LOG_HOOKS = AccessLogHooks(
    # Keyed by the reported name, so each extractor runs on both transports.
    params_extractors={
        CONSUME_NON_DURABLE_EVENTS: _non_durable_stream_params,
        CONSUME_DURABLE_EVENTS: _queue_id_params,
        CONSUME_DURABLE_EVENTS_WITH_ACKS: _queue_id_params,
        CREATE_DURABLE_QUEUE: _create_durable_queue_params,
        UPDATE_DURABLE_QUEUE: _update_durable_queue_params,
        DELETE_DURABLE_QUEUE: _queue_id_params,
        MANAGE_DEAD_LETTERED_EVENTS: _dead_letter_session_params,
    },
    # The extractors never record the token; this backstop removes it from
    # any params that would otherwise carry it. Redaction runs after the
    # extractors, so a key listed here could never be recorded at all.
    redacted_params=("reconnect_token",),
    published_operations=PUBLISHED_OPERATIONS,
    # Exact request paths, one per prefix the REST router is mounted under
    # (see rest_server.py): the library compares the whole request path.
    excluded_paths=(
        "/api/v1/metrics/channel-pool",
        f"{api_path_prefix()}/metrics/channel-pool",
    ),
)
