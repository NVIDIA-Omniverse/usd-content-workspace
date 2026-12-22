# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
gRPC conformance tests for UpdateDurableQueue.

Contract under test:
  rpc UpdateDurableQueue(UpdateDurableQueueRequest) returns (UpdateDurableQueueResponse)

What the service starts the update from depends on whether it uses the
RabbitMQ management API (CONFORMANCE_MANAGEMENT_API_ENABLED names the mode the
service under test runs in). Without it (the default) the service diffs
current_filter_groups, the client's record of the queue's filters, against
new_filter_groups; with it, current_filter_groups is ignored and the service
reads the queue's filters from the broker. A portable client always sends an
accurate current_filter_groups, which every test here does unless it is
testing the field's absence.

Expected behaviour, in both modes:
  - Updating an existing queue with valid filter groups succeeds.
  - Updating a non-existent queue returns NOT_FOUND.
  - A request without current_filter_groups is a request with an empty one,
    which both modes accept: it succeeds on an existing queue and returns
    NOT_FOUND for a non-existent one.
  - Providing an empty queue_id returns INVALID_ARGUMENT or NOT_FOUND.
  - A ResourceFilter with FILTER_TYPE_EQ and an empty resource_id returns INVALID_ARGUMENT.

Without the management API:
  - An empty new_filter_groups is accepted: it removes the filters
    current_filter_groups names.
  - A malformed current_filter_groups returns INVALID_ARGUMENT.

With the management API:
  - An empty new_filter_groups returns INVALID_ARGUMENT.
  - A malformed current_filter_groups is ignored.
