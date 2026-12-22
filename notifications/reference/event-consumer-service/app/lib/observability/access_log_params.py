# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The bounded ``request.params`` the service's access records carry.

Two builders, each shared by every record that carries its shape, so one log
query covers every operation and both transports:

- :func:`filter_groups_params` describes a set of filter groups: what a
  non-durable stream subscribes to, what a durable queue is created with or
  updated to, and what a mid-stream filter update sets. It records each listed
  group's ``event_type`` and each listed filter's ``filter_type`` and
  ``resource_id``, in request order, with the request's totals beside them.
- :func:`dead_letter_actions_params` describes the REPLAY and DISCARD actions
  one ``ManageDeadLetteredEvents`` request message carries: each action, its
  delivery tag and, when the session holds that dead letter, its origin queue,
  event type and resource id.

**Bounds.** A record lists at most :data:`MAX_LISTED_FILTER_GROUPS` (10) filter
groups and at most :data:`MAX_LISTED_RESOURCE_FILTERS` (10) resource filters in
total, or at most :data:`MAX_LISTED_DEAD_LETTER_ACTIONS` (10) actions, and at
most :data:`MAX_LISTED_TEXT_CHARS` (8192) characters of listed text: the listed
``event_type``, ``resource_id`` and ``origin_queue`` values, summed, each
counted as the record writes it, by notification-common's ``written_length``.
The record is serialized as ASCII-only JSON, so a non-ASCII character is
written as a ``\\uXXXX`` escape (two of them for a character outside the Basic
Multilingual Plane) and counts as the 6 or 12 characters it writes, not as
one; a quote, a backslash or a control character counts as its escape too, and
any other ASCII character as itself. Every value measured is already known to
be a string, so the measure never raises here. Listing stops at the first
group, filter or action whose text would take the record past that budget, so
one record's listed text stays within the budget, on the line as written,
whatever the client sends. The counts beside each list (``filter_group_count``
and ``filter_count``, or ``action_count``) always give the request's totals,
so a list shorter than its count shows that it was cut.

A value is listed only when it is one the API accepts: an ``event_type`` of 1
to 1024 characters, a ``resource_id`` of at most 4096 characters, and one of
the four filter types. These are the API models' own validation limits,
counted in characters as the models count them, and a separate rule from the
text budget. A gRPC call's params are built from its request message before
the servicer validates it, so an over-long or malformed group or filter is
left out of the list, and still counted. Neither builder ever raises; each
records what it could read.

**What is never recorded.** The reconnect token, in any carrier: neither
builder is ever given one, and ``ACCESS_LOG_HOOKS`` still redacts the
``reconnect_token`` key as a backstop. A non-durable stream's
``previous_filter_groups`` and a durable update's ``current_filter_groups``
are never read. A dead letter's ``origin_queue`` is rendered through
:func:`~app.lib.queue_names.redact_queue_name`, so a queue name that embeds a
reconnect token is recorded with the token redacted. No principal identity is
recorded.

Resource ids are folder paths, which can name a person, so a reader of the
access records learns which folders a client subscribed to and which dead
letters it acted on. Acting on that knowledge still requires an authenticated
principal and that principal's own permissions.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

from notification_common.access_log import written_length

from app.lib.models.filter_type import FilterType
from app.lib.queue_names import redact_queue_name
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ManageDeadLetteredEventsRequest,
)

if TYPE_CHECKING:
    # For annotations only: importing app.lib.rabbitmq at run time would load
    # the whole RabbitMQ package wherever the access-log hooks are imported.
    from app.lib.rabbitmq.dead_letter import DecodedDeadLetter

#: The most filter groups one record lists.
MAX_LISTED_FILTER_GROUPS = 10

#: The most resource filters one record lists, across all its listed groups.
MAX_LISTED_RESOURCE_FILTERS = 10

#: The most dead-letter actions one record lists. It matches the default
#: number of dead letters a browse session holds at once
#: (``dead_letter_browse_prefetch_count``).
MAX_LISTED_DEAD_LETTER_ACTIONS = 10

#: The most characters of listed text one record carries: its listed
#: ``event_type``, ``resource_id`` and ``origin_queue`` values, summed, each
#: counted as the record writes it, escapes included (notification-common's
#: ``written_length``). The count caps alone would allow ten 4096-character
#: resource ids and ten 1024-character event types, about 50 KB of
#: client-chosen text in one line, and several times that once escaped.
MAX_LISTED_TEXT_CHARS = 8192

# The API's own limits on the listed values (FilterGroup.event_type and
# ResourceFilter.resource_id). A dead letter's event type and resource id are
# held to the same limits.
_EVENT_TYPE_MAX_LENGTH = 1024
_RESOURCE_ID_MAX_LENGTH = 4096

_Action = ManageDeadLetteredEventsRequest.Action

# The actions an action record lists, by their proto enum names. LEAVE, which
# changes nothing, and an unspecified or unknown action are not listed.
_RECORDED_ACTIONS = {
    _Action.ACTION_REPLAY: "ACTION_REPLAY",
    _Action.ACTION_DISCARD: "ACTION_DISCARD",
}


