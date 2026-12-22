# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REST conformance tests for PATCH /api/v1beta/queues/durable (UpdateDurableQueue).

Contract under test:
  PATCH /api/v1beta/queues/durable
    Body: {
      "queue_id": "<id>",
      "new_filter_groups": [ FilterGroup... ],
      "current_filter_groups": [ FilterGroup... ]
    }

What the service starts the update from depends on whether it uses the
RabbitMQ management API (CONFORMANCE_MANAGEMENT_API_ENABLED names the mode the
service under test runs in). Without it (the default) the service diffs
current_filter_groups, the client's record of the queue's filters, against
new_filter_groups, and the body must carry current_filter_groups; with it,
current_filter_groups is optional and ignored, and the service reads the
queue's filters from the broker. A portable client always sends an accurate
current_filter_groups, which every test here does unless it is testing the
field's absence.

Expected behaviour, in both modes:
  - Returns HTTP 200 with {"success": true} for an existing queue.
  - Returns HTTP 404 for a non-existent queue_id.
  - Returns HTTP 422 when queue_id or new_filter_groups is missing from the
    body, or when either list holds more than 100 filter groups.
  - Returns HTTP 422 for invalid JSON body.
  - Returns HTTP 401 when auth is required and no token is sent (requires_auth).

Without the management API:
  - Returns HTTP 422, naming current_filter_groups, when the body omits it.
  - Accepts an empty current_filter_groups and an empty new_filter_groups.

With the management API:
  - Returns HTTP 200 for an existing queue, and HTTP 404 for a non-existent
    one, when the body omits current_filter_groups.
  - Returns HTTP 422 when new_filter_groups is empty.
