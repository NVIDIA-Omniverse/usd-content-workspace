# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Spellings, storage actions and routing samples shared by the permissions tests."""

import pytest
from notification_common.storage.event_types import (
    STORAGE_CREATED,
    STORAGE_DELETED,
    STORAGE_DIR_DELETED,
    STORAGE_DIR_CREATED,
    STORAGE_EVENTS,
)

# Every storage event type and the action that authorizes consuming it from a
# durable queue. Folder events share the file events' actions.
DURABLE_STORAGE_ACTIONS = [
    (STORAGE_CREATED, "consume-all-storage-create-events"),
    (STORAGE_DIR_CREATED, "consume-all-storage-create-events"),
    (STORAGE_DELETED, "consume-all-storage-delete-events"),
    (STORAGE_DIR_DELETED, "consume-all-storage-delete-events"),
]

CONFIGURED_EVENT_TYPE = "configured.event"
CONFIGURED_ACTION = "consume-configured-events"
UNCONFIGURED_EVENT_TYPE = "unconfigured.event"

#: The storage reader the non-durable decision hands each storage type to.
NON_DURABLE_STORAGE_READERS = [
    (STORAGE_CREATED, "can_access_created_event"),
    (STORAGE_DELETED, "can_access_deleted_event"),
    (STORAGE_DIR_CREATED, "can_access_dir_created_event"),
    (STORAGE_DIR_DELETED, "can_access_dir_deleted_event"),
]


def _upper_cased(event_type: str) -> str:
    return event_type.upper()


def _title_cased(event_type: str) -> str:
    return event_type.title()


def _dot_wrapped(event_type: str) -> str:
    return f".{event_type}."


#: The spellings routing treats as the type they spell (routing builds its
#: key from ``event_type.lower().strip(".")``), each different from it.
_SPELLINGS = (_upper_cased, _title_cased, _dot_wrapped)


def _variants_of(table):
    """
    Each row of ``table`` once per spelling, with its event type respelled:
    ``(variant, *rest)``, with the spelling and the canonical type in the id.
    """
    return [
        pytest.param(
            spell(event_type),
            *rest,
            id=f"{spell.__name__.lstrip('_')}-{event_type}",
        )
        for event_type, *rest in table
        for spell in _SPELLINGS
    ]


def _spellings_of(table):
    """
    Each row of ``table`` as written, then once per respelling of its event
    type (``_variants_of``).
    """
    as_written = [pytest.param(*row, id=f"as_written-{row[0]}") for row in table]
    return as_written + _variants_of(table)


#: Every storage type spelled differently from itself, with that storage type.
STORAGE_TYPE_VARIANTS = _variants_of([(t, t) for t in STORAGE_EVENTS])

#: Every storage type as written and spelled differently, with that type.
STORAGE_TYPE_SPELLINGS = _spellings_of([(t, t) for t in STORAGE_EVENTS])


def event_types_of(params):
    """The event type column of ``params`` alone, with the same ids."""
    return [pytest.param(param.values[0], id=param.id) for param in params]


#: Every storage type spelled differently from itself, without the type.
STORAGE_EVENT_VARIANTS = event_types_of(STORAGE_TYPE_VARIANTS)

#: Every storage type as written and spelled differently, without the type.
STORAGE_EVENT_SPELLINGS = event_types_of(STORAGE_TYPE_SPELLINGS)

#: Every storage type as written and spelled differently, with its durable
#: action.
DURABLE_ACTION_SPELLINGS = _spellings_of(DURABLE_STORAGE_ACTIONS)

#: Every storage type as written and spelled differently, with its
#: non-durable reader.
READER_SPELLINGS = _spellings_of(NON_DURABLE_STORAGE_READERS)

#: A spelling of ``CONFIGURED_EVENT_TYPE`` that differs only in case.
CONFIGURED_EVENT_TYPE_VARIANT = CONFIGURED_EVENT_TYPE.upper()

#: ``CONFIGURED_EVENT_TYPE`` as written and spelled differently.
CONFIGURED_EVENT_TYPE_SPELLINGS = [
    pytest.param(CONFIGURED_EVENT_TYPE, id="as_written"),
    pytest.param(CONFIGURED_EVENT_TYPE_VARIANT, id="upper_cased"),
]


def _as_written(event_type: str) -> str:
    return event_type


#: A respelling for a type a fixture supplies: none, and upper-casing.
RESPELLINGS = [
    pytest.param(_as_written, id="as_written"),
    pytest.param(_upper_cased, id="upper_cased"),
]

#: The hex length routing hashes each event-type part and each resource part
#: to, under which the two routing intruders below route as
#: ``STORAGE_CREATED``. The ``intruder_hash_length`` fixture sets both
#: lengths to it for every test that relies on the intruders routing so, the
#: precondition tests that show they do and the tests that show they are not
#: matched alike, so those tests do not depend on the deployment defaults.
INTRUDER_HASH_LENGTH = 5

#: A part whose routing hash equals that of ``created``, so
#: ``omni.storage.<HASH_COLLIDER>`` routes to the bindings of
#: ``STORAGE_CREATED``. It is routing ambiguity, not a spelling of the type.
HASH_COLLIDER = "x103825"
COLLIDER_EVENT_TYPE = f"omni.storage.{HASH_COLLIDER}"

#: An event type and resource that shift ``created`` from the event type into
#: the resource, so they route as ``STORAGE_CREATED`` on ``SHIFTED_RESOURCE``.
SHIFTED_EVENT_TYPE = "omni.storage"
SHIFTED_RESOURCE = "scene.usd"
SHIFTED_RESOURCE_ID = f"created/{SHIFTED_RESOURCE}"

#: Each routing intruder as the message a decision receives.
ROUTING_INTRUDER_MESSAGES = [
    pytest.param(
        {"event_type": COLLIDER_EVENT_TYPE, "resource_id": "r"}, id="hash-collider"
    ),
    pytest.param(
        {"event_type": SHIFTED_EVENT_TYPE, "resource_id": SHIFTED_RESOURCE_ID},
        id="boundary-shift",
    ),
]
