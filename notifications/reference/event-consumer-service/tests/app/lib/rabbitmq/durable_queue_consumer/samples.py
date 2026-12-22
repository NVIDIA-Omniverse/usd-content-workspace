# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The durable queue consumer tests' log prefixes, folder and filter-group
builder, gated queue id and create driver; pytest does not collect this module.
"""

from notification_common.storage.event_types import STORAGE_CREATED

from app.lib.models.filter_group import FilterGroup
from app.lib.models.filter_type import FilterType
from app.lib.models.resource_filter import ResourceFilter

#: The prefixes of the two audit lines under test. Matching on them keeps
#: the assertions clear of the other INFO lines a create emits, and keeps
#: the two branches' lines distinguishable from each other: exactly one of
#: them is emitted per create, and which one is the fact being pinned.
CREATED_LOG_PREFIX = "Durable queue created:"
ATTACHED_LOG_PREFIX = "Durable queue attached (existing):"


# A folder a storage client watches, for the tests that build filter groups.
# Storage filter groups accept only folder filters (ending in "/"), so this is
# the shape a real client sends.
FOLDER_A = "/a/"


def storage_group(*folders: str) -> FilterGroup:
    """One STORAGE_CREATED group watching ``folders`` with lazy filters."""
    filters = tuple(
        ResourceFilter(filter_type=FilterType.STARTS_WITH_LAZY, resource_id=folder)
        for folder in folders
    )
    return FilterGroup(event_type=STORAGE_CREATED, filters=filters)


#: A well-formed id the gated operations name.
GATED_QUEUE_ID = "team-b.orders"


async def drive_create(consumer, queue_id):
    await consumer.create_queue([storage_group(FOLDER_A)], queue_id=queue_id)
