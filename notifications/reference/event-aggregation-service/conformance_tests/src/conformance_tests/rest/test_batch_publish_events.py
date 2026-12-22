# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REST conformance tests for POST /api/v1beta/events/batch (BatchPublishEvents).

Contract under test:
  POST /api/v1beta/events/batch
    Body: {
      "events": [ Event, ... ]   (max 1000)
    }

Expected behaviour:
  - Returns HTTP 200 with a results array whose length equals the input count.
  - Each result in the array has success == true for valid events.
  - An empty events array returns HTTP 400 (not 422 — the service explicitly
    rejects it as a BadRequestError).
  - Missing events field → 422 (Pydantic validation).
  - An event in the list with an invalid field → 422.
  - events list exceeding 1000 items → 422.
  - An event whose message encodes to more than 65536 JSON bytes → 422 for
    the whole batch.
  - An event whose event_type does not match ^[a-zA-Z0-9._-]+$ → 422 for the
    whole batch.
  - A request body one byte over the service's REST request-body limit
    (CONFORMANCE_REST_MAX_REQUEST_BYTES, default 4194304) → 413 with an
    application/json body whose detail is a non-empty string, whether the body
    is sent with a Content-Length or chunked without one.
  - A request body of exactly that limit → 200: the limit is inclusive.
  - Returns HTTP 401 when auth is required and no token is sent (requires_auth).
