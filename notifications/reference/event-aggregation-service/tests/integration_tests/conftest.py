# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from notification_common.auth import principal_id
from notification_common.rabbitmq.publisher import (
    SuccessfulPublishingResult,
    FailedPublishingResult,
)

from app.lib.rabbitmq import publishing_client
from app.rest.rest_server import rest_server

from nvidia.omniverse.notifications.publisher.v1beta.event_publisher_pb2 import (
    Event,
)

# Values in the fields of a published event, and in its caller's identity, that
# no log line may carry. No access record may carry the message or principal
# sentinel either; the resource sentinel may appear in one, but only as
# `request.params.resource_id`. The modules that check this drive the four
# publish entry points through `rig` with the sentinel events below, and
# resolve the caller to the principal sentinel with `sentinel_principal`.
MESSAGE_SENTINEL = "message-sentinel-q9v"
RESOURCE_SENTINEL = "resource-sentinel-q9v"
PRINCIPAL_SENTINEL = "principal-sentinel-q9v"


def entry_point_params(entry_points: dict) -> list:
    """Return one pytest param per entry point, its id the entry point's name."""
    return [pytest.param(entry, id=name) for name, entry in entry_points.items()]


@pytest.fixture
def mock_principal():
    return "test_principal"


@pytest.fixture
def mock_auth_token():
    return "test_auth_token"


@pytest.fixture()
def metadata(mock_auth_token):
    return [("authorization", f"Bearer {mock_auth_token}")]


@pytest.fixture
def client():
    """Return a FastAPI test client."""
    return TestClient(rest_server)


@pytest.fixture
def post_raw_body(client):
    """Return a poster for a raw request body at a given path."""

    def _post(path, body, headers=None):
        return client.post(
            path,
            content=body,
            headers={"Content-Type": "application/json", **(headers or {})},
        )

    return _post


@pytest.fixture
def auth_headers(mock_auth_token):
    """Return authorization headers."""
    return {"Authorization": f"Bearer {mock_auth_token}"}


@pytest.fixture
def sample_event():
    """Return a sample event for testing."""
    return {
        "event_type": "test.event",
        "message": {"key": "value"},
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "resource": {"resource_id": "test/resource"},
    }


@pytest.fixture
def successful_result(mocked_omni_event):
    """Return a successful publishing result."""
    return SuccessfulPublishingResult(event=mocked_omni_event)


@pytest.fixture
def failed_result(mocked_omni_event):
    """Return a failed publishing result with a test failure reason."""
    return FailedPublishingResult(event=mocked_omni_event, reason="Test failure")


@pytest.fixture(autouse=True)
def setup_auth(mocker, mock_principal):
    mocker.patch.object(principal_id, "principal_id", return_value=mock_principal)
    mocker.patch.object(publishing_client, "raise_if_cant_publish")


@pytest.fixture
def sentinel_principal(mocker, setup_auth):
    """Resolve every request's caller to the principal sentinel.

    It depends on `setup_auth`, so its patch is applied after, and replaces,
    that fixture's principal.
    """
    mocker.patch.object(principal_id, "principal_id", return_value=PRINCIPAL_SENTINEL)


@pytest.fixture
def sentinel_rest_event(sample_event):
    """Return a factory for a REST event of a type, carrying the sentinels."""

    def _build(event_type: str) -> dict:
        return {
            **sample_event,
            "event_type": event_type,
            "message": {"note": MESSAGE_SENTINEL},
            "resource": {"resource_id": RESOURCE_SENTINEL},
        }

    return _build


@pytest.fixture
def sentinel_grpc_event(mocked_event):
    """Return a factory for a gRPC event of a type, carrying the sentinels."""

    def _build(event_type: str) -> Event:
        event = Event()
        event.CopyFrom(mocked_event)
        event.event_type = event_type
        event.resource.resource_id = RESOURCE_SENTINEL
        event.message.Clear()
        event.message.update({"note": MESSAGE_SENTINEL})
        return event

    return _build


@pytest.fixture
def rig(
    client,
    auth_headers,
    event_aggregation_stub,
    metadata,
    sentinel_rest_event,
    sentinel_grpc_event,
):
    """Everything an entry-point driver needs, for either transport.

    `rest_event` and `grpc_event` build a sentinel event of a given type.
    """
    return SimpleNamespace(
        client=client,
        headers=auth_headers,
        stub=event_aggregation_stub,
        metadata=metadata,
        rest_event=sentinel_rest_event,
        grpc_event=sentinel_grpc_event,
    )
