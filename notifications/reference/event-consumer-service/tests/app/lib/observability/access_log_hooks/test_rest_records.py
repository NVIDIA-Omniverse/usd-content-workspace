# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The service's REST access records, end to end through the real app.

They pin what an operator reads on REST:

- the durable-queue operations record their ``queue_id`` in
  ``request.params``, a valid one only;
- the non-durable stream's opening record lists the filter groups its
  ``filter_groups`` query parameter names, and create and update list the
  groups they set (an update its ``new_filter_groups``), bounded; a body or
  query the extractors cannot read lists no groups and never fails the call;
- a reconnect's token, in the query or in ``Last-Event-ID``, and its
  ``previous_filter_groups`` never reach a record, and no record carries a
  principal or a binding key;
- a call that fails in its handler records the error's message;
- the two channel-pool metrics routes the autoscaler scrapes write no record.
"""

import json

import pytest
from notification_common.access_log import ParamsInput
from notification_common.errors.errors import QueueNotFoundError

from app.lib.observability.access_log_hooks import ACCESS_LOG_HOOKS
from app.lib.observability.access_log_params import MAX_LISTED_FILTER_GROUPS
from app.lib.rabbitmq import DurableQueueConsumer
from tests.app.lib.observability.access_log_hooks.calls import (
    AUTH_HEADER,
    CHANNEL_POOL_PATHS,
    INVALID_QUEUE_IDS,
    NEVER_RECORDED,
    QUEUE_ID,
    REST_DURABLE_OPERATIONS,
    REST_FILTER_SET_OPERATIONS,
    REST_OPERATIONS,
    SENTINEL_FOLDER,
    SENTINEL_PREVIOUS_FOLDER,
    SENTINEL_PREVIOUS_USER,
    V1BETA,
    filter_groups_json,
    filter_groups_query,
    listed_groups_params,
    params,
    rest_consume_durable,
    rest_consume_non_durable,
    rest_create,
    rest_delete,
    rest_update,
)
from tests.fixtures.reconnect_token import RECONNECT_TOKEN

#: The body field each filter-set operation lists its groups from.
GROUPS_FIELDS = {
    "create_durable_queue": "filter_groups",
    "update_durable_queue": "new_filter_groups",
}

#: The REST requests whose records carry the queue id and nothing else.
QUEUE_ID_ONLY_REQUESTS = {
    "consume_durable_events": rest_consume_durable,
    "delete_durable_queue": rest_delete,
}


class TestRestQueueIdParams:
    """The durable-queue operations record their queue id on REST."""

    @pytest.mark.parametrize("operation", list(REST_DURABLE_OPERATIONS))
    def test_the_params_carry_the_queue_id(self, rest_records, operation):
        records = rest_records(REST_DURABLE_OPERATIONS[operation])

        assert params(records[0])["queue_id"] == QUEUE_ID

    @pytest.mark.parametrize("operation", list(QUEUE_ID_ONLY_REQUESTS))
    def test_the_params_carry_nothing_else(self, rest_records, operation):
        records = rest_records(QUEUE_ID_ONLY_REQUESTS[operation])

        assert params(records[0]) == {"queue_id": QUEUE_ID}

    def test_a_create_without_an_id_records_none(self, rest_records):
        records = rest_records(rest_create, queue_id=None)

        assert "queue_id" not in params(records[0])


class TestRestFilterSetParams:
    """
    Create lists the filter groups it creates the queue with, and update the
    ``new_filter_groups`` it sets, under ``filter_groups``, never the
    ``current_filter_groups`` it names.
    """

    def test_a_create_lists_its_groups(self, rest_records):
        records = rest_records(rest_create)

        assert params(records[0]) == {
            "queue_id": QUEUE_ID,
            **listed_groups_params(SENTINEL_FOLDER),
        }

    def test_a_create_without_an_id_still_lists_its_groups(self, rest_records):
        records = rest_records(rest_create, queue_id=None)

        assert params(records[0]) == listed_groups_params(SENTINEL_FOLDER)

    def test_an_update_lists_its_new_groups(self, rest_records):
        records = rest_records(rest_update)

        assert params(records[0]) == {
            "queue_id": QUEUE_ID,
            **listed_groups_params(SENTINEL_FOLDER),
        }

    def test_an_update_never_records_its_current_groups(
        self, rest_records, access_records
    ):
        rest_records(rest_update)

        assert SENTINEL_PREVIOUS_FOLDER not in access_records.text()

    def test_a_long_list_is_cut_and_counted(self, rest_client, access_records):
        groups = filter_groups_json(SENTINEL_FOLDER) * (MAX_LISTED_FILTER_GROUPS + 1)

        rest_client.post(
            f"{V1BETA}/queues/durable",
            json={"queue_id": QUEUE_ID, "filter_groups": groups},
            headers=AUTH_HEADER,
        )

        recorded = params(access_records.accesses[0])
        assert (len(recorded["filter_groups"]), recorded["filter_group_count"]) == (
            MAX_LISTED_FILTER_GROUPS,
            MAX_LISTED_FILTER_GROUPS + 1,
        )


def _extract(operation: str, default_params=None, body=None) -> dict:
    """Run the service's REST params extractor of ``operation`` on its own."""
    extractor = ACCESS_LOG_HOOKS.params_extractors[operation]
    return extractor(
        ParamsInput(
            transport="REST",
            operation=operation,
            default_params=default_params or {},
            message=None,
            body=body,
        )
    )


