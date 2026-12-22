# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Root conftest for the Event Aggregation Service conformance tests.

Configuration is driven entirely by environment variables so the same test
container can be aimed at any running service instance:

  CONFORMANCE_GRPC_ENDPOINT   - host:port for gRPC (default: localhost:50051)
  CONFORMANCE_REST_ENDPOINT   - base URL for REST (default: http://localhost:8001)
  CONFORMANCE_AUTH_TOKEN      - Bearer token to include (default: empty = no auth header)
  CONFORMANCE_AUTH_REQUIRED   - set to "true" to run auth-error tests
                                (requires the service to have auth enabled)
  CONFORMANCE_REQUEST_TIMEOUT - seconds for HTTP requests (default: 30.0)
  CONFORMANCE_REST_MAX_REQUEST_BYTES
                              - the REST request-body limit the service under
                                test is configured with, in bytes (default:
                                4194304, the reference service's default).
                                Must be a positive integer, which may be
                                written in exponent notation (4.194304e+06);
                                any other value fails collection.
"""

import json
import os
import time
from collections.abc import Iterator

import grpc
import httpx
import pytest
from google.protobuf.struct_pb2 import Struct
from google.protobuf.timestamp_pb2 import Timestamp
from nvidia.omniverse.notifications.publisher.v1beta import (
    event_publisher_pb2,
    event_publisher_pb2_grpc,
)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

GRPC_ENDPOINT: str = os.environ.get("CONFORMANCE_GRPC_ENDPOINT", "localhost:50051")
REST_ENDPOINT: str = os.environ.get(
    "CONFORMANCE_REST_ENDPOINT", "http://localhost:8001"
)
AUTH_TOKEN: str = os.environ.get("CONFORMANCE_AUTH_TOKEN", "")
AUTH_REQUIRED: bool = (
    os.environ.get("CONFORMANCE_AUTH_REQUIRED", "false").lower() == "true"
)
REQUEST_TIMEOUT: float = float(os.environ.get("CONFORMANCE_REQUEST_TIMEOUT", "30.0"))


def _positive_int_from_env(name: str, default: int) -> int:
    """Return the positive integer in environment variable ``name``.

    Returns ``default`` when the variable is unset. A whole number written in
    floating-point or exponent notation (``4194304.0``, ``4.194304e+06``) is
    accepted, because the conformance Helm chart renders a large number from
    its values that way. Raises ``pytest.UsageError`` naming the variable and
    its value when the value is not a positive whole number (a fraction, a
    non-number, zero or a negative number), so a misconfigured run fails at
    collection rather than testing a wrong limit.
    """
    raw = os.environ.get(name)
    if raw is None:
        return default
    value = 0
    try:
        value = int(raw)
    except ValueError:
        try:
            number = float(raw)
        except ValueError:
            pass
        else:
            if number.is_integer():
                value = int(number)
    if value <= 0:
        raise pytest.UsageError(f"{name} must be a positive integer, got {raw!r}")
    return value


# The REST request-body limit of the service under test, in bytes. The
# default is the reference service's default (OMNI_EVENTS_REST_MAX_REQUEST_BYTES).
REST_MAX_REQUEST_BYTES: int = _positive_int_from_env(
    "CONFORMANCE_REST_MAX_REQUEST_BYTES", 4194304
)


# Request limits the service documents (see the reimplementor guide): the
# batch size, the per-event string lengths, and the message size.
MAX_BATCH_EVENTS = 1000
MAX_EVENT_TYPE_LENGTH = 256
MAX_RESOURCE_ID_LENGTH = 2048
MAX_EVENT_MESSAGE_BYTES = 65536


def message_of_size(size: int) -> dict:
    """Return a message whose JSON encoding is exactly ``size`` bytes.

    Measured as the service measures it (Python ``json.dumps`` defaults); the
    padding is ASCII, so the encoding is the same on REST and gRPC.
    """
    return {"k": "x" * (size - len(json.dumps({"k": ""})))}


# ---------------------------------------------------------------------------
# gRPC fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def grpc_channel():
    """Insecure gRPC channel to the service under test."""
    channel = grpc.insecure_channel(GRPC_ENDPOINT)
    yield channel
    channel.close()


@pytest.fixture(scope="session")
def publisher_stub(grpc_channel):
    """gRPC stub for EventPublishingService."""
    return event_publisher_pb2_grpc.EventPublishingServiceStub(grpc_channel)


@pytest.fixture(scope="session")
def grpc_metadata():
    """gRPC call metadata (auth header when a token is configured)."""
    if AUTH_TOKEN:
        return [("authorization", f"Bearer {AUTH_TOKEN}")]
    return []


@pytest.fixture(scope="session")
def pb2():
    """Protobuf message classes for the Event Publisher API."""
    return event_publisher_pb2


# ---------------------------------------------------------------------------
# REST fixtures
# ---------------------------------------------------------------------------


def _rest_client() -> httpx.Client:
    """Return a new httpx Client for the service's REST API.

    It carries the base URL, the timeout and, when a token is configured, the
    ``Authorization`` header.
    """
    headers = {}
    if AUTH_TOKEN:
        headers["Authorization"] = f"Bearer {AUTH_TOKEN}"
    return httpx.Client(
        base_url=REST_ENDPOINT,
        headers=headers,
        timeout=REQUEST_TIMEOUT,
    )


@pytest.fixture(scope="session")
def http_client():
    """httpx Client for REST requests."""
    with _rest_client() as client:
        yield client


@pytest.fixture(scope="session")
def rest_base_url():
    return REST_ENDPOINT


# ---------------------------------------------------------------------------
# gRPC helpers
# ---------------------------------------------------------------------------


def make_timestamp() -> Timestamp:
    """Return a Timestamp for the current time (seconds > 0)."""
    return Timestamp(seconds=int(time.time()))


def make_event_proto(pb2_module, *, with_resource: bool = True):
    """
    Build a minimal valid Event proto suitable for PublishEvent tests.

    All three required fields (event_type, message, occurred_at) are set.
    """
    msg = Struct()
    msg.update({"conformance": "test", "index": 1})

    event = pb2_module.Event(
        event_type="conformance.test.event",
        occurred_at=make_timestamp(),
        message=msg,
    )
    if with_resource:
        event.resource.CopyFrom(
            pb2_module.EventResource(resource_id="conformance/test/resource/")
        )
    return event


# ---------------------------------------------------------------------------
# REST helpers
# ---------------------------------------------------------------------------


def make_rest_event(*, with_resource: bool = True) -> dict:
    """Return a minimal valid REST event payload dict."""
    from datetime import datetime, timezone

    occurred_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    event: dict = {
        "event_type": "conformance.test.event",
        "message": {"conformance": "test"},
        "occurred_at": occurred_at,
    }
    if with_resource:
        event["resource"] = {"resource_id": "conformance/test/resource/"}
    return event


# Attempts at a request that is expected to be refused for its size; see
# post_padded_publish.
RESET_RETRY_ATTEMPTS = 3

# The size of each piece of a chunked request body.
_CHUNK_BYTES = 65536


def padded_publish_body(envelope_key: str, size: int) -> bytes:
    """Return a valid publish request body of exactly ``size`` bytes.

    ``envelope_key`` selects the shape: ``"event"`` for a single-event request,
    ``"events"`` for a batch of one. The body is the JSON request followed by
    ASCII spaces up to ``size``. Padding with whitespace rather than inside the
    event keeps every field within its own limits at any size, so the service
    can refuse the body only for its size, never as an invalid request.
    """
    if envelope_key == "events":
        payload: dict = {"events": [make_rest_event()]}
    elif envelope_key == "event":
        payload = {"event": make_rest_event()}
    else:
        raise ValueError(
            f"envelope_key must be 'event' or 'events', got {envelope_key!r}"
        )
    body = json.dumps(payload).encode()
    if size < len(body):
        raise ValueError(f"size {size} is smaller than the {len(body)}-byte request")
    return body + b" " * (size - len(body))


def _chunks(body: bytes) -> Iterator[bytes]:
    """Yield ``body`` in pieces, so httpx sends it chunked, without a length."""
    for start in range(0, len(body), _CHUNK_BYTES):
        yield body[start : start + _CHUNK_BYTES]


def post_padded_publish(
    path: str,
    envelope_key: str,
    size: int,
    *,
    chunked: bool = False,
    retry_on_reset: bool = False,
) -> httpx.Response:
    """POST a ``size``-byte publish request to ``path`` and return the response.

    The body comes from ``padded_publish_body(envelope_key, size)``. It is sent
    with a declared ``Content-Length`` or, when ``chunked`` is true, with chunked
    transfer encoding and no length. The request carries the configured
    ``Authorization`` header, and each attempt uses a new client, so no
    connection is shared with the session client or with an earlier attempt.

    A service may close the connection as soon as it has sent a refusal, while
    unread body bytes are still arriving. RFC 9112 section 9.6 notes that the
    resulting TCP reset can erase a response the client has not yet read. With
    ``retry_on_reset`` true, the request is therefore sent again, immediately,
    when the connection fails before any response arrives (``httpx.NetworkError``
    or ``httpx.RemoteProtocolError``), up to ``RESET_RETRY_ATTEMPTS`` attempts in
    all; the test fails, naming the route, the size and the last error, when
    every attempt ends that way. A timeout is never retried, and any response is
    returned as it is, for the caller to assert on. Without ``retry_on_reset``,
    a single attempt is made and its errors propagate.
    """
    body = padded_publish_body(envelope_key, size)
    attempts = RESET_RETRY_ATTEMPTS if retry_on_reset else 1
    last_error: Exception | None = None
    for _ in range(attempts):
        with _rest_client() as client:
            request = client.build_request(
                "POST",
                path,
                content=_chunks(body) if chunked else body,
                headers={"Content-Type": "application/json"},
            )
            try:
                response = client.send(request, stream=True)
            except (httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                if not retry_on_reset:
                    raise
                last_error = exc
                continue
            try:
                response.read()
            finally:
                response.close()
            return response
    framing = "chunked" if chunked else "with a declared Content-Length"
    pytest.fail(
        f"POST {path} of a {size}-byte body sent {framing} got no response in "
        f"{attempts} attempts; the connection failed each time. "
        f"Last error: {last_error!r}"
    )


def detail_of(response: httpx.Response) -> object:
    """Return the ``detail`` member of a JSON-object body, or None if there is none.

    None stands for a body that is not JSON, a JSON body that is not an object,
    and an object with no ``detail``, so a caller asserts on one value.
    """
    try:
        body = response.json()
    except ValueError:
        return None
    return body.get("detail") if isinstance(body, dict) else None


def expect_invalid_argument(call, *, what: str, field: str) -> None:
    """Assert that ``call()`` fails with INVALID_ARGUMENT naming ``field``.

    ``what`` describes the request for the failure messages.
    """
    try:
        call()
    except grpc.RpcError as exc:
        assert exc.code() == grpc.StatusCode.INVALID_ARGUMENT, (
            f"Expected INVALID_ARGUMENT for {what}, "
            f"but got {exc.code().name}. Details: {exc.details()}"
        )
        assert field in (exc.details() or ""), (
            f"Expected error details for {what} to name '{field}', "
            f"but got: '{exc.details()}'"
        )
    else:
        pytest.fail(
            f"Expected a gRPC error (INVALID_ARGUMENT) for {what}, "
            f"but the call succeeded."
        )