def _field(value: Any, name: str) -> Any:
    """Read ``name`` from a JSON object or a proto message; ``None`` if absent."""
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def _array(value: Any) -> list | None:
    """
    Return the elements of a JSON array or a proto repeated field.

    Anything else, ``None``, a string or an object included, is not an array,
    and gives ``None``.
    """
    if value is None or isinstance(value, (str, bytes, bytearray, Mapping)):
        return None
    try:
        return list(value)
    except TypeError:
        return None


def _is_bounded_text(value: Any, min_length: int, max_length: int) -> bool:
    return isinstance(value, str) and min_length <= len(value) <= max_length


def _filter_type_name(value: Any) -> str | None:
    """
    Return the REST name of a filter type, or ``None`` for one the API refuses.

    Both transports' spellings are normalized the way ``FilterType`` reads
    them: a gRPC enum number, a REST name, or the older upper-case name.
    """
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        return FilterType(value).value
    except Exception:
        return None


def _listed_filter(resource_filter: Any) -> dict[str, str] | None:
    """Return one resource filter as listed, or ``None`` when it is left out."""
    filter_type = _filter_type_name(_field(resource_filter, "filter_type"))
    resource_id = _field(resource_filter, "resource_id")
    if filter_type is None or not _is_bounded_text(
        resource_id, 0, _RESOURCE_ID_MAX_LENGTH
    ):
        return None
    return {"filter_type": filter_type, "resource_id": resource_id}


def filter_groups_params(groups: Any) -> dict[str, Any]:
    """
    Describe a set of filter groups, bounded, for ``request.params``.

    Returns ``{"filter_groups": [...], "filter_group_count": N,
    "filter_count": M}``. Each listed group is ``{"event_type": str,
    "filters": [{"filter_type": str, "resource_id": str}, ...]}``, the API's
    FilterGroup shape, with ``filter_type`` spelled by its REST name
    (``eq``, ``starts_with_lazy``, ``starts_with_greedy`` or ``unspecified``)
    on both transports.

    Groups are listed in request order until :data:`MAX_LISTED_FILTER_GROUPS`
    groups or :data:`MAX_LISTED_RESOURCE_FILTERS` resource filters in total are
    listed, or until the next ``event_type`` or ``resource_id`` would take the
    listed text, as the record writes it, past :data:`MAX_LISTED_TEXT_CHARS`; a
    group cut short by the filter cap or the text budget lists the filters
    before the cut. A group whose ``event_type`` is not a string of 1 to 1024
    characters, and a filter whose ``resource_id`` is not a string of at most
    4096 characters or whose ``filter_type`` is not one of the four, is left
    out of the list. A group is listed with ``filters: []``, which means the
    event type alone, only when the request's group has an empty ``filters``
    array (on gRPC, no filters). Listing stops at a group whose ``filters`` is
    not an array (missing, ``null``, an object or a string, all of which the
    API refuses), and at a group whose ``filters`` array is not empty but none
    of whose filters can be listed (the filter cap is already reached, the
    text budget cuts the first, or all are left out). ``filter_group_count``
    counts every group the request carries, and ``filter_count`` every entry
    of every group's ``filters`` array, listed or not; a ``filters`` value
    that is not an array counts as no entries.

    :param groups: The filter groups as the request carries them: a proto
        repeated ``FilterGroup`` field, a parsed JSON array, or ``None`` when
        the request names none. Anything else counts as no groups.
    :return: The params. Never raises: a value it cannot read is left out,
        and an unexpected error ends the reading with what was read so far.
    """
    listed: list[dict[str, Any]] = []
    group_count = 0
    filter_count = 0
    listed_filters = 0
    text_chars = 0
    # Cleared at the first cut; the rest of the request is only counted.
    listing = True
    try:
        for group in _array(groups) or []:
            # None when the group's filters are not an array: on REST, a
            # missing, null, object or string value. A proto repeated field is
            # always an array, empty when the group names no filters.
            group_filter_array = _array(_field(group, "filters"))
            filters = group_filter_array or []
            group_count += 1
            filter_count += len(filters)

            if not listing:
                continue
            if (
                len(listed) >= MAX_LISTED_FILTER_GROUPS
                or listed_filters >= MAX_LISTED_RESOURCE_FILTERS
            ):
                listing = False
                continue
            event_type = _field(group, "event_type")
            if not _is_bounded_text(event_type, 1, _EVENT_TYPE_MAX_LENGTH):
                continue
            # A str, checked by _is_bounded_text above.
            event_type_chars = written_length(event_type)
            if text_chars + event_type_chars > MAX_LISTED_TEXT_CHARS:
                listing = False
                continue

            group_chars = event_type_chars
            group_filters: list[dict[str, str]] = []
            for resource_filter in filters:
                if listed_filters + len(group_filters) >= MAX_LISTED_RESOURCE_FILTERS:
                    break
                entry = _listed_filter(resource_filter)
                if entry is None:
                    continue
                # A str, checked by _listed_filter.
                resource_id_chars = written_length(entry["resource_id"])
                if text_chars + group_chars + resource_id_chars > MAX_LISTED_TEXT_CHARS:
                    listing = False
                    break
                group_chars += resource_id_chars
                group_filters.append(entry)

            # A group listed with no filters reads as "this event type alone",
            # so only a group whose filters are an empty array is listed
            # without one. When the filters are not an array, or are a
            # non-empty array none of whose entries could be listed, listing
            # stops at this group, and filter_group_count shows the cut.
            if (group_filter_array is None or filters) and not group_filters:
                listing = False
                continue
            text_chars += group_chars
            listed_filters += len(group_filters)
            listed.append({"event_type": event_type, "filters": group_filters})
    except Exception:
        pass
    return {
        "filter_groups": listed,
        "filter_group_count": group_count,
        "filter_count": filter_count,
    }


