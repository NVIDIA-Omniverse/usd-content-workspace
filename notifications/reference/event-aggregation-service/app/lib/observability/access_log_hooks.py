# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The service's access-log hooks, shared by the gRPC and the REST server.

With access logs on (OMNI_EVENTS_ACCESS_LOG_ENABLED), notification-common
writes access records for every business call the operation filter keeps, on
both transports. A call the filter drops writes no record, not even the
call-level record of a 401 or 413 refusal. Both
``GrpcServer.access_log_hooks()`` and ``RestServer.access_log_hooks()`` return
``ACCESS_LOG_HOOKS``, so the two transports name and extract alike:

- **Operation names.** The library's defaults already match across the
  transports: the ``PublishEvent`` and ``BatchPublishEvents`` methods and the
  two publish routes all report the operation names ``publish_event`` and
  ``batch_publish_events`` (the module's ``PUBLISH_EVENT`` and
  ``BATCH_PUBLISH_EVENTS``). Nothing is renamed. A gRPC method's name is its
  method name in snake case. A REST route's name is its declared
  ``operation_id``, which the library reads before the route's name, and which
  is also the route's operationId in the OpenAPI document. The publish routes
  declare these two constants as their ``operation_id``.
- **Published operations.** ``publish_event`` and ``batch_publish_events`` are
  the service's complete set of published operations, given to the library as
  ``published_operations``. The operation filter
  (OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS and
  OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS) can name only these: while access
  logs are on, the library refuses to start on any other name, or on both
  lists set. The Helm chart's accessLogOperations helper holds its own copy of
  the set.
- **Params.** ``request.params`` holds at most an event's ``event_type`` and
  its ``resource_id``, each only when both APIs accept it, and each checked on
  its own, so one being left out never drops the other:

  - the type only when ``event_type_violation`` passes it, that is, a
    non-empty type of at most ``MAX_EVENT_TYPE_LENGTH`` characters of
    ``EVENT_TYPE_PATTERN``;
  - the resource ID only when it is a non-empty string that
    ``length_violation`` passes at ``MAX_RESOURCE_ID_LENGTH``, the servicer's
    own check, and that is at most ``MAX_WRITTEN_RESOURCE_ID_CHARS`` long as
    the record writes it, measured by notification-common's ``written_length``
    with its record writer's own JSON settings. An absent or null resource,
    an empty or non-string ID, or an ID over either limit is left out.

  Neither is ever truncated, so a recorded value always equals the published
  one. Nothing else of an event is recorded: not its message or its
  occurred_at. Neither the service nor the library adds the caller's identity;
  a record carries it only when the operator maps a request header that holds
  it onto records (OMNI_EVENTS_ACCESS_LOG_HEADERS), which is recorded as sent.
  Recording the resource ID was a user decision of 2026-11-17, so that a
  record can be tied to the file it is about.
- **Outcomes.** The handlers report each published event's outcome into the
  record's ``response.detail`` (see ``app.lib.observability.access_log_outcomes``).
- **Batches.** A batch publish of at most ``MAX_BATCH_EVENTS`` events unwinds
  into one record per event, in order, with ``request.index`` equal to the
  event's position. An entry that is not an event object gets an empty
  placeholder, so the index stays aligned with the request's ``events``. An
  empty batch writes one record with empty params. A batch over the cap writes
  one record with empty params: the API refuses that call (gRPC in the
  servicer; on REST the model refuses it before the handler, so the extractor
  never runs), and one refused call writes one record, not one per event.
- **Redaction and exclusions.** None are added. The routes declare no path or
  query parameters, so the default params are always empty, and the
  extractors are allow-lists, which a deny-list could only duplicate. Every
  non-business path and method the service serves (health, docs, OpenAPI, and
  the gRPC health, reflection and discovery capability calls of every version)
  is already in the library's defaults.

Why the event-type and resource-ID checks live here as well as in the
servicer: the gRPC extractor runs on the request message as the client sent
it, after authentication but before the servicer validates anything, and a
call the servicer then refuses still writes its records, one per event for a
batch. So the extractor sees values the API refuses. Recording only values the
API accepts keeps unvalidated caller text out of the records and makes the two
transports' records equal for every valid request. The checks are the
servicer's own ``event_type_violation`` and ``length_violation``, so what is
recorded and what is accepted cannot drift apart.

The REST extractor runs only for a request whose handler was reached, which
means FastAPI has already validated the body; a request refused earlier (401,
413, 422) writes a call-level record without calling it. The exception is a
route dependency that fails: FastAPI resolves dependencies before it validates
the body, and the library counts a routed request as reaching its handler, so
such a call reaches the extractor with a parsed but unvalidated body. The
checks and the never-raise rule already cover that, which is why the REST side
keeps them. A deployment is not expected to reach it: the authentication
middleware refuses an unauthenticated request before routing (see
``app.lib.auth.authenticate``). The extractor re-parses the body bytes with the
stdlib ``json.loads``, the parser Starlette's ``Request.json()`` uses, so the
values it records are the ones the handler validated and published.

