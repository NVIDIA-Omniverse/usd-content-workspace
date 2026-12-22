# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
import pytest_asyncio

from notification_common.scaler.metrics_client import (
    MetricsClient,
    ChannelPoolMetrics,
)


@pytest.fixture
def metrics_client():
    return MetricsClient()


@pytest_asyncio.fixture
async def cleanup_client(metrics_client):
    yield
    await metrics_client.close()


@pytest.fixture
def scrape_session(mocker):
    """
    Answer the metrics scrape from a mock session.

    Returns a callable taking the response ``status`` and JSON ``body``, or an
    ``error`` that entering the request raises instead. It patches
    ``aiohttp.ClientSession`` to build the mock session, and returns that
    patched constructor; the session is its ``return_value``.
    """

    def _answer(status=200, body=None, error=None):
        if error is not None:
            enter = AsyncMock(side_effect=error)
        else:
            response = AsyncMock()
            response.status = status
            response.json = AsyncMock(return_value=body)
            enter = AsyncMock(return_value=response)
        session = MagicMock()
        session.get = MagicMock(return_value=AsyncMock(__aenter__=enter))
        return mocker.patch.object(aiohttp, "ClientSession", return_value=session)

    return _answer


@pytest.mark.asyncio
class TestGetPodMetrics:
    async def test_returns_metrics_on_success(
        self, metrics_client, scrape_session, cleanup_client
    ):
        scrape_session(
            body={
                "utilization_percent": 75,
                "channels_in_use": 75,
                "channels_total": 100,
            }
        )

        result = await metrics_client.get_pod_metrics("pod-1", "10.0.0.1")

        assert result == ChannelPoolMetrics(
            pod_name="pod-1",
            pod_ip="10.0.0.1",
            utilization_percent=75,
            channels_in_use=75,
            channels_total=100,
        )

    async def test_returns_none_on_non_200_response(
        self, metrics_client, scrape_session, cleanup_client
    ):
        scrape_session(status=500)

        result = await metrics_client.get_pod_metrics("pod-1", "10.0.0.1")

        assert result is None

    async def test_returns_none_on_connection_error(
        self, metrics_client, scrape_session, cleanup_client
    ):
        scrape_session(error=aiohttp.ClientError("Connection refused"))

        result = await metrics_client.get_pod_metrics("pod-1", "10.0.0.1")

        assert result is None

    async def test_handles_missing_fields_in_response(
        self, metrics_client, scrape_session, cleanup_client
    ):
        scrape_session(body={})

        result = await metrics_client.get_pod_metrics("pod-1", "10.0.0.1")

        assert result == ChannelPoolMetrics(
            pod_name="pod-1",
            pod_ip="10.0.0.1",
            utilization_percent=0,
            channels_in_use=0,
            channels_total=0,
        )

    async def test_sends_no_headers_while_serving(
        self, metrics_client, scrape_session, cleanup_client, omniverse_call_context
    ):
        # The metrics scrape is not an Omniverse call: no forwarded header and
        # no trace context, even inside a request with a span.
        client_session = scrape_session(body={})

        with omniverse_call_context():
            await metrics_client.get_pod_metrics("pod-1", "10.0.0.1")

        assert (
            "headers" in client_session.call_args.kwargs,
            client_session.return_value.get.call_args.kwargs,
        ) == (False, {})


@pytest.mark.asyncio
class TestClose:
    async def test_closes_session(self, metrics_client, mocker):
        mock_session = MagicMock()
        mock_session.closed = False
        mock_session.close = AsyncMock()
        metrics_client._session = mock_session

        await metrics_client.close()

        mock_session.close.assert_called_once()
        assert metrics_client._session is None
