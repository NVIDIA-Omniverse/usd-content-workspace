# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The reconnect token stays out of ConsumeNonDurableEvents' span attributes and
logs, on its first request and on every filter update after it.
"""

import logging

import aio_pika
import pytest
from unittest.mock import MagicMock

from app.lib.queue_names import redact_reconnect_token
from app.lib.rabbitmq import NonDurableQueueConsumer
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeNonDurableEventsRequest,
)
from tests.app.grpc.event_consumer_servicer.rpcs import (
    SECRET_RECONNECT_TOKEN,
    drive_consume_non_durable_events,
    non_durable_events,
    proto_filter_group,
)


def _install_reconnecting_stream(mocker, token):
    """
    Arrange a non-durable stream reconnecting with ``token``.

    A REAL ``NonDurableQueueConsumer`` carrying that token as its queue_id,
    so ``queue_ref`` and the broker name are derived the way production
    derives them rather than being handed to the servicer pre-redacted.
    """
    queue = MagicMock(spec=aio_pika.abc.AbstractQueue)
    queue.name = f"event-queue:{token}:nd"
    consumer = NonDurableQueueConsumer(queue, token, None)
    # The channel through mocker, so its teardown puts the constructor's
    # None back. ``cleanup_channel`` is mocked below, so nothing else ever
    # clears it, and a consumer left holding one would, once the garbage
    # collector freed it while a later test's loop ran, release it from
    # ``__del__`` through that test's patched ``return_channel``.
    mocker.patch.object(consumer, "channel", MagicMock())

    mocker.patch.object(
        consumer, "consume", side_effect=lambda: non_durable_events(None)
    )
    mocker.patch.object(consumer, "update_queue")
    mocker.patch.object(consumer, "cleanup_channel")
    mocker.patch.object(NonDurableQueueConsumer, "get_instance", return_value=consumer)
    return consumer


class TestConsumeNonDurableEventsSecretHygiene:
    """
    The reconnect token never becomes observability data.

    Token hygiene: the token is not a credential -- presenting it requires a
    valid bearer token and every delivered event is authorized per principal
    by the permissions policy. It is the queue's identifier, so an
    *authorized* principal that obtains it could attach to the same stream
    and take a share of its events; it is kept out of telemetry as defense
    in depth. A copy in a log line, a span attribute, or a metric attribute
    spreads it to log aggregation, trace storage, the metrics backend, and
    everyone with read access to any of them.
    """

    @pytest.mark.asyncio
    async def test_the_span_carries_the_redacted_queue_reference(
        self, servicer, mock_context, mocker, patched_span_attributes
    ):
        _install_reconnecting_stream(mocker, SECRET_RECONNECT_TOKEN)

        await drive_consume_non_durable_events(
            servicer, mock_context, SECRET_RECONNECT_TOKEN
        )

        assert patched_span_attributes.call_args.kwargs[
            "queue_ref"
        ] == redact_reconnect_token(SECRET_RECONNECT_TOKEN)

    @pytest.mark.asyncio
    async def test_the_span_does_not_carry_the_token(
        self, servicer, mock_context, mocker, patched_span_attributes
    ):
        _install_reconnecting_stream(mocker, SECRET_RECONNECT_TOKEN)

        await drive_consume_non_durable_events(
            servicer, mock_context, SECRET_RECONNECT_TOKEN
        )

        assert SECRET_RECONNECT_TOKEN not in str(patched_span_attributes.call_args)

    @pytest.mark.asyncio
    async def test_the_span_carries_no_queue_id_attribute(
        self, servicer, mock_context, mocker, patched_span_attributes
    ):
        # The durable streams keep ``queue_id`` with the real id; this one
        # must not, or a dashboard joining on that key pulls tokens into
        # view alongside ordinary queue ids.
        _install_reconnecting_stream(mocker, SECRET_RECONNECT_TOKEN)

        await drive_consume_non_durable_events(
            servicer, mock_context, SECRET_RECONNECT_TOKEN
        )

        assert "queue_id" not in patched_span_attributes.call_args.kwargs

    @pytest.mark.asyncio
    async def test_the_stream_logs_something_to_inspect(
        self, servicer, mock_context, mocker, caplog
    ):
        # Guards the guard below: an empty capture would make it vacuous.
        _install_reconnecting_stream(mocker, SECRET_RECONNECT_TOKEN)

        with caplog.at_level(logging.DEBUG):
            await drive_consume_non_durable_events(
                servicer, mock_context, SECRET_RECONNECT_TOKEN
            )

        assert caplog.records != []

    @pytest.mark.asyncio
    async def test_no_log_record_names_the_token(
        self, servicer, mock_context, mocker, caplog
    ):
        _install_reconnecting_stream(mocker, SECRET_RECONNECT_TOKEN)

        with caplog.at_level(logging.DEBUG):
            await drive_consume_non_durable_events(
                servicer, mock_context, SECRET_RECONNECT_TOKEN
            )

        # ``record.__dict__`` covers the rendered message, the interpolation
        # args, and anything passed through ``extra`` -- all three reach the
        # log aggregator.
        leaked = [
            record
            for record in caplog.records
            if SECRET_RECONNECT_TOKEN in str(record.__dict__)
        ]
        assert leaked == []

    @pytest.mark.asyncio
    async def test_the_log_line_names_the_redacted_queue_reference(
        self, servicer, mock_context, mocker, caplog
    ):
        # Redaction that dropped the reference entirely would be safe and
        # useless: an operator has to be able to follow one stream through
        # the logs, which is what the stable reference is for.
        _install_reconnecting_stream(mocker, SECRET_RECONNECT_TOKEN)

        with caplog.at_level(logging.INFO):
            await drive_consume_non_durable_events(
                servicer, mock_context, SECRET_RECONNECT_TOKEN
            )

        expected = f"queue_ref={redact_reconnect_token(SECRET_RECONNECT_TOKEN)}"
        assert any(expected in record.getMessage() for record in caplog.records)

    @pytest.mark.asyncio
    async def test_a_fresh_connect_logs_no_queue_reference(
        self, servicer, mock_context, mocker, caplog
    ):
        # There is no queue to refer to on a fresh connect; the stream's
        # first response is where the client is given its reference.
        _install_reconnecting_stream(mocker, "")

        with caplog.at_level(logging.INFO):
            await drive_consume_non_durable_events(servicer, mock_context)

        assert not any("queue_ref=" in record.getMessage() for record in caplog.records)


#: The prefix of the line ``_listen_for_filter_updates`` writes for each
#: request after the first. Named so the assertions below can tell it from
#: the first-request line, which a different code path emits.
_FILTER_UPDATE_LOG_PREFIX = "Received consume non-durable request for filter update:"


async def _reconnecting_filter_update_requests(token):
    """
    A reconnecting client that opens a stream and then changes its filters.

    EVERY request on this stream repeats the reconnect_token -- that is the
    property the second ``describe_non_durable_request`` call site exists
    for. The second request CHANGES the filters, so the rebind is really
    issued and the acknowledgement line is written too; both lines are
    covered by the whole-stream assertions below.
    """
    yield ConsumeNonDurableEventsRequest(
        filter_groups=[proto_filter_group("e1")],
        reconnect_token=token,
    )
    yield ConsumeNonDurableEventsRequest(
        filter_groups=[proto_filter_group("e2")],
        previous_filter_groups=[proto_filter_group("e1")],
        reconnect_token=token,
    )


class TestFilterUpdateLoggingSecretHygiene:
    """
    The token is repeated on every message of the stream, and so is the
    redaction.

    Token hygiene: the token is the queue's identifier, kept out of
    telemetry as defense in depth.

    ``_get_non_durable_consumer`` summarises the FIRST request; a long-
    lived stream's remaining requests go through
    ``_listen_for_filter_updates``, which has its own call to
    ``describe_non_durable_request``. That second site is the one a client
    can make fire arbitrarily often -- one line per filter change, for the
    life of the stream -- so a summary missed there writes the token down
    repeatedly rather than once, and the tests above, which drive a
    one-request stream, would not see it.
    """

    @staticmethod
    async def _drive(servicer, context, token):
        return [
            r
            async for r in servicer.ConsumeNonDurableEvents(
                _reconnecting_filter_update_requests(token), context
            )
        ]

    @pytest.fixture
    def filter_update_records(self, servicer, mock_context, mocker, caplog):
        async def _run():
            _install_reconnecting_stream(mocker, SECRET_RECONNECT_TOKEN)

            with caplog.at_level(logging.DEBUG):
                await self._drive(servicer, mock_context, SECRET_RECONNECT_TOKEN)
            return caplog.records

        return _run

    @pytest.mark.asyncio
    async def test_the_filter_update_line_is_emitted(self, filter_update_records):
        # Guards every assertion below: a stream that never reached the
        # second request would make them all vacuous.
        records = await filter_update_records()

        assert [
            r for r in records if r.getMessage().startswith(_FILTER_UPDATE_LOG_PREFIX)
        ] != []

    @pytest.mark.asyncio
    async def test_no_record_on_the_whole_stream_names_the_token(
        self, filter_update_records
    ):
        # ``record.__dict__`` covers the rendered message, the
        # interpolation args, and anything passed through ``extra`` -- all
        # three reach the log aggregator.
        records = await filter_update_records()

        leaked = [r for r in records if SECRET_RECONNECT_TOKEN in str(r.__dict__)]
        assert leaked == []

    @pytest.mark.asyncio
    async def test_the_filter_update_line_names_the_redacted_reference(
        self, filter_update_records
    ):
        # Redaction that dropped the reference would be safe and useless:
        # a filter change has to be attributable to the stream that made
        # it.
        records = await filter_update_records()
        expected = f"queue_ref={redact_reconnect_token(SECRET_RECONNECT_TOKEN)}"

        assert any(
            expected in r.getMessage()
            for r in records
            if r.getMessage().startswith(_FILTER_UPDATE_LOG_PREFIX)
        )

    @pytest.mark.asyncio
    async def test_the_filter_update_line_does_not_render_the_request(
        self, filter_update_records
    ):
        # The failure mode being guarded against: interpolating the
        # request itself renders protobuf text format, which prints every
        # populated field including the token. The summary's shape is what
        # tells the two apart.
        records = await filter_update_records()

        assert all(
            "reconnect_token" not in r.getMessage()
            for r in records
            if r.getMessage().startswith(_FILTER_UPDATE_LOG_PREFIX)
        )