The extractors never raise. Malformed input, such as the partial body of a
request whose client disconnected while it was being read, yields empty
params.
"""

import json
from collections.abc import Mapping, Sequence
from typing import Any

from notification_common.access_log import (
    AccessLogHooks,
    ParamsInput,
    written_length,
)

from app.lib.limits import (
    MAX_BATCH_EVENTS,
    MAX_RESOURCE_ID_LENGTH,
    event_type_violation,
    length_violation,
)

# The service's published operations: the names its access records report.
PUBLISH_EVENT = "publish_event"
BATCH_PUBLISH_EVENTS = "batch_publish_events"

# The most characters a recorded resource ID takes in the record as written,
# as notification-common's ``written_length`` measures it with its record
# writer's own JSON settings, escapes included. It is the same number the
# Event Consumer Service uses for a record's listed text in total; here it
# bounds the resource ID alone, and a valid event type adds at most
# MAX_EVENT_TYPE_LENGTH ASCII characters. The API's own limit,
# MAX_RESOURCE_ID_LENGTH, counts characters as sent: 2048 characters outside
# the Basic Multilingual Plane are written as 2048 twelve-character escape
# pairs, about 24.6 KB on one line, past the 16 KiB at which some container
# runtimes split a log line, so a collector would see a broken record. An ID
# over this budget is left out, never truncated.
MAX_WRITTEN_RESOURCE_ID_CHARS = 8192

# The only keys an access record's request.params ever holds. Both are the
# API's own field names: an event's event_type and its resource.resource_id.
_EVENT_TYPE = "event_type"
_RESOURCE_ID = "resource_id"


def _event_params(event_type: Any, resource_id: Any) -> dict[str, str]:
    """
    Return an event's params: each of its type and resource ID that is valid.

    The type is valid when it is a ``str`` that ``event_type_violation``
    passes: non-empty, at most ``MAX_EVENT_TYPE_LENGTH`` characters, and a full
    match of ``EVENT_TYPE_PATTERN``. The resource ID is valid when it is a
    non-empty ``str`` that ``length_violation`` passes at
    ``MAX_RESOURCE_ID_LENGTH`` and that is at most
    ``MAX_WRITTEN_RESOURCE_ID_CHARS`` long as written. That gate counts the
    value as written, escapes included, not as sent: notification-common's
    ``written_length`` measures it with the record writer's own JSON settings.
    ``written_length`` raises on a non-``str``, so it runs only after the
    ``isinstance`` check, which keeps this function from raising. Each value is
    checked on its own and left out when invalid, never truncated. A valid type
    is ASCII of at most ``MAX_EVENT_TYPE_LENGTH`` characters, so it needs no
    written-length gate: it is written as itself.
    """
    params = {}
    if isinstance(event_type, str) and event_type_violation(event_type) is None:
        params[_EVENT_TYPE] = event_type
    if (
        isinstance(resource_id, str)
        and resource_id
        and length_violation(resource_id, MAX_RESOURCE_ID_LENGTH) is None
        and written_length(resource_id) <= MAX_WRITTEN_RESOURCE_ID_CHARS
    ):
        params[_RESOURCE_ID] = resource_id
    return params


def _grpc_event_params(event: Any) -> dict[str, str]:
    """
    Return the params of a gRPC ``Event`` message.

    An unset ``resource`` reads as an empty resource ID, which is left out.
    """
    return _event_params(event.event_type, event.resource.resource_id)


def _rest_event_params(event: Any) -> dict[str, str]:
    """
    Return the params of one event of a parsed REST body, or ``{}``.

    An entry that is not an object yields ``{}``, and a ``resource`` that is
    absent, null or not an object yields no resource ID.
    """
    if not isinstance(event, dict):
        return {}
    resource = event.get("resource")
    resource_id = resource.get(_RESOURCE_ID) if isinstance(resource, dict) else None
    return _event_params(event.get(_EVENT_TYPE), resource_id)


def _publish_event_params(call: ParamsInput) -> dict[str, str]:
    """
    Return a single publish's params: its event's type and resource ID, each
    when valid.

    The result is a mapping, so the call writes one record. Never raises.
    """
    try:
        if call.message is not None:
            return _grpc_event_params(call.message.event)
        return _rest_event_params(json.loads(call.body)["event"])
    except Exception:
        return {}


def _batch_publish_events_params(
    call: ParamsInput,
) -> Mapping[str, Any] | Sequence[Mapping[str, Any]]:
    """
    Return a batch publish's params: one item per event, or ``{}``.

    Within ``MAX_BATCH_EVENTS``, the result is a list with one item per event,
    in order: the event's type and resource ID, each when valid, and ``{}``
    for an entry that is not an event object. It is ``[]`` for an empty batch.
    Over the cap, or when the events cannot be read, the result is ``{}``, so
    the call writes one record. Never raises.
    """
    try:
        if call.message is not None:
            events = call.message.events
            if len(events) > MAX_BATCH_EVENTS:
                return {}
            return [_grpc_event_params(event) for event in events]
        events = json.loads(call.body)["events"]
        if not isinstance(events, list) or len(events) > MAX_BATCH_EVENTS:
            return {}
        return [_rest_event_params(event) for event in events]
    except Exception:
        return {}


ACCESS_LOG_HOOKS = AccessLogHooks(
    # Every name this service's records report, so that the library can refuse
    # an operation filter that names anything else.
    published_operations={PUBLISH_EVENT, BATCH_PUBLISH_EVENTS},
    # Keyed by the reported name, which the library's defaults already make the
    # same on both transports (the gRPC method's name in snake case and the REST
    # route's declared operation_id), so each extractor runs on both.
    params_extractors={
        PUBLISH_EVENT: _publish_event_params,
        BATCH_PUBLISH_EVENTS: _batch_publish_events_params,
    },
    # The API's own batch cap: a batch within it writes one record per event.
    item_limits={BATCH_PUBLISH_EVENTS: MAX_BATCH_EVENTS},
)
