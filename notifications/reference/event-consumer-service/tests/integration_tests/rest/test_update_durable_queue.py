# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Integration tests for the update durable queue endpoint, PATCH /queues/durable,
in both modes of the RabbitMQ management API switch. The suite runs at the
product default, off; the switch-on classes opt in with ``management_api_on``.
"""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import aio_pika
import pytest
from notification_common.errors.errors import QueueNotFoundError

from app.config import settings
from app.lib.binding_keys import binding_keys_from_filters
from app.lib.models.filter_group import FilterGroup
from app.lib.models.filter_type import FilterType
from app.lib.models.resource_filter import ResourceFilter
from app.lib.rabbitmq import DurableQueueConsumer
from app.lib.rabbitmq import durable_update as durable_update_module
from app.lib.rabbitmq.management_api import ManagementApiReadError
from tests.integration_tests.rest.conftest import serialize_filter_groups

# A routing key the queue holds that no filter group in these tests derives.
_OUT_OF_BAND_KEY = "out-of-band.binding.key"


def _bound_keys(queue) -> list[str]:
    return [awaited.args[1] for awaited in queue.bind.await_args_list]


def _unbound_keys(queue) -> list[str]:
    return [awaited.args[1] for awaited in queue.unbind.await_args_list]


@pytest.fixture
def mock_queue_id():
    """Return a test queue ID."""
    return "test-queue-id"


@pytest.fixture
def current_filter_group():
    """Create a current filter group for testing."""
    return FilterGroup(
        event_type="test_event",
        filters=(
            ResourceFilter(filter_type=FilterType.EQ, resource_id="test_resource"),
        ),
    )


@pytest.fixture
def new_filter_group():
    """Create a new filter group for testing."""
    return FilterGroup(
        event_type="new_test_event",
        filters=(
            ResourceFilter(
                filter_type=FilterType.STARTS_WITH_GREEDY, resource_id="new_resource/"
            ),
        ),
    )


@pytest.fixture
def current_filter_groups(current_filter_group):
    """Return a list with a current filter group."""
    return [current_filter_group]


@pytest.fixture
def new_filter_groups(new_filter_group):
    """Return a list with a new filter group."""
    return [new_filter_group]


@pytest.fixture
def update_queue_payload(mock_queue_id, current_filter_groups, new_filter_groups):
    """A payload valid in either mode: it carries both filter sets."""
    return {
        "queue_id": mock_queue_id,
        "current_filter_groups": serialize_filter_groups(current_filter_groups),
        "new_filter_groups": serialize_filter_groups(new_filter_groups),
    }


@pytest.fixture
def without_current_payload(mock_queue_id, new_filter_groups):
    """A payload that omits ``current_filter_groups``."""
    return {
        "queue_id": mock_queue_id,
        "new_filter_groups": serialize_filter_groups(new_filter_groups),
    }


@pytest.fixture
def broker(mocker, mock_queue_id):
    """
    The broker side of a REAL ``update_queue``: a lent channel, the queue the
    id resolves to (with ``bind``/``unbind`` spies), and the management API
    bindings reader, which reports a queue with no bindings unless a test says
    otherwise and is read only with the switch on.
    """
    queue = mocker.MagicMock(spec=aio_pika.queue.Queue)
    queue.name = f"event-queue:{mock_queue_id}"

    @asynccontextmanager
    async def _lend_channel(durable_pool=False):
        yield mocker.MagicMock()

    mocker.patch.object(
        DurableQueueConsumer.connector, "get_channel", side_effect=_lend_channel
    )
    mocker.patch.object(DurableQueueConsumer.connector, "get_exchange")
    mocker.patch.object(DurableQueueConsumer, "get_queue", return_value=queue)
    read = mocker.patch.object(
        durable_update_module,
        "read_queue_binding_keys",
        autospec=True,
        return_value=frozenset(),
    )
    return SimpleNamespace(queue=queue, read=read)


@pytest.mark.asyncio
class TestPatchUpdateDurableQueue:
    async def test_returns_200_on_success(
        self, client, update_queue_payload, mocker, metadata
    ):
        mocker.patch.object(
            DurableQueueConsumer,
            "update_queue",
            return_value=None,
        )

        response = client.patch(
            "/api/v1/queues/durable",
            json=update_queue_payload,
            headers=metadata,
        )

        assert response.status_code == 200
        assert response.json().get("success") is True

    async def test_v1beta_returns_200_on_success(
        self, client, update_queue_payload, mocker, metadata
    ):
        mocker.patch.object(
            DurableQueueConsumer,
            "update_queue",
            return_value=None,
        )

        response = client.patch(
            "/api/v1beta/queues/durable",
            json=update_queue_payload,
            headers=metadata,
        )

        assert response.status_code == 200
        assert response.json().get("success") is True

    async def test_calls_update_with_the_id_and_both_filter_sets(
        self,
        client,
        update_queue_payload,
        mock_queue_id,
        current_filter_groups,
        new_filter_groups,
        mocker,
        metadata,
    ):
        mock_update = mocker.patch.object(
            DurableQueueConsumer,
            "update_queue",
            return_value=None,
        )

        client.patch(
            "/api/v1/queues/durable",
            json=update_queue_payload,
            headers=metadata,
        )

        mock_update.assert_called_once_with(
            mock_queue_id,
            new_filter_groups,
            current_filter_groups=current_filter_groups,
        )

    async def test_returns_404_for_nonexistent_queue(
        self, client, update_queue_payload, mocker, metadata
    ):
        mocker.patch.object(
            DurableQueueConsumer,
            "update_queue",
            side_effect=QueueNotFoundError("test-queue-id"),
        )

        response = client.patch(
            "/api/v1/queues/durable",
            json=update_queue_payload,
            headers=metadata,
        )

        assert response.status_code == 404

    async def test_returns_401_for_missing_auth(self, client, update_queue_payload):
        response = client.patch(
            "/api/v1/queues/durable",
            json=update_queue_payload,
        )

        assert response.status_code == 401

    async def test_returns_422_for_missing_queue_id(
        self, client, current_filter_groups, new_filter_groups, metadata
    ):
        response = client.patch(
            "/api/v1/queues/durable",
            json={
                "current_filter_groups": serialize_filter_groups(current_filter_groups),
                "new_filter_groups": serialize_filter_groups(new_filter_groups),
            },
            headers=metadata,
        )

        assert response.status_code == 422

    async def test_validates_current_filter_groups(
        self, client, mock_queue_id, new_filter_groups, metadata, broker
    ):
        response = client.patch(
            "/api/v1/queues/durable",
            json={
                "queue_id": mock_queue_id,
                "current_filter_groups": [{"event_type": "e1", "filters": "nope"}],
                "new_filter_groups": serialize_filter_groups(new_filter_groups),
            },
            headers=metadata,
        )

        assert response.status_code == 422

    async def test_returns_422_for_missing_new_filter_groups(
        self, client, mock_queue_id, current_filter_groups, metadata
    ):
        response = client.patch(
            "/api/v1/queues/durable",
            json={
                "queue_id": mock_queue_id,
                "current_filter_groups": serialize_filter_groups(current_filter_groups),
            },
            headers=metadata,
        )

        assert response.status_code == 422

    async def test_returns_422_for_malformed_json(self, client, metadata):
        response = client.patch(
            "/api/v1/queues/durable",
            content="not json",
            headers=metadata,
        )

        assert response.status_code == 422

    async def test_returns_422_for_invalid_new_filter_groups(
        self, client, mock_queue_id, current_filter_groups, metadata
    ):
        invalid_resource_id = (
            "https://exampleaccount.blob.core.windows.net/example-container/"
            "ov-content/Users/user@example.com"
        )
        invalid_payload = {
            "queue_id": mock_queue_id,
            "current_filter_groups": serialize_filter_groups(current_filter_groups),
            "new_filter_groups": [
                {
                    "event_type": "omni.storage.dir_created",
                    "filters": [
                        {
                            "filter_type": 2,
                            "resource_id": invalid_resource_id,
                        }
                    ],
                }
            ],
        }

        response = client.patch(
            "/api/v1/queues/durable",
            json=invalid_payload,
            headers=metadata,
        )

        assert response.status_code == 422
        error_detail = response.json().get("detail", "")

        expected_error = (
            "When consuming storage events only folders values are "
            "supported, and the resource_id value must end with a '/'"
        )
        assert error_detail == expected_error


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
class TestPatchWithAnEmptyNewFilterSet:
    """
    With the management API switch on, an empty ``new_filter_groups`` is
    refused before any broker work.
    """

    @pytest.fixture
    def empty_payload(self, mock_queue_id):
        return {"queue_id": mock_queue_id, "new_filter_groups": []}

    async def test_returns_422(self, client, empty_payload, metadata, broker):
        response = client.patch(
            "/api/v1/queues/durable", json=empty_payload, headers=metadata
        )

        assert response.status_code == 422

    async def test_the_422_names_new_filter_groups(
        self, client, empty_payload, metadata, broker
    ):
        response = client.patch(
            "/api/v1/queues/durable", json=empty_payload, headers=metadata
        )

        assert response.json()["detail"][0]["loc"] == ["body", "new_filter_groups"]

    async def test_never_reads_the_bindings(
        self, client, empty_payload, metadata, broker
    ):
        client.patch("/api/v1/queues/durable", json=empty_payload, headers=metadata)

        broker.read.assert_not_awaited()

    async def test_never_looks_up_the_queue(
        self, client, empty_payload, metadata, broker
    ):
        client.patch("/api/v1/queues/durable", json=empty_payload, headers=metadata)

        DurableQueueConsumer.get_queue.assert_not_awaited()


@pytest.mark.asyncio
class TestPatchWithAnEmptyNewFilterSetWithoutTheManagementApi:
    """
    With the management API switch off, an empty ``new_filter_groups`` is
    accepted, as before 1.13: the update unbinds what the current set names.
    """

    @pytest.fixture
    def empty_payload(self, mock_queue_id, current_filter_groups):
        return {
            "queue_id": mock_queue_id,
            "current_filter_groups": serialize_filter_groups(current_filter_groups),
            "new_filter_groups": [],
        }

    async def test_returns_200(self, client, empty_payload, metadata, broker):
        response = client.patch(
            "/api/v1/queues/durable", json=empty_payload, headers=metadata
        )

        assert response.status_code == 200

    async def test_unbinds_the_current_filters(
        self, client, empty_payload, metadata, broker, current_filter_groups
    ):
        client.patch("/api/v1/queues/durable", json=empty_payload, headers=metadata)

        assert _unbound_keys(broker.queue) == binding_keys_from_filters(
            current_filter_groups
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field", ["current_filter_groups", "new_filter_groups"], ids=str
)
@pytest.mark.parametrize("management_api", [False, True], ids=["off", "on"])
class TestPatchWithMoreThanAHundredGroups:
    """Either list holds at most 100 filter groups, in both modes."""

    @pytest.fixture
    def oversize_payload(
        self, mocker, management_api, field, update_queue_payload, new_filter_group
    ):
        mocker.patch.object(
            settings.settings, "rabbitmq_management_enabled", management_api
        )
        return {
            **update_queue_payload,
            field: serialize_filter_groups([new_filter_group] * 101),
        }

    async def test_returns_422(self, client, oversize_payload, metadata, broker):
        response = client.patch(
            "/api/v1/queues/durable", json=oversize_payload, headers=metadata
        )

        assert response.status_code == 422

    async def test_the_422_names_the_list(
        self, client, oversize_payload, metadata, broker, field
    ):
        response = client.patch(
            "/api/v1/queues/durable", json=oversize_payload, headers=metadata
        )

        assert response.json()["detail"][0]["loc"] == ["body", field]


@pytest.mark.asyncio
class TestPatchWithoutCurrentFilterGroups:
    """
    With the management API switch off, the product default, a body that
    omits ``current_filter_groups`` is refused as a missing field would be, as
    before 1.13: the update would otherwise silently remove nothing.
    """

    @pytest.fixture
    def update_queue(self, mocker):
        return mocker.patch.object(DurableQueueConsumer, "update_queue")

    async def test_returns_422(
        self, client, without_current_payload, metadata, update_queue
    ):
        response = client.patch(
            "/api/v1/queues/durable", json=without_current_payload, headers=metadata
        )

        assert response.status_code == 422

    async def test_the_422_is_a_missing_field_error_naming_it(
        self, client, without_current_payload, metadata, update_queue
    ):
        # The HTTPValidationError shape the route declares for its 422.
        response = client.patch(
            "/api/v1/queues/durable", json=without_current_payload, headers=metadata
        )

        assert [(d["type"], d["loc"]) for d in response.json()["detail"]] == [
            ("missing", ["body", "current_filter_groups"])
        ]

    async def test_never_reaches_the_update(
        self, client, without_current_payload, metadata, update_queue
    ):
        client.patch(
            "/api/v1/queues/durable", json=without_current_payload, headers=metadata
        )

        update_queue.assert_not_called()

    async def test_accepts_an_explicit_empty_list(
        self, client, without_current_payload, metadata, update_queue
    ):
        response = client.patch(
            "/api/v1/queues/durable",
            json={**without_current_payload, "current_filter_groups": []},
            headers=metadata,
        )

        assert response.status_code == 200


@pytest.mark.asyncio
class TestPatchWithoutTheManagementApi:
    """
    With the management API switch off, the update runs for real against a
    stand-in broker and moves the bindings from the client's current set to
    the new one, never reading the broker's bindings.
    """

    async def test_binds_the_new_filters(
        self, client, update_queue_payload, metadata, broker, new_filter_groups
    ):
        client.patch(
            "/api/v1/queues/durable", json=update_queue_payload, headers=metadata
        )

        assert _bound_keys(broker.queue) == binding_keys_from_filters(new_filter_groups)

    async def test_unbinds_the_current_filters(
        self, client, update_queue_payload, metadata, broker, current_filter_groups
    ):
        client.patch(
            "/api/v1/queues/durable", json=update_queue_payload, headers=metadata
        )

        assert _unbound_keys(broker.queue) == binding_keys_from_filters(
            current_filter_groups
        )

    async def test_never_reads_the_bindings(
        self, client, update_queue_payload, metadata, broker
    ):
        client.patch(
            "/api/v1/queues/durable", json=update_queue_payload, headers=metadata
        )

        broker.read.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
class TestPatchWithTheManagementApi:
    """
    With the management API switch on, ``current_filter_groups`` may be
    omitted and is ignored when sent: the update runs for real against a
    stand-in broker and diffs against the bindings it reports.
    """

    async def test_accepts_a_request_without_current_filter_groups(
        self, client, without_current_payload, metadata, broker
    ):
        response = client.patch(
            "/api/v1/queues/durable", json=without_current_payload, headers=metadata
        )

        assert response.status_code == 200

    async def test_still_validates_a_supplied_current_filter_groups(
        self, client, without_current_payload, metadata, broker
    ):
        # Ignored, but still well-formed: a malformed group is a 422.
        response = client.patch(
            "/api/v1/queues/durable",
            json={
                **without_current_payload,
                "current_filter_groups": [{"event_type": "e1", "filters": "nope"}],
            },
            headers=metadata,
        )

        assert response.status_code == 422

    async def test_unbinds_what_the_broker_reports_not_the_current_set(
        self, client, update_queue_payload, metadata, broker
    ):
        # The client's current set names a filter the queue does not hold;
        # only the key the broker reports is unbound.
        broker.read.return_value = frozenset({_OUT_OF_BAND_KEY})

        client.patch(
            "/api/v1/queues/durable", json=update_queue_payload, headers=metadata
        )

        assert _unbound_keys(broker.queue) == [_OUT_OF_BAND_KEY]


@pytest.mark.asyncio
@pytest.mark.usefixtures("management_api_on")
@pytest.mark.parametrize(
    "sends_current", [False, True], ids=["without-current", "with-current"]
)
class TestPatchWhenTheBindingsReadFails:
    """
    With the management API switch on, a bindings read that fails ends the
    update as a 500 with nothing changed, whether or not the request carries
    ``current_filter_groups`` -- the client's own record is never a fallback.
    """

    @pytest.fixture
    def failing_read(self, broker):
        broker.read.side_effect = ManagementApiReadError("HTTP 401: the cause")
        return broker

    @pytest.fixture
    def payload(self, update_queue_payload, without_current_payload, sends_current):
        return update_queue_payload if sends_current else without_current_payload

    async def test_returns_500(self, client, payload, metadata, failing_read):
        response = client.patch(
            "/api/v1/queues/durable", json=payload, headers=metadata
        )

        assert response.status_code == 500

    async def test_tells_the_client_nothing_was_changed(
        self, client, payload, metadata, failing_read
    ):
        response = client.patch(
            "/api/v1/queues/durable", json=payload, headers=metadata
        )

        assert response.json()["detail"] == (
            "Internal Server Error: The service could not read the queue's "
            "current filters from the message broker, so nothing was changed. "
            "Retry the update."
        )

    @pytest.mark.parametrize("broker_call", ["bind", "unbind"])
    async def test_changes_no_binding(
        self, client, payload, metadata, failing_read, broker_call
    ):
        client.patch("/api/v1/queues/durable", json=payload, headers=metadata)

        getattr(failing_read.queue, broker_call).assert_not_awaited()