"""

import grpc
import pytest
from nvidia.omniverse.notifications.consumer.v1beta import event_consumer_pb2 as pb2

from conformance_tests.conftest import MANAGEMENT_API_ENABLED

pytestmark = pytest.mark.grpc

only_with_the_management_api = pytest.mark.skipif(
    not MANAGEMENT_API_ENABLED, reason="CONFORMANCE_MANAGEMENT_API_ENABLED not set"
)
only_without_the_management_api = pytest.mark.skipif(
    MANAGEMENT_API_ENABLED, reason="CONFORMANCE_MANAGEMENT_API_ENABLED set"
)

_NON_EXISTENT_QUEUE_ID = "00000000-0000-0000-0000-000000000000"


class TestUpdateDurableQueue:
    def _make_filter_group(self, event_type: str = "conformance.event.test"):
        return pb2.FilterGroup(
            event_type=event_type,
            filters=[
                pb2.ResourceFilter(
                    filter_type=pb2.ResourceFilter.FilterType.FILTER_TYPE_EQ,
                    resource_id="test-resource/",
                )
            ],
        )

    def _malformed_filter_group(self):
        """EQ with an empty resource_id, which the service refuses."""
        return pb2.FilterGroup(
            event_type="conformance.event.malformed",
            filters=[
                pb2.ResourceFilter(
                    filter_type=pb2.ResourceFilter.FilterType.FILTER_TYPE_EQ,
                    resource_id="",
                )
            ],
        )

    def _create_queue(self, consumer_stub, grpc_metadata, event_type) -> str:
        create_resp = consumer_stub.CreateDurableQueue(
            pb2.CreateDurableQueueRequest(
                filter_groups=[self._make_filter_group(event_type)]
            ),
            metadata=grpc_metadata,
        )
        assert (
            create_resp.queue_id
        ), "Prerequisite: CreateDurableQueue returned empty queue_id."
        return create_resp.queue_id

    def _delete_queue(self, consumer_stub, grpc_metadata, queue_id):
        try:
            consumer_stub.DeleteDurableQueue(
                pb2.DeleteDurableQueueRequest(queue_id=queue_id),
                metadata=grpc_metadata,
            )
        except grpc.RpcError:
            pass

    def test_update_existing_queue_succeeds(self, consumer_stub, grpc_metadata):
        """
        UpdateDurableQueue on an existing queue must return success=True.
        """
        queue_id = self._create_queue(
            consumer_stub, grpc_metadata, "conformance.original"
        )
        try:
            request = pb2.UpdateDurableQueueRequest(queue_id=queue_id)
            request.current_filter_groups.append(
                self._make_filter_group("conformance.original")
            )
            request.new_filter_groups.append(
                self._make_filter_group("conformance.updated")
            )
            # UpdateDurableQueueResponse is an empty message;
            # completing without raising a gRPC error signals success.
            consumer_stub.UpdateDurableQueue(request, metadata=grpc_metadata)
        finally:
            self._delete_queue(consumer_stub, grpc_metadata, queue_id)

    def test_update_nonexistent_queue_returns_not_found(
        self, consumer_stub, grpc_metadata
    ):
        """
        UpdateDurableQueue on a queue that does not exist must return NOT_FOUND.
        """
        request = pb2.UpdateDurableQueueRequest(queue_id=_NON_EXISTENT_QUEUE_ID)
        request.current_filter_groups.append(self._make_filter_group("conformance.old"))
        request.new_filter_groups.append(self._make_filter_group("conformance.new"))

        try:
            consumer_stub.UpdateDurableQueue(request, metadata=grpc_metadata)
            pytest.fail(
                f"Expected UpdateDurableQueue for non-existent queue "
                f"'{_NON_EXISTENT_QUEUE_ID}' to raise NOT_FOUND, but it succeeded."
            )
        except grpc.RpcError as exc:
            assert exc.code() == grpc.StatusCode.NOT_FOUND, (
                f"Expected NOT_FOUND when updating non-existent queue "
                f"'{_NON_EXISTENT_QUEUE_ID}', but got {exc.code().name}.\n"
                f"Error details: {exc.details()}"
            )

    def test_update_existing_queue_without_current_filter_groups_succeeds(
        self, consumer_stub, grpc_metadata
    ):
        """
        UpdateDurableQueue on an existing queue with only new_filter_groups must
        succeed in both modes: an absent repeated field is an empty one, which
        both accept. With the management API the service reads the queue's
        current filters from the broker itself; without it the update removes
        nothing.
        """
        queue_id = self._create_queue(
            consumer_stub, grpc_metadata, "conformance.original"
        )
        try:
            request = pb2.UpdateDurableQueueRequest(queue_id=queue_id)
            request.new_filter_groups.append(
                self._make_filter_group("conformance.updated")
            )
            # Completing without raising a gRPC error signals success.
            consumer_stub.UpdateDurableQueue(request, metadata=grpc_metadata)
        finally:
            self._delete_queue(consumer_stub, grpc_metadata, queue_id)

    def test_update_nonexistent_queue_without_current_filter_groups_returns_not_found(
        self, consumer_stub, grpc_metadata
    ):
        """
        A request without current_filter_groups for a queue that does not exist
        must return NOT_FOUND, not INVALID_ARGUMENT, in both modes.
        """
        request = pb2.UpdateDurableQueueRequest(queue_id=_NON_EXISTENT_QUEUE_ID)
        request.new_filter_groups.append(self._make_filter_group("conformance.new"))

        try:
            consumer_stub.UpdateDurableQueue(request, metadata=grpc_metadata)
            pytest.fail(
                f"Expected UpdateDurableQueue for non-existent queue "
                f"'{_NON_EXISTENT_QUEUE_ID}' to raise NOT_FOUND, but it succeeded."
            )
        except grpc.RpcError as exc:
            assert exc.code() == grpc.StatusCode.NOT_FOUND, (
                f"Expected NOT_FOUND when updating non-existent queue "
                f"'{_NON_EXISTENT_QUEUE_ID}' without current_filter_groups, but "
                f"got {exc.code().name}.\n"
                f"Error details: {exc.details()}"
            )

    @only_with_the_management_api
    def test_update_with_empty_new_filter_groups_returns_invalid_argument(
        self, consumer_stub, grpc_metadata
    ):
        """
        With the management API, an empty new_filter_groups must return
        INVALID_ARGUMENT: the update replaces the queue's filters, and a queue
        needs at least one filter group. The refusal comes before the queue
        lookup, so a non-existent queue_id is refused the same way.
        """
        request = pb2.UpdateDurableQueueRequest(queue_id=_NON_EXISTENT_QUEUE_ID)

        try:
            consumer_stub.UpdateDurableQueue(request, metadata=grpc_metadata)
            pytest.fail(
                "Expected UpdateDurableQueue with an empty new_filter_groups to "
                "return INVALID_ARGUMENT, but the call succeeded."
            )
        except grpc.RpcError as exc:
            assert exc.code() == grpc.StatusCode.INVALID_ARGUMENT, (
                f"Expected INVALID_ARGUMENT for an empty new_filter_groups, "
                f"but got {exc.code().name}. Error: {exc.details()}"
            )

    @only_without_the_management_api
    def test_update_with_empty_new_filter_groups_succeeds(
        self, consumer_stub, grpc_metadata
    ):
        """
        Without the management API, an empty new_filter_groups is accepted:
        the update removes the filters current_filter_groups names.
        """
        queue_id = self._create_queue(
            consumer_stub, grpc_metadata, "conformance.original"
        )
        try:
            request = pb2.UpdateDurableQueueRequest(queue_id=queue_id)
            request.current_filter_groups.append(
                self._make_filter_group("conformance.original")
            )
            # Completing without raising a gRPC error signals success.
            consumer_stub.UpdateDurableQueue(request, metadata=grpc_metadata)
        finally:
            self._delete_queue(consumer_stub, grpc_metadata, queue_id)

    @only_without_the_management_api
    def test_update_with_malformed_current_filter_groups_returns_invalid_argument(
        self, consumer_stub, grpc_metadata
    ):
        """
        Without the management API, current_filter_groups drives the update,
        so a malformed one must return INVALID_ARGUMENT.
        """
        queue_id = self._create_queue(
            consumer_stub, grpc_metadata, "conformance.original"
        )
        try:
            request = pb2.UpdateDurableQueueRequest(queue_id=queue_id)
            request.current_filter_groups.append(self._malformed_filter_group())
            request.new_filter_groups.append(
                self._make_filter_group("conformance.updated")
            )

            consumer_stub.UpdateDurableQueue(request, metadata=grpc_metadata)
            pytest.fail(
                "Expected UpdateDurableQueue with a malformed "
                "current_filter_groups to return INVALID_ARGUMENT, but it "
                "succeeded."
            )
        except grpc.RpcError as exc:
            assert exc.code() == grpc.StatusCode.INVALID_ARGUMENT, (
                f"Expected INVALID_ARGUMENT for a malformed current_filter_groups, "
                f"but got {exc.code().name}. Error: {exc.details()}"
            )
        finally:
            self._delete_queue(consumer_stub, grpc_metadata, queue_id)

    @only_with_the_management_api
    def test_update_with_malformed_current_filter_groups_succeeds(
        self, consumer_stub, grpc_metadata
    ):
        """
        With the management API, current_filter_groups is ignored, so even a
        malformed one does not fail the update.
        """
        queue_id = self._create_queue(
            consumer_stub, grpc_metadata, "conformance.original"
        )
        try:
            request = pb2.UpdateDurableQueueRequest(queue_id=queue_id)
            request.current_filter_groups.append(self._malformed_filter_group())
            request.new_filter_groups.append(
                self._make_filter_group("conformance.updated")
            )
            # Completing without raising a gRPC error signals success.
            consumer_stub.UpdateDurableQueue(request, metadata=grpc_metadata)
        finally:
            self._delete_queue(consumer_stub, grpc_metadata, queue_id)

    def test_update_with_empty_queue_id_returns_error(
        self, consumer_stub, grpc_metadata
    ):
        """
        Providing an empty queue_id must return an error (INVALID_ARGUMENT or NOT_FOUND).
        """
        request = pb2.UpdateDurableQueueRequest(queue_id="")
        request.current_filter_groups.append(self._make_filter_group())
        request.new_filter_groups.append(self._make_filter_group())

        try:
            consumer_stub.UpdateDurableQueue(request, metadata=grpc_metadata)
            pytest.fail(
                "Expected UpdateDurableQueue with empty queue_id to return a "
                "gRPC error, but the call succeeded."
            )
        except grpc.RpcError as exc:
            assert exc.code() in (
                grpc.StatusCode.INVALID_ARGUMENT,
                grpc.StatusCode.NOT_FOUND,
            ), (
                f"Expected INVALID_ARGUMENT or NOT_FOUND for empty queue_id, "
                f"but got {exc.code().name}. Error: {exc.details()}"
            )

    def test_update_with_eq_filter_and_empty_resource_id_returns_invalid_argument(
        self, consumer_stub, grpc_metadata
    ):
        """
        A ResourceFilter with FILTER_TYPE_EQ and an empty resource_id is invalid.
        The service must return INVALID_ARGUMENT with a message explaining the problem.
        """
        queue_id = self._create_queue(
            consumer_stub, grpc_metadata, "conformance.event.eq"
        )
        try:
            invalid_request = pb2.UpdateDurableQueueRequest(queue_id=queue_id)
            invalid_request.current_filter_groups.append(
                self._make_filter_group("conformance.event.eq")
            )
            invalid_request.new_filter_groups.append(self._malformed_filter_group())

            consumer_stub.UpdateDurableQueue(invalid_request, metadata=grpc_metadata)
            pytest.fail(
                "Expected UpdateDurableQueue with FILTER_TYPE_EQ and empty "
                "resource_id to return INVALID_ARGUMENT, but it succeeded."
            )
        except grpc.RpcError as exc:
            assert exc.code() == grpc.StatusCode.INVALID_ARGUMENT, (
                f"Expected INVALID_ARGUMENT for EQ filter with empty resource_id, "
                f"but got {exc.code().name}. Error: {exc.details()}"
            )
            expected_fragment = "Resource id is required when filter type is EQ"
            details = exc.details() or ""
            assert expected_fragment in details, (
                f"Expected error details to contain '{expected_fragment}', "
                f"but got: '{details}'"
            )
        finally:
            self._delete_queue(consumer_stub, grpc_metadata, queue_id)
