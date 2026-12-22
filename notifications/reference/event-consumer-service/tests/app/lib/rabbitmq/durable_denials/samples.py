# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The denial tests' constants, hand-moved clock, binding-key helpers and
grant-check driver; pytest does not collect this module.
"""

from notification_common.storage.event_types import STORAGE_DIR_DELETED

from app.lib.binding_keys import binding_keys_from_filters
from app.lib.models.filter_group import FilterGroup
from app.lib.models.filter_type import FilterType
from app.lib.models.resource_filter import ResourceFilter
from app.lib.rabbitmq.durable_denials import check_storage_grants

QUEUE_ID = "orders-queue"
QUEUE_NAME = f"event-queue:{QUEUE_ID}"
PRINCIPAL = "principal-a"
OTHER_PRINCIPAL = "principal-b"

CREATE_ACTION = "consume-all-storage-create-events"
DELETE_ACTION = "consume-all-storage-delete-events"

CONFIGURED_EVENT_TYPE = "configured.event"
CONFIGURED_ACTION = "consume-configured-events"
UNCONFIGURED_EVENT_TYPE = "unconfigured.event"
OTHER_UNCONFIGURED_EVENT_TYPE = "another.unconfigured.event"

#: A spelling of ``STORAGE_DIR_DELETED`` that routing delivers to its bindings.
STORAGE_DIR_DELETED_VARIANT = STORAGE_DIR_DELETED.upper()

WINDOW_SECONDS = 60.0
TTL_SECONDS = 600.0
DEFAULT_MAX_PAIRS = 4096
START = 1000.0

FOLDER = "/projects/scene/"

DENIAL_LINE_PREFIX = "Durable queue events dropped by authorization"
GRANT_GAP_LINE_PREFIX = "Durable queue consumer lacks a storage permission"

DENIAL_FIELDS = (
    "queue_id",
    "principal",
    "event_type",
    "reason",
    "action",
    "dropped_events",
    "period_seconds",
)


class FakeClock:
    """A monotonic clock a test moves by hand."""

    def __init__(self, now: float = START):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def derived_keys(
    event_type: str, filter_type: FilterType | None = None
) -> frozenset[str]:
    """
    The binding keys one filter on ``event_type`` derives, as the bindings
    reader would return them. None is a group with no resource filter.

    Built without validation. The filter group validator refuses an EQ filter
    and a group with no resource filter for a storage type, but the check
    reads whatever keys the broker holds, and its matcher is meant to cover
    every key shape the service derives.
    """
    if filter_type is None:
        filters = ()
    else:
        resource_id = f"{FOLDER}scene.usd" if filter_type == FilterType.EQ else FOLDER
        filters = (
            ResourceFilter.model_construct(
                filter_type=filter_type, resource_id=resource_id
            ),
        )
    group = FilterGroup.model_construct(event_type=event_type, filters=filters)
    return frozenset(binding_keys_from_filters([group]))


NON_STORAGE_KEYS = derived_keys(UNCONFIGURED_EVENT_TYPE, FilterType.EQ) | derived_keys(
    UNCONFIGURED_EVENT_TYPE
)


async def check(principal: str = PRINCIPAL, queue_id: str = QUEUE_ID) -> None:
    await check_storage_grants(queue_id, f"event-queue:{queue_id}", principal)