"""

import httpx
import pytest

from conformance_tests.conftest import AUTH_REQUIRED, MANAGEMENT_API_ENABLED

pytestmark = pytest.mark.rest

only_with_the_management_api = pytest.mark.skipif(
    not MANAGEMENT_API_ENABLED, reason="CONFORMANCE_MANAGEMENT_API_ENABLED not set"
)
only_without_the_management_api = pytest.mark.skipif(
    MANAGEMENT_API_ENABLED, reason="CONFORMANCE_MANAGEMENT_API_ENABLED set"
)

# The most filter groups either list may hold.
_MAX_FILTER_GROUPS = 100

_NON_EXISTENT_QUEUE_ID = "00000000-0000-0000-0000-000000000000"
_CURRENT_FILTER = {
    "event_type": "conformance.original.event",
    "filters": [{"filter_type": "eq", "resource_id": "resource/"}],
}
_NEW_FILTER = {
    "event_type": "conformance.updated.event",
    "filters": [{"filter_type": "starts_with_greedy", "resource_id": "updated/"}],
}


class TestPatchUpdateDurableQueue:
    def _create_queue(self, http_client, filter_groups=None) -> str:
        """Helper: create a queue and return its queue_id."""
        body = {
            "filter_groups": (
                filter_groups if filter_groups is not None else [_CURRENT_FILTER]
            )
        }
        resp = http_client.post("/api/v1beta/queues/durable", json=body)
        assert resp.status_code == 200, f"Failed to create queue: {resp.text}"
        queue_id = resp.json().get("queue_id")
        assert queue_id, "CreateDurableQueue returned empty queue_id."
        return queue_id

    def _delete_queue(self, http_client, queue_id: str):
        """Helper: delete a queue (best-effort cleanup)."""
        http_client.delete(f"/api/v1beta/queues/durable?queue_id={queue_id}")

    def test_update_existing_queue_returns_200_with_success_true(self, http_client):
        """
        PATCH /api/v1beta/queues/durable with a valid body for an existing queue
        must return HTTP 200 and {"success": true}.
        """
        queue_id = self._create_queue(http_client)
        try:
            response = http_client.patch(
                "/api/v1beta/queues/durable",
                json={
                    "queue_id": queue_id,
                    "current_filter_groups": [_CURRENT_FILTER],
                    "new_filter_groups": [_NEW_FILTER],
                },
            )
            assert response.status_code == 200, (
                f"Expected HTTP 200 for updating existing queue '{queue_id}', "
                f"but got {response.status_code}. Body: {response.text}"
            )
            body = response.json()
            assert (
                body.get("success") is True
            ), f'Expected {{"success": true}} but got: {body}'
        finally:
            self._delete_queue(http_client, queue_id)

    def test_update_nonexistent_queue_returns_404(self, http_client):
        """
        PATCH /api/v1beta/queues/durable with a non-existent queue_id must
        return HTTP 404.
        """
        response = http_client.patch(
            "/api/v1beta/queues/durable",
            json={
                "queue_id": _NON_EXISTENT_QUEUE_ID,
                "current_filter_groups": [_CURRENT_FILTER],
                "new_filter_groups": [_NEW_FILTER],
            },
        )
        assert response.status_code == 404, (
            f"Expected HTTP 404 for non-existent queue '{_NON_EXISTENT_QUEUE_ID}', "
            f"but got {response.status_code}. Body: {response.text}"
        )

    def test_update_with_missing_queue_id_returns_422(self, http_client):
        """
        PATCH /api/v1beta/queues/durable without 'queue_id' in the body must
        return HTTP 422.
        """
        response = http_client.patch(
            "/api/v1beta/queues/durable",
            json={
                "current_filter_groups": [_CURRENT_FILTER],
                "new_filter_groups": [_NEW_FILTER],
            },
        )
        assert response.status_code == 422, (
            f"Expected HTTP 422 for missing queue_id, "
            f"but got {response.status_code}. Body: {response.text}"
        )

    @only_with_the_management_api
    def test_update_without_current_filter_groups_is_accepted(self, http_client):
        """
        With the management API, 'current_filter_groups' is optional: a body
        without it is a valid request, so a non-existent queue_id is HTTP 404,
        not 422.
        """
        response = http_client.patch(
            "/api/v1beta/queues/durable",
            json={
                "queue_id": _NON_EXISTENT_QUEUE_ID,
                "new_filter_groups": [_NEW_FILTER],
            },
        )
        assert response.status_code == 404, (
            f"Expected HTTP 404 for a non-existent queue updated without "
            f"current_filter_groups, but got {response.status_code}. "
            f"Body: {response.text}"
        )

    @only_with_the_management_api
    def test_update_existing_queue_without_current_filter_groups_returns_200(
        self, http_client
    ):
        """
        With the management API, PATCH /api/v1beta/queues/durable for an
        existing queue with only 'new_filter_groups' must return HTTP 200 and
        {"success": true}: the service reads the queue's current filters from
        the broker itself.
        """
        queue_id = self._create_queue(http_client)
        try:
            response = http_client.patch(
                "/api/v1beta/queues/durable",
                json={"queue_id": queue_id, "new_filter_groups": [_NEW_FILTER]},
            )
            assert response.status_code == 200, (
                f"Expected HTTP 200 for updating existing queue '{queue_id}' "
                f"without current_filter_groups, but got {response.status_code}. "
                f"Body: {response.text}"
            )
            body = response.json()
            assert (
                body.get("success") is True
            ), f'Expected {{"success": true}} but got: {body}'
        finally:
            self._delete_queue(http_client, queue_id)

    @only_without_the_management_api
    def test_update_without_current_filter_groups_returns_422(self, http_client):
        """
        Without the management API, the update diffs 'current_filter_groups',
        so a body without it must return HTTP 422, before the queue is looked
        up: a non-existent queue_id gets the 422 too.
        """
        response = http_client.patch(
            "/api/v1beta/queues/durable",
            json={
                "queue_id": _NON_EXISTENT_QUEUE_ID,
                "new_filter_groups": [_NEW_FILTER],
            },
        )
        assert response.status_code == 422, (
            f"Expected HTTP 422 for a body without current_filter_groups, "
            f"but got {response.status_code}. Body: {response.text}"
        )

    @only_without_the_management_api
    def test_the_422_for_a_missing_current_filter_groups_names_it(self, http_client):
        """
        The 422 for a body without 'current_filter_groups' is a standard
        validation error located at that field.
        """
        response = http_client.patch(
            "/api/v1beta/queues/durable",
            json={
                "queue_id": _NON_EXISTENT_QUEUE_ID,
                "new_filter_groups": [_NEW_FILTER],
            },
        )
        locations = [error.get("loc") for error in response.json().get("detail", [])]
        assert ["body", "current_filter_groups"] in locations, (
            f"Expected the 422 to name body.current_filter_groups, "
            f"but got: {response.text}"
        )

    @only_without_the_management_api
    def test_update_with_empty_current_filter_groups_returns_200(self, http_client):
        """
        Without the management API, an empty 'current_filter_groups' is
        accepted: the update then removes nothing.
        """
        queue_id = self._create_queue(http_client)
        try:
            response = http_client.patch(
                "/api/v1beta/queues/durable",
                json={
                    "queue_id": queue_id,
                    "current_filter_groups": [],
                    "new_filter_groups": [_NEW_FILTER],
                },
            )
            assert response.status_code == 200, (
                f"Expected HTTP 200 for an empty current_filter_groups, "
                f"but got {response.status_code}. Body: {response.text}"
            )
        finally:
            self._delete_queue(http_client, queue_id)

    @only_without_the_management_api
    def test_update_with_empty_new_filter_groups_returns_200(self, http_client):
        """
        Without the management API, an empty 'new_filter_groups' is accepted:
        the update removes the filters 'current_filter_groups' names.
        """
        queue_id = self._create_queue(http_client)
        try:
            response = http_client.patch(
                "/api/v1beta/queues/durable",
                json={
                    "queue_id": queue_id,
                    "current_filter_groups": [_CURRENT_FILTER],
                    "new_filter_groups": [],
                },
            )
            assert response.status_code == 200, (
                f"Expected HTTP 200 for an empty new_filter_groups, "
                f"but got {response.status_code}. Body: {response.text}"
            )
        finally:
            self._delete_queue(http_client, queue_id)

    @pytest.mark.parametrize("field", ["current_filter_groups", "new_filter_groups"])
    def test_update_with_more_than_a_hundred_groups_returns_422(
        self, http_client, field
    ):
        """
        Either list holds at most 100 filter groups, in both modes.
        """
        body = {
            "queue_id": _NON_EXISTENT_QUEUE_ID,
            "current_filter_groups": [_CURRENT_FILTER],
            "new_filter_groups": [_NEW_FILTER],
            field: [_NEW_FILTER] * (_MAX_FILTER_GROUPS + 1),
        }
        response = http_client.patch("/api/v1beta/queues/durable", json=body)
        assert response.status_code == 422, (
            f"Expected HTTP 422 for {_MAX_FILTER_GROUPS + 1} groups in {field}, "
            f"but got {response.status_code}. Body: {response.text}"
        )

    @only_with_the_management_api
    def test_update_with_empty_new_filter_groups_returns_422(self, http_client):
        """
        With the management API, PATCH /api/v1beta/queues/durable with an
        empty 'new_filter_groups' must return HTTP 422: the update replaces
        the queue's filters, and a queue needs at least one filter group.
        """
        response = http_client.patch(
            "/api/v1beta/queues/durable",
            json={"queue_id": _NON_EXISTENT_QUEUE_ID, "new_filter_groups": []},
        )
        assert response.status_code == 422, (
            f"Expected HTTP 422 for an empty new_filter_groups, "
            f"but got {response.status_code}. Body: {response.text}"
        )

    def test_update_with_missing_new_filter_groups_returns_422(self, http_client):
        """
        PATCH /api/v1beta/queues/durable without 'new_filter_groups' must
        return HTTP 422.
        """
        response = http_client.patch(
            "/api/v1beta/queues/durable",
            json={
                "queue_id": "some-queue-id",
                "current_filter_groups": [_CURRENT_FILTER],
            },
        )
        assert response.status_code == 422, (
            f"Expected HTTP 422 for missing new_filter_groups, "
            f"but got {response.status_code}. Body: {response.text}"
        )

    def test_update_with_invalid_json_returns_422(self, http_client):
        """PATCH /api/v1beta/queues/durable with non-JSON body must return HTTP 422."""
        response = http_client.patch(
            "/api/v1beta/queues/durable",
            content="not json at all",
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422, (
            f"Expected HTTP 422 for invalid JSON, "
            f"but got {response.status_code}. Body: {response.text}"
        )

    @pytest.mark.skipif(not AUTH_REQUIRED, reason="AUTH_REQUIRED not set")
    def test_update_without_auth_returns_401(self, rest_base_url):
        """PATCH /api/v1beta/queues/durable without Authorization header must return 401."""
        response = httpx.patch(
            f"{rest_base_url}/api/v1beta/queues/durable",
            json={
                "queue_id": "some-id",
                "current_filter_groups": [_CURRENT_FILTER],
                "new_filter_groups": [_NEW_FILTER],
            },
        )
        assert response.status_code == 401, (
            f"Expected HTTP 401 when no Authorization header is sent, "
            f"but got {response.status_code}. Body: {response.text}"
        )
