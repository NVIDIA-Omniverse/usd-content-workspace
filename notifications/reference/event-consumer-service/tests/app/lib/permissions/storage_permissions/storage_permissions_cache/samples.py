# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Folders, answers and scope keys shared by the storage-permissions cache tests."""

import logging

import pytest

from app.lib.models.filter_type import FilterType
from app.lib.models.resource_filter import ResourceFilter

from tests.fixtures.cache_scope import CACHE_SCOPE_KEY
from tests.fixtures.storage_listing_bodies import UNSUPPORTED_ADDRESS_BODY


def filters(second_filter_resource_id="b/") -> list[ResourceFilter]:
    return [
        ResourceFilter(filter_type=FilterType.STARTS_WITH_LAZY, resource_id="a/"),
        ResourceFilter(
            filter_type=FilterType.STARTS_WITH_LAZY,
            resource_id=second_filter_resource_id,
        ),
    ]


#: A folder path with a user name in it, as storage paths can carry. The name
#: is the sentinel: it is in the path both raw and URL-quoted, so finding it
#: anywhere means the text carries the path in one form or the other.
SENTINEL_NAME = "sentinel-name"


#: A client folder path distinctive enough that finding it anywhere in a log
#: record means the record carries the path.
CLIENT_DIR = "/tenant-x/private-project/new-folder/"


#: The listings that leave a directory unauthorized, each with the level its
#: line is logged at and the outcome it is classified as. A 403 is an
#: ordinary denial; the other two point at a deployment problem.
UNAUTHORIZED_ANSWERS = [
    pytest.param(403, "test-msg", logging.INFO, "forbidden", id="403"),
    pytest.param(
        400,
        UNSUPPORTED_ADDRESS_BODY,
        logging.WARNING,
        "unsupported_address",
        id="unsupported-400",
    ),
    pytest.param(404, "", logging.WARNING, "unrecognized_not_found", id="other-404"),
]


#: What the writer hands the Op builders: the cache-scope key, which is
#: the broker queue name plus the presenting principal's reference.
SCOPE_KEY = CACHE_SCOPE_KEY