def _dead_letter_details(record: DecodedDeadLetter | None) -> dict[str, str]:
    """
    Return what a held dead letter adds to its action's entry.

    ``origin_queue`` is rendered through ``redact_queue_name``. A value that
    is empty, not a string, or longer than the API's limit for its field is
    left out, so an undecodable dead letter, which has no event type or
    resource id, adds its origin queue only. Every value returned is a
    ``str``, so the caller can measure it with ``written_length``.
    """
    if record is None:
        return {}
    details = {}
    origin_queue = getattr(record, "origin_queue", None)
    if isinstance(origin_queue, str) and origin_queue:
        redacted = redact_queue_name(origin_queue)
        if isinstance(redacted, str):
            details["origin_queue"] = redacted
    event_type = getattr(record, "event_type", None)
    if _is_bounded_text(event_type, 1, _EVENT_TYPE_MAX_LENGTH):
        details["event_type"] = event_type
    resource_id = getattr(record, "resource_id", None)
    if _is_bounded_text(resource_id, 1, _RESOURCE_ID_MAX_LENGTH):
        details["resource_id"] = resource_id
    return details


def dead_letter_actions_params(
    entries: Iterable[Any],
    held: Callable[[int], DecodedDeadLetter | None] | None,
) -> dict[str, Any] | None:
    """
    Describe one request message's REPLAY and DISCARD actions, bounded.

    Returns ``{"actions": [...], "action_count": N}``, or ``None`` when the
    message carries no REPLAY or DISCARD entry. ``actions`` lists such entries
    in request order, at most :data:`MAX_LISTED_DEAD_LETTER_ACTIONS` of them,
    and stops at the first entry whose ``origin_queue``, ``event_type`` and
    ``resource_id``, as the record writes them, would take the listed text past
    :data:`MAX_LISTED_TEXT_CHARS`; ``action_count`` counts them all. LEAVE
    entries, and unspecified or unknown actions, are neither listed nor
    counted.

    Each listed entry is ``{"action": "ACTION_REPLAY" | "ACTION_DISCARD",
    "delivery_tag": int}``. When ``held`` returns the dead letter the tag
    names, the entry also carries its ``origin_queue`` (rendered through
    ``redact_queue_name``), ``event_type`` and ``resource_id``, each only
    when it is non-empty and within the API's limit for its field.

    Call it before any of the message's entries is acted on: settling a dead
    letter removes it from the session, after which ``held`` no longer finds
    it.

    :param entries: The message's ``ActionEntry`` values.
    :param held: Returns the decoded dead letter the session holds under a
        delivery tag, or ``None``; called only for entries within the count
        cap. ``None`` when the caller cannot reach the session's dead letters,
        as for a stream's opening params, which the library's extractor
        builds without the session's tracker; the entries then carry their
        action and tag only.
    :return: The params, or ``None``. Never raises: an unexpected error ends
        the reading with what was read so far.
    """
    actions: list[dict[str, Any]] = []
    action_count = 0
    text_chars = 0
    # Cleared at the first cut; the rest of the message is only counted.
    listing = True
    try:
        for entry in entries:
            action = _RECORDED_ACTIONS.get(getattr(entry, "action", None))
            if action is None:
                continue
            action_count += 1
            if not listing:
                continue
            if len(actions) >= MAX_LISTED_DEAD_LETTER_ACTIONS:
                listing = False
                continue
            delivery_tag = entry.delivery_tag
            details: dict[str, str] = {}
            if held is not None:
                try:
                    details = _dead_letter_details(held(delivery_tag))
                except Exception:
                    # The entry is still listed, with its action and tag.
                    details = {}
            # Measured as listed: origin_queue already redacted.
            # Every value is a str: _dead_letter_details lists no other.
            details_chars = sum(written_length(value) for value in details.values())
            if text_chars + details_chars > MAX_LISTED_TEXT_CHARS:
                listing = False
                continue
            text_chars += details_chars
            actions.append({"action": action, "delivery_tag": delivery_tag, **details})
    except Exception:
        pass
    if not action_count:
        return None
    return {"actions": actions, "action_count": action_count}
