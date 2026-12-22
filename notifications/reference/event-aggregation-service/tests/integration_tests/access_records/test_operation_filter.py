# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The access-record operation filter, end to end, on both transports.

The include list (OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS) keeps only the
operations it names, and the exclude list (OMNI_EVENTS_ACCESS_LOG_EXCLUDE_
OPERATIONS) drops the operations it names. A dropped call writes no record at
all: no item record, and no call-level record of a refusal before its handler.
notification-common reads both lists from `common_settings` on every call, so
the rows patch them there.

A call that matches no operation is always kept, under either list. The
positive controls in test_unlogged_calls.py pin that: they run under no
filter, an include list and an exclude list, for an unknown gRPC method and an
unknown REST path.

That the service refuses to start on a list it cannot apply is pinned by
TestOperationFilterAtStartup in
tests/app/lib/observability/test_access_log_hooks.py.
"""

import pytest
from notification_common.auth import principal_id
from notification_common.config.common_settings import common_settings
from notification_common.errors.errors import AuthenticationError

from tests.integration_tests.access_records.conftest import (
    BATCH_ENTRY_POINTS,
    BATCH_PUBLISH_EVENTS,
    EVENT_TYPE,
    OTHER_EVENT_TYPE,
    PUBLISH_EVENT,
    REST_BATCH_PATH,
    SINGLE_ENTRY_POINTS,
    oversize_body,
)
from tests.integration_tests.conftest import entry_point_params

# The two filters that drop a batch publish and keep a single publish.
DROPPING_BATCHES = {
    "exclude-batch": {"exclude": [BATCH_PUBLISH_EVENTS]},
    "include-publish": {"include": [PUBLISH_EVENT]},
}


def _filter_params() -> list:
    return [pytest.param(lists, id=name) for name, lists in DROPPING_BATCHES.items()]


@pytest.fixture
def operation_filter(mocker):
    """Return a setter of the filter's two lists."""

    def _set(include: list[str] = (), exclude: list[str] = ()) -> None:
        mocker.patch.object(
            common_settings, "access_log_include_operations", list(include)
        )
        mocker.patch.object(
            common_settings, "access_log_exclude_operations", list(exclude)
        )

    return _set


@pytest.fixture
def token_refused(mocker, caller_is_the_principal_sentinel):
    """Refuse every caller's token, so each call ends in a 401 before its
    handler. It depends on the sentinel principal's patch, so its own patch
    is applied after, and replaces, that one."""
    mocker.patch.object(
        principal_id,
        "principal_id",
        side_effect=AuthenticationError("Invalid or expired JWT"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("lists", _filter_params())
class TestDroppedOperation:
    """A call of an operation the filter drops writes no record, however it
    ends; a call of an operation it keeps still writes its records."""

    @pytest.fixture(autouse=True)
    def dropping_batches(self, operation_filter, lists):
        operation_filter(**lists)

    @pytest.mark.parametrize("entry_point", entry_point_params(BATCH_ENTRY_POINTS))
    async def test_batch_writes_no_record(self, send, entry_point):
        assert await send(entry_point, [EVENT_TYPE, OTHER_EVENT_TYPE]) == []

    @pytest.mark.parametrize("entry_point", entry_point_params(BATCH_ENTRY_POINTS))
    async def test_refused_batch_writes_no_record(
        self, send, entry_point, token_refused
    ):
        # TestRecordOfAKeptRefusal keeps this from passing on a 401 that
        # writes no record anyway.
        assert await send(entry_point, [EVENT_TYPE]) == []

    async def test_oversize_rest_batch_writes_no_record(
        self, post_raw_body, sentinel_rest_event, auth_headers, access_records_written
    ):
        # TestRecordOfAnOversizeRestBody in test_access_records.py is the
        # positive control: unfiltered, the 413 writes one record.
        body = oversize_body("events", sentinel_rest_event(EVENT_TYPE))
        post_raw_body(REST_BATCH_PATH, body, auth_headers)

        assert access_records_written() == []

    @pytest.mark.parametrize("entry_point", entry_point_params(SINGLE_ENTRY_POINTS))
    async def test_single_publish_still_writes_its_record(self, send, entry_point):
        records = await send(entry_point, [EVENT_TYPE])

        assert [r["operation"] for r in records] == [PUBLISH_EVENT]


@pytest.mark.asyncio
@pytest.mark.parametrize("entry_point", entry_point_params(BATCH_ENTRY_POINTS))
class TestRecordOfAKeptRefusal:
    """Unfiltered, a refused token writes one call-level record: the positive
    control for the dropped refusal above."""

    async def test_refused_batch_writes_one_record(
        self, send, entry_point, token_refused
    ):
        records = await send(entry_point, [EVENT_TYPE])

        assert [(r["operation"], "request" in r) for r in records] == [
            (BATCH_PUBLISH_EVENTS, False)
        ]
