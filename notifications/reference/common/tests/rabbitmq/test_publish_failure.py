# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio

import aiormq
import pytest
import pytest_asyncio
from aiormq import spec
from aiormq.exceptions import (
    AMQPConnectionError,
    ChannelInvalidStateError,
    ConnectionClosed,
    DeliveryError,
    InvalidFrameError,
)
from pamqp.exceptions import AMQPInternalError

from notification_common.rabbitmq.publish_failure import (
    failure_detail,
    failure_reason,
)

#: The fixed details, spelled out here rather than imported, so that a change
#: to any of them fails a test: a publish result carries them to API clients.
NOT_ACCEPTED = "the broker did not accept the event"
CHANNEL_CLOSED = "the channel was closed"
CONNECTION_CLOSED = "the connection was closed"
PROTOCOL_ERROR = "an AMQP protocol error occurred"
CONNECTION_FAILED = "the connection to the broker failed"


@pytest_asyncio.fixture
async def connection_reset_error():
    """
    Return what aiormq's frame reader raises when the broker resets the
    connection, which puts the repr of the socket error into the text.
    """
    reader = asyncio.StreamReader()
    reader.set_exception(ConnectionResetError(104, "Connection reset by peer"))
    with pytest.raises(AMQPConnectionError) as raised:
        await aiormq.connection.FrameReceiver(reader).get_frame()
    return raised.value


@pytest.fixture
def raised(request):
    """Return the error that the fixture named by this fixture's param returns."""
    return request.getfixturevalue(request.param)


class TestFailureDetail:
    class TestWhenTheBrokerDoesNotAcceptTheEvent:
        @pytest.mark.parametrize(
            "frame", [spec.Basic.Nack(), spec.Basic.Reject()], ids=["nack", "reject"]
        )
        def test_is_the_not_accepted_message(self, frame):
            assert failure_detail(DeliveryError(None, frame)) == NOT_ACCEPTED

        def test_another_confirm_frame_is_not_the_not_accepted_message(self):
            error = DeliveryError(None, spec.Basic.Return())

            assert failure_detail(error) == PROTOCOL_ERROR

    class TestWhenTheChannelIsClosed:
        @pytest.mark.parametrize(
            "raised",
            ["exchange_publish_closed_error", "channel_lock_closed_error"],
            indirect=True,
            ids=["aio-pika-exchange-publish", "aiormq-channel-lock"],
        )
        def test_the_library_error_gets_the_closed_channel_message(self, raised):
            assert failure_detail(raised) == CHANNEL_CLOSED

        def test_a_text_without_a_repr_is_kept(self):
            error = ChannelInvalidStateError("Channel was not opened")

            assert failure_detail(error) == (
                "ChannelInvalidStateError - Channel was not opened"
            )

    class TestWhenTheConnectionIsClosed:
        @pytest.mark.asyncio
        async def test_aiormq_connection_channel_gets_the_closed_connection_message(
            self, connection_closed_error
        ):
            assert failure_detail(connection_closed_error) == CONNECTION_CLOSED

        def test_a_text_without_a_repr_is_kept(self):
            error = RuntimeError("Connection was not opened")

            assert failure_detail(error) == "RuntimeError - Connection was not opened"

    class TestOnAProtocolError:
        @pytest.mark.parametrize(
            "error",
            [
                InvalidFrameError(spec.Exchange.Declare()),
                AMQPInternalError("Connection.Tune", spec.Connection.OpenOk()),
            ],
            ids=["invalid-frame", "internal-error-with-a-frame"],
        )
        def test_an_error_carrying_a_frame_is_the_protocol_error_message(self, error):
            assert failure_detail(error) == PROTOCOL_ERROR

        def test_an_error_carrying_no_frame_is_kept(self):
            error = AMQPInternalError("No frame length", None)

            assert failure_detail(error) == (
                "AMQPInternalError - ('No frame length', None)"
            )

    class TestWhenTheConnectionToTheBrokerFails:
        @pytest.mark.parametrize(
            "raised",
            ["connect_failed_error", "connection_reset_error"],
            indirect=True,
            ids=["refused-connect", "reset-connection"],
        )
        def test_the_library_error_gets_the_connection_failed_message(self, raised):
            assert failure_detail(raised) == CONNECTION_FAILED

        def test_an_error_without_a_text_gets_the_connection_failed_message(self):
            assert failure_detail(AMQPConnectionError()) == CONNECTION_FAILED

        def test_a_connection_closed_by_the_broker_keeps_its_text(self):
            error = ConnectionClosed(320, "CONNECTION_FORCED - shutdown")

            assert failure_detail(error) == (
                "ConnectionClosed - [Errno 320] CONNECTION_FORCED - shutdown"
            )

    def test_any_other_error_is_its_class_name_and_text(self):
        assert failure_detail(ValueError("x")) == "ValueError - x"


class TestFailureReason:
    def test_prefixes_the_class_name_and_text(self):
        assert failure_reason(ValueError("x")) == (
            "Failed to publish event: ValueError - x"
        )

    def test_prefixes_a_fixed_message(self):
        error = DeliveryError(None, spec.Basic.Nack())

        assert failure_reason(error) == f"Failed to publish event: {NOT_ACCEPTED}"