#: Bodies the create and update extractors cannot read as a JSON object.
UNREADABLE_BODIES = [
    pytest.param(b"{not json", id="not-json"),
    pytest.param(b"[1, 2]", id="an-array"),
    pytest.param(b'"a string"', id="a-string"),
    pytest.param(b"\xff\xfe", id="not-utf-8"),
    pytest.param(b"", id="empty"),
]


class TestRestExtractorsOnAnUnreadableBody:
    """
    A REST body the create and update extractors cannot read records no
    groups and never raises. A body the route refuses is never read: its
    call-level record carries no params at all.
    """

    @pytest.mark.parametrize("body", UNREADABLE_BODIES)
    @pytest.mark.parametrize("operation", REST_FILTER_SET_OPERATIONS)
    def test_no_groups_are_listed(self, operation, body):
        assert _extract(operation, body=body) == listed_groups_params()

    @pytest.mark.parametrize("operation", REST_FILTER_SET_OPERATIONS)
    def test_a_groups_field_that_is_not_an_array_lists_none(self, operation):
        field = GROUPS_FIELDS[operation]
        body = json.dumps({field: {"event_type": "e"}}).encode()

        assert _extract(operation, body=body) == listed_groups_params()


class TestRestNonDurableOpeningParams:
    """The non-durable stream's opening record lists the groups it names."""

    def test_a_repeated_query_parameter_lists_its_last_value(self):
        default_params = {"filter_groups": ["[]", filter_groups_query(SENTINEL_FOLDER)]}

        recorded = _extract("consume_non_durable_events", default_params)

        assert recorded == listed_groups_params(SENTINEL_FOLDER)

    def test_the_opening_lists_the_groups(self, rest_records):
        records = rest_records(rest_consume_non_durable)

        assert params(records[0]) == listed_groups_params(SENTINEL_FOLDER)

    def test_a_stream_naming_no_groups_lists_none(self, rest_client, access_records):
        rest_client.get(f"{V1BETA}/events/stream", headers=AUTH_HEADER)

        assert params(access_records.accesses[0]) == listed_groups_params()

    @pytest.fixture
    def previous_only_records(self, rest_client, access_records):
        """Open a stream whose query names only the previous set."""
        rest_client.get(
            f"{V1BETA}/events/stream",
            params={
                "previous_filter_groups": filter_groups_query(SENTINEL_PREVIOUS_FOLDER)
            },
            headers=AUTH_HEADER,
        )
        return access_records

    def test_an_opening_naming_only_the_previous_set_lists_no_groups(
        self, previous_only_records
    ):
        assert params(previous_only_records.accesses[0]) == listed_groups_params()

    def test_an_opening_naming_only_the_previous_set_omits_it(
        self, previous_only_records
    ):
        assert SENTINEL_PREVIOUS_USER not in previous_only_records.text()

    @pytest.mark.parametrize(
        "query",
        [
            pytest.param("[{not json", id="not-json"),
            pytest.param('{"event_type": "e"}', id="an-object"),
            pytest.param('"a string"', id="a-string"),
        ],
    )
    def test_a_query_that_is_not_a_json_array_lists_no_groups(
        self, rest_client, access_records, query
    ):
        rest_client.get(
            f"{V1BETA}/events/stream",
            params={"filter_groups": query},
            headers=AUTH_HEADER,
        )

        assert params(access_records.accesses[0]) == listed_groups_params()