"""

import pytest

from conformance_tests.conftest import (
    AUTH_REQUIRED,
    MAX_EVENT_MESSAGE_BYTES,
    REST_MAX_REQUEST_BYTES,
    detail_of,
    make_rest_event,
    message_of_size,
    post_padded_publish,
)

pytestmark = pytest.mark.rest


# Each size-limit request carries several MiB, so each is sent once per module
# and its response shared by the tests that assert on it.


@pytest.fixture(scope="module")
def over_limit_response():
    """Response to a valid batch padded to one byte over the limit."""
    return post_padded_publish(
        "/api/v1beta/events/batch",
        "events",
        REST_MAX_REQUEST_BYTES + 1,
        retry_on_reset=True,
    )


@pytest.fixture(scope="module")
def chunked_over_limit_response():
    """Response to the same over-limit batch sent chunked, without a length."""
    return post_padded_publish(
        "/api/v1beta/events/batch",
        "events",
        REST_MAX_REQUEST_BYTES + 1,
        chunked=True,
        retry_on_reset=True,
    )


class TestBatchPublishEvents:
    def test_batch_publish_single_event_returns_200(self, http_client):
        """
        POST /api/v1beta/events/batch with a single event must return HTTP 200.
        """
        response = http_client.post(
            "/api/v1beta/events/batch",
            json={"events": [make_rest_event()]},
        )
        assert response.status_code == 200, (
            f"Expected HTTP 200 for a batch of one event, "
            f"but got {response.status_code}. Body: {response.text}"
        )

    def test_batch_publish_multiple_events_returns_200(self, http_client):
        """
        POST /api/v1beta/events/batch with multiple events must return HTTP 200.
        """
        events = [make_rest_event() for _ in range(5)]
        response = http_client.post(
            "/api/v1beta/events/batch",
            json={"events": events},
        )
        assert response.status_code == 200, (
            f"Expected HTTP 200 for a batch of {len(events)} events, "
            f"but got {response.status_code}. Body: {response.text}"
        )

    def test_batch_response_results_count_matches_input(self, http_client):
        """
        The results array in the response must contain exactly as many entries
        as the input events list.
        """
        n = 3
        response = http_client.post(
            "/api/v1beta/events/batch",
            json={"events": [make_rest_event() for _ in range(n)]},
        )
        assert response.status_code == 200
        results = response.json().get("results", [])
        assert len(results) == n, (
            f"Expected {n} results for a batch of {n} events, "
            f"but got {len(results)}. Body: {response.text}"
        )

    def test_batch_all_results_have_success_true(self, http_client):
        """
        All PublishingResult entries in a successful batch must have
        success == true.
        """
        events = [make_rest_event() for _ in range(3)]
        response = http_client.post(
            "/api/v1beta/events/batch",
            json={"events": events},
        )
        assert response.status_code == 200
        for i, result in enumerate(response.json().get("results", [])):
            assert result.get("success") is True, (
                f"Expected results[{i}].success == true, " f"but got: {result}"
            )

    def test_batch_empty_events_list_returns_400(self, http_client):
        """
        POST /api/v1beta/events/batch with an empty events array must return
        HTTP 400.  An empty list is explicitly rejected — it is not a validation
        error (422) but a bad-request semantic error.
        """
        response = http_client.post(
            "/api/v1beta/events/batch",
            json={"events": []},
        )
        assert response.status_code == 400, (
            f"Expected HTTP 400 for empty events list, "
            f"but got {response.status_code}. Body: {response.text}"
        )

    def test_batch_missing_events_field_returns_422(self, http_client):
        """
        POST /api/v1beta/events/batch without the events field must return
        HTTP 422 (Pydantic required-field validation).
        """
        response = http_client.post("/api/v1beta/events/batch", json={})
        assert response.status_code == 422, (
            f"Expected HTTP 422 for missing events field, "
            f"but got {response.status_code}. Body: {response.text}"
        )

    def test_batch_invalid_event_in_list_returns_422(self, http_client):
        """
        POST /api/v1beta/events/batch where one event has an invalid field
        (missing occurred_at) must return HTTP 422.
        """
        bad_event = make_rest_event()
        del bad_event["occurred_at"]
        response = http_client.post(
            "/api/v1beta/events/batch",
            json={"events": [bad_event]},
        )
        assert response.status_code == 422, (
            f"Expected HTTP 422 for an event with missing occurred_at, "
            f"but got {response.status_code}. Body: {response.text}"
        )

    def test_batch_events_exceeding_max_returns_422(self, http_client):
        """
        POST /api/v1beta/events/batch with more than 1000 events must return
        HTTP 422.  The events list has a max_length of 1000.
        """
        events = [make_rest_event() for _ in range(1001)]
        response = http_client.post(
            "/api/v1beta/events/batch",
            json={"events": events},
        )
        assert response.status_code == 422, (
            f"Expected HTTP 422 for events list exceeding 1000 items, "
            f"but got {response.status_code}. Body: {response.text}"
        )

    def test_batch_with_oversize_message_returns_422(self, http_client):
        """
        A batch where one event's message encodes to more than 65536 JSON bytes
        must return HTTP 422 for the whole batch.
        """
        oversize = make_rest_event()
        oversize["message"] = message_of_size(MAX_EVENT_MESSAGE_BYTES + 1)
        response = http_client.post(
            "/api/v1beta/events/batch",
            json={"events": [make_rest_event(), oversize, make_rest_event()]},
        )
        assert response.status_code == 422, (
            f"Expected HTTP 422 for a batch with an oversize message, "
            f"but got {response.status_code}. Body: {response.text[:500]}"
        )

    def test_batch_with_event_type_with_spaces_returns_422(self, http_client):
        """
        A batch where one event's event_type contains spaces, which violates
        the pattern ^[a-zA-Z0-9._-]+$, must return HTTP 422 for the whole
        batch.
        """
        invalid = make_rest_event()
        invalid["event_type"] = "invalid event type"
        response = http_client.post(
            "/api/v1beta/events/batch",
            json={"events": [make_rest_event(), invalid]},
        )
        assert response.status_code == 422, (
            f"Expected HTTP 422 for a batch with an event_type with spaces, "
            f"but got {response.status_code}. Body: {response.text[:500]}"
        )

    def test_batch_invalid_json_returns_422(self, http_client):
        """
        POST /api/v1beta/events/batch with a non-JSON body must return HTTP 422.
        """
        response = http_client.post(
            "/api/v1beta/events/batch",
            content="not json",
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422, (
            f"Expected HTTP 422 for invalid JSON body, "
            f"but got {response.status_code}. Body: {response.text}"
        )

    def test_batch_body_over_limit_returns_413(self, over_limit_response):
        """
        A batch request body one byte over the service's REST request-body
        limit, sent with a Content-Length, must return HTTP 413.
        """
        assert over_limit_response.status_code == 413, (
            f"Expected HTTP 413 for a {REST_MAX_REQUEST_BYTES + 1}-byte body "
            f"(limit {REST_MAX_REQUEST_BYTES} bytes) sent with a Content-Length, "
            f"but got {over_limit_response.status_code}. "
            f"Body: {over_limit_response.text[:500]}"
        )

    def test_batch_body_over_limit_returns_json_detail(self, over_limit_response):
        """
        The refusal of an over-limit batch body sent with a Content-Length must
        be a JSON object whose detail is a non-empty string.
        """
        detail = detail_of(over_limit_response)
        assert isinstance(detail, str) and detail, (
            f"Expected a JSON body with a non-empty string detail for a "
            f"{REST_MAX_REQUEST_BYTES + 1}-byte body (limit "
            f"{REST_MAX_REQUEST_BYTES} bytes) sent with a Content-Length, "
            f"but got HTTP {over_limit_response.status_code}. "
            f"Body: {over_limit_response.text[:500]}"
        )

    def test_batch_body_over_limit_returns_json_media_type(self, over_limit_response):
        """
        The refusal of an over-limit batch body sent with a Content-Length must
        declare the application/json media type; parameters such as charset
        are ignored.
        """
        content_type = over_limit_response.headers.get("content-type", "")
        media_type = content_type.split(";")[0].strip().lower()
        assert media_type == "application/json", (
            f"Expected Content-Type application/json for the refusal of a "
            f"{REST_MAX_REQUEST_BYTES + 1}-byte body (limit "
            f"{REST_MAX_REQUEST_BYTES} bytes) sent with a Content-Length, "
            f"but got {content_type!r} with HTTP "
            f"{over_limit_response.status_code}."
        )

    def test_batch_chunked_body_over_limit_returns_413(
        self, chunked_over_limit_response
    ):
        """
        A batch request body one byte over the limit, sent chunked with no
        Content-Length, must return HTTP 413: the limit applies to the bytes
        received, not only to a declared length.
        """
        assert chunked_over_limit_response.status_code == 413, (
            f"Expected HTTP 413 for a {REST_MAX_REQUEST_BYTES + 1}-byte body "
            f"(limit {REST_MAX_REQUEST_BYTES} bytes) sent chunked, "
            f"but got {chunked_over_limit_response.status_code}. "
            f"Body: {chunked_over_limit_response.text[:500]}"
        )

    def test_batch_chunked_body_over_limit_returns_json_detail(
        self, chunked_over_limit_response
    ):
        """
        The refusal of an over-limit batch body sent chunked must be a JSON
        object whose detail is a non-empty string.
        """
        detail = detail_of(chunked_over_limit_response)
        assert isinstance(detail, str) and detail, (
            f"Expected a JSON body with a non-empty string detail for a "
            f"{REST_MAX_REQUEST_BYTES + 1}-byte body (limit "
            f"{REST_MAX_REQUEST_BYTES} bytes) sent chunked, "
            f"but got HTTP {chunked_over_limit_response.status_code}. "
            f"Body: {chunked_over_limit_response.text[:500]}"
        )

    def test_batch_chunked_body_over_limit_returns_json_media_type(
        self, chunked_over_limit_response
    ):
        """
        The refusal of an over-limit batch body sent chunked must declare the
        application/json media type; parameters such as charset are ignored.
        """
        content_type = chunked_over_limit_response.headers.get("content-type", "")
        media_type = content_type.split(";")[0].strip().lower()
        assert media_type == "application/json", (
            f"Expected Content-Type application/json for the refusal of a "
            f"{REST_MAX_REQUEST_BYTES + 1}-byte body (limit "
            f"{REST_MAX_REQUEST_BYTES} bytes) sent chunked, "
            f"but got {content_type!r} with HTTP "
            f"{chunked_over_limit_response.status_code}."
        )

    def test_batch_body_at_limit_returns_200(self):
        """
        A batch request body of exactly the service's REST request-body limit
        must be published: the limit is inclusive.
        """
        response = post_padded_publish(
            "/api/v1beta/events/batch", "events", REST_MAX_REQUEST_BYTES
        )
        assert response.status_code == 200, (
            f"Expected HTTP 200 for a body of exactly the "
            f"{REST_MAX_REQUEST_BYTES}-byte limit, "
            f"but got {response.status_code}. Body: {response.text[:500]}"
        )

    @pytest.mark.skipif(not AUTH_REQUIRED, reason="AUTH_REQUIRED not set")
    def test_batch_without_auth_returns_401(self, rest_base_url):
        """
        POST /api/v1beta/events/batch without an Authorization header must
        return HTTP 401 when the service has authentication enabled.
        """
        import httpx

        response = httpx.post(
            f"{rest_base_url}/api/v1beta/events/batch",
            json={"events": [make_rest_event()]},
        )
        assert response.status_code == 401, (
            f"Expected HTTP 401 when no Authorization header is sent, "
            f"but got {response.status_code}. Body: {response.text}"
        )
