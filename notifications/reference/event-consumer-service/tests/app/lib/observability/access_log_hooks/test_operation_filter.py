# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The operation filter on the service's own operations: the startup check
refuses a name the service does not publish, and a filtered-out call writes
no record at all, the request-message records the service writes included.
A request that matches no endpoint is always recorded.
"""

import grpc
import pytest
from notification_common.access_log import check_operation_filter
from notification_common.config.common_settings import common_settings

from app.lib.observability.access_log_hooks import (
    ACCESS_LOG_HOOKS,
    PUBLISHED_OPERATIONS,
)
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ManageDeadLetteredEventsRequest,
)
from tests.app.lib.observability.access_log_hooks.calls import (
    ACTION,
    AUTH_HEADER,
    V1BETA,
    actions,
    dead_letter,
    grpc_consume_durable,
    grpc_consume_non_durable,
    grpc_create,
    rest_create,
    rest_delete,
)

#: The two lists, by the keyword ``operation_filter`` takes them under.
LIST_NAMES = ["include", "exclude"]

#: Names the service reports on no record: an unknown one, and the two
#: routes that write no record, which are therefore not operations.
UNPUBLISHED_NAMES = ["not_an_operation", "health_check", "channel_pool_metrics"]


@pytest.fixture
def operation_filter(mocker):
    """Set the two lists on the settings the library reads on every call."""

    def _set(include=(), exclude=()) -> None:
        mocker.patch.object(
            common_settings, "access_log_include_operations", list(include)
        )
        mocker.patch.object(
            common_settings, "access_log_exclude_operations", list(exclude)
        )

    return _set


class TestCheckOperationFilter:
    """
    The startup check, through the service's hooks: with records on, a name
    the service does not publish, or both lists set, is refused.
    """

    @pytest.fixture
    def records_on(self, mocker):
        mocker.patch.object(common_settings, "access_log_enabled", True)

    @pytest.mark.parametrize("list_name", LIST_NAMES)
    @pytest.mark.parametrize("name", UNPUBLISHED_NAMES)
    def test_an_unpublished_name_is_refused(
        self, records_on, operation_filter, list_name, name
    ):
        operation_filter(**{list_name: [name]})

        with pytest.raises(ValueError, match=f"does not publish: '{name}'"):
            check_operation_filter(ACCESS_LOG_HOOKS)

    def test_both_lists_set_is_refused(self, records_on, operation_filter):
        operation_filter(
            include=["create_durable_queue"], exclude=["delete_durable_queue"]
        )

        with pytest.raises(ValueError, match="are both set"):
            check_operation_filter(ACCESS_LOG_HOOKS)

    @pytest.mark.parametrize("list_name", LIST_NAMES)
    @pytest.mark.parametrize("name", sorted(PUBLISHED_OPERATIONS))
    def test_every_published_name_is_accepted(
        self, records_on, operation_filter, list_name, name
    ):
        operation_filter(**{list_name: [name]})

        assert check_operation_filter(ACCESS_LOG_HOOKS) is None

    @pytest.mark.parametrize(
        "lists",
        [
            pytest.param({"include": ["not_an_operation"]}, id="unknown-include"),
            pytest.param({"exclude": ["health_check"]}, id="unknown-exclude"),
            pytest.param(
                {"include": ["consume_durable_events"], "exclude": ["x"]},
                id="both-set",
            ),
        ],
    )
    def test_nothing_is_refused_while_records_are_off(
        self, mocker, operation_filter, lists
    ):
        mocker.patch.object(common_settings, "access_log_enabled", False)
        operation_filter(**lists)

        assert check_operation_filter(ACCESS_LOG_HOOKS) is None


@pytest.mark.asyncio
class TestFilteredGrpcCalls:
    """A call the filter drops writes no record; one it keeps writes them all."""

    async def test_an_excluded_dead_letter_session_writes_no_record(
        self, dead_letter_session, access_records, operation_filter
    ):
        operation_filter(exclude=["manage_dead_lettered_events"])
        dead_letter_session.hold(dead_letter(1))

        await dead_letter_session.run(
            ManageDeadLetteredEventsRequest(), actions((ACTION.ACTION_DISCARD, 1))
        )

        assert access_records.accesses == []

    async def test_an_included_operation_writes_its_record(
        self, grpc_stub, access_records, operation_filter
    ):
        operation_filter(include=["create_durable_queue"])

        await grpc_create(grpc_stub)

        assert len(await access_records.wait_for(1)) == 1

    @pytest.mark.parametrize("call", [grpc_consume_durable, grpc_consume_non_durable])
    async def test_a_stream_left_out_of_the_include_list_writes_no_record(
        self, grpc_stub, access_records, operation_filter, call
    ):
        operation_filter(include=["create_durable_queue"])

        await call(grpc_stub)

        assert access_records.accesses == []

    async def test_an_unknown_method_is_always_recorded(
        self, grpc_channel, access_records, operation_filter
    ):
        operation_filter(include=["create_durable_queue"])

        with pytest.raises(grpc.aio.AioRpcError):
            await grpc_channel.unary_unary("/unknown.v1.Service/Probe")(b"")

        assert len(await access_records.wait_for(1)) == 1


class TestFilteredRestRequests:
    """The filter applies on REST too, and never to an unmatched path."""

    def test_an_excluded_operation_writes_no_record(
        self, rest_client, access_records, operation_filter
    ):
        operation_filter(exclude=["delete_durable_queue"])

        rest_delete(rest_client)

        assert access_records.accesses == []

    def test_an_included_operation_writes_its_record(
        self, rest_client, access_records, operation_filter
    ):
        operation_filter(include=["create_durable_queue"])

        rest_create(rest_client)

        assert len(access_records.accesses) == 1

    def test_an_unmatched_path_is_still_recorded(
        self, rest_client, access_records, operation_filter
    ):
        operation_filter(include=["create_durable_queue"])

        rest_client.get(f"{V1BETA}/no-such-route", headers=AUTH_HEADER)

        assert len(access_records.accesses) == 1