class TestRestErrorRecords:
    """A REST call that fails in its handler records the error's message."""

    @pytest.fixture
    def queue_not_found(self, rest_client, access_records, mocker):
        mocker.patch.object(
            DurableQueueConsumer,
            "delete_queue",
            side_effect=QueueNotFoundError(queue_name=f"event-queue:{QUEUE_ID}"),
        )
        rest_delete(rest_client)
        return access_records.accesses[0]

    def test_the_record_carries_the_status(self, queue_not_found):
        assert queue_not_found["response"]["status"] == 404

    def test_the_record_carries_the_message(self, queue_not_found):
        assert queue_not_found["response"]["detail"] == {"message": "Queue not found"}

    def test_the_record_still_carries_the_queue_id(self, queue_not_found):
        assert params(queue_not_found) == {"queue_id": QUEUE_ID}


class TestRestRequestRejectedForItsQueueId:
    """A REST request refused for its queue id records no id at all."""

    @pytest.mark.parametrize("queue_id", INVALID_QUEUE_IDS)
    def test_no_record_carries_the_id(self, rest_client, access_records, queue_id):
        rest_client.delete(
            f"{V1BETA}/queues/durable",
            params={"queue_id": queue_id},
            headers=AUTH_HEADER,
        )

        assert queue_id not in access_records.text()

    def test_the_refused_request_writes_its_record(self, rest_client, access_records):
        # Guards the check above: a refusal that wrote nothing would pass it
        # for the wrong reason.
        rest_client.delete(
            f"{V1BETA}/queues/durable",
            params={"queue_id": "bad id!"},
            headers=AUTH_HEADER,
        )

        assert len(access_records.accesses) == 1


class TestRestRecordsCarryNoSentinel:
    """
    No REST record carries a reconnect token, a set the records never read,
    a binding key or a principal.
    """

    @pytest.mark.parametrize("operation", list(REST_OPERATIONS))
    def test_no_record_carries_a_sentinel(
        self, rest_records, access_records, operation
    ):
        rest_records(REST_OPERATIONS[operation])

        assert not any(s in access_records.text() for s in NEVER_RECORDED)


@pytest.fixture
def rest_reconnect_records(rest_client, access_records):
    """
    Reconnect a non-durable REST stream with a filter update, carrying the
    reconnect token in the query (``via="query"``) or in ``Last-Event-ID``
    (``via="header"``), and return the records it wrote.
    """

    def _run(via: str) -> list[dict]:
        query = {
            "filter_groups": filter_groups_query(SENTINEL_FOLDER),
            "previous_filter_groups": filter_groups_query(SENTINEL_PREVIOUS_FOLDER),
        }
        headers = dict(AUTH_HEADER)
        if via == "query":
            query["reconnect_token"] = RECONNECT_TOKEN
        else:
            headers["Last-Event-ID"] = RECONNECT_TOKEN
        response = rest_client.get(
            f"{V1BETA}/events/stream", params=query, headers=headers
        )
        assert response.status_code == 200, response.text
        return access_records.accesses

    return _run


@pytest.mark.parametrize("via", ["query", "header"])
class TestRestReconnectRecords:
    """
    A reconnect with a filter update lists its new groups, and writes its
    records without the token, the previous groups or anything derived from
    them.
    """

    @pytest.mark.parametrize("param", ["reconnect_token", "previous_filter_groups"])
    def test_no_record_names_the_param(self, rest_reconnect_records, via, param):
        records = rest_reconnect_records(via)

        assert not any(param in (params(r) or {}) for r in records)

    def test_the_token_appears_in_no_record(
        self, rest_reconnect_records, access_records, via
    ):
        rest_reconnect_records(via)

        assert RECONNECT_TOKEN not in access_records.text()

    def test_no_record_carries_a_sentinel(
        self, rest_reconnect_records, access_records, via
    ):
        rest_reconnect_records(via)

        assert not any(s in access_records.text() for s in NEVER_RECORDED)

    def test_the_opening_lists_the_new_groups(self, rest_reconnect_records, via):
        records = rest_reconnect_records(via)

        assert params(records[0]) == listed_groups_params(SENTINEL_FOLDER)

    def test_the_stream_still_writes_its_records(self, rest_reconnect_records, via):
        # Guards the checks above: a reconnect that wrote nothing would pass
        # them for the wrong reason.
        assert len(rest_reconnect_records(via)) == 2


class TestChannelPoolRoutes:
    """The channel-pool metrics routes, which the autoscaler scrapes, write none."""

    @pytest.mark.parametrize("path", CHANNEL_POOL_PATHS)
    def test_writes_no_record(self, rest_client, access_records, path):
        rest_client.get(path)

        assert access_records.accesses == []

    def test_another_route_on_the_same_client_writes_one(
        self, rest_client, access_records
    ):
        # Guards the check above against a capture that sees nothing.
        rest_delete(rest_client)

        assert len(access_records.accesses) == 1
