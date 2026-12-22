# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock

import pytest
import pytest_asyncio
from notification_common.storage.event_types import STORAGE_CREATED

from app.config import settings as _settings_module
from app.lib.permissions import permissions
from app.lib.rabbitmq import rabbitmq_base
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.app.lib.rabbitmq.rabbitmq_base.samples import (
    AUTHORIZED_BODY,
    FAILING_BODY,
    MARKER_MESSAGE,
    REFUSED_BODY,
    REFUSED_EVENT_TYPE,
    SENTINEL_FOLDER,
    SENTINEL_NAME,
    MockAckableMessage,
    refusal_skip_ack_fails,
    texts,
)
from tests.fixtures.consumer_liveness import (
    CONSUMER_LOSS_TIMEOUT_S,
    IDLE_POLL_NEVER_FIRES_SECONDS,
    PUMP_CONSUMER_TAG,
)
from tests.fixtures.dead_channel import channel_invalid_state, unrelated_runtime_error

# Captured at import time, before the autouse ``before_each`` fixture in
# ``tests/conftest.py`` replaces it. Calling it runs the REAL non-durable
# per-event decision.
_REAL_CAN_CONSUME_NON_DURABLE_QUEUE_EVENT = (
    permissions.can_consume_non_durable_queue_event
)


@pytest.mark.asyncio
class TestParseAndAuthorize:
    """
    The authorization-failure branch guards only the authorization check.
    A parse guard runs ahead of it and skip-acks a body that is not a UTF-8
    JSON object; that guard is pinned in
    ``TestParseAndAuthorizeOnAnUnparseableBody`` in
    ``test_unparseable_delivery.py``.

    A failed skip-ack is not an authorization failure: it escapes as
    itself, without the branch's nack, cancel and drain, and the calling
    loop decides what it means. A guard that also covered the skip-ack
    would, on a dead channel, run a nack that fails the same way, and the
    error escaping would be the nack's rather than the ack's.
    """

    @staticmethod
    async def _parse(message, authz_check):
        return await RabbitMQBase._parse_and_authorize(
            message, authz_check, PUMP_CONSUMER_TAG, MagicMock(), asyncio.Queue()
        )

    @staticmethod
    async def _parse_with_a_failing_skip_ack(failure):
        message = MockAckableMessage(FAILING_BODY, delivery_tag=1)
        authz_check = refusal_skip_ack_fails(message, failure)
        with pytest.raises(type(failure)) as exc_info:
            await TestParseAndAuthorize._parse(message, authz_check)
        return message, exc_info.value

    @pytest.mark.parametrize(
        "make_failure",
        [channel_invalid_state, unrelated_runtime_error],
        ids=["dead_channel", "runtime_error"],
    )
    async def test_a_failed_skip_ack_escapes_as_itself(
        self, stubbed_broker_helpers, make_failure
    ):
        # Not a discriminator on its own: a guard that also covered the
        # skip-ack would re-raise the ack's error too, given a mocked nack
        # that succeeds. The three assertions below are what tell the
        # narrowed guard from a wider one.
        failure = make_failure()

        _message, escaped = await self._parse_with_a_failing_skip_ack(failure)

        assert escaped is failure

    async def test_a_failed_skip_ack_does_not_nack_the_delivery(
        self, stubbed_broker_helpers
    ):
        message, _escaped = await self._parse_with_a_failing_skip_ack(
            channel_invalid_state()
        )

        message.nack.assert_not_awaited()

    async def test_a_failed_skip_ack_does_not_cancel_the_consumer(
        self, stubbed_broker_helpers
    ):
        await self._parse_with_a_failing_skip_ack(channel_invalid_state())

        RabbitMQBase._cancel_queue_consumer.assert_not_awaited()

    async def test_a_failed_skip_ack_does_not_drain_the_prefetched_deliveries(
        self, stubbed_broker_helpers
    ):
        await self._parse_with_a_failing_skip_ack(channel_invalid_state())

        RabbitMQBase._nack_prefetched_messages.assert_not_awaited()

    async def test_an_unauthorized_delivery_is_skipped(self, stubbed_broker_helpers):
        # The control arm for the skip-ack cases: a skip-ack that succeeds
        # returns no record.
        message = MockAckableMessage(FAILING_BODY, delivery_tag=1)

        result = await self._parse(message, refusal_skip_ack_fails(message, None))

        assert result is None

    @staticmethod
    async def _parse_with_an_authorization_exception():
        message = MockAckableMessage(FAILING_BODY, delivery_tag=1)
        authz_error = PermissionError("the authorization check failed")
        authz_check = AsyncMock(side_effect=authz_error)
        with pytest.raises(PermissionError) as exc_info:
            await TestParseAndAuthorize._parse(message, authz_check)
        return message, authz_error, exc_info.value

    async def test_an_authorization_exception_is_re_raised_as_itself(
        self, stubbed_broker_helpers
    ):
        _message, authz_error, escaped = (
            await self._parse_with_an_authorization_exception()
        )

        assert escaped is authz_error

    async def test_an_authorization_exception_nacks_the_delivery(
        self, stubbed_broker_helpers
    ):
        message, _authz_error, _escaped = (
            await self._parse_with_an_authorization_exception()
        )

        message.nack.assert_awaited_once_with(requeue=True)

    async def test_an_authorization_exception_cancels_the_consumer(
        self, stubbed_broker_helpers
    ):
        await self._parse_with_an_authorization_exception()

        RabbitMQBase._cancel_queue_consumer.assert_awaited_once()

    async def test_an_authorization_exception_drains_the_prefetched_deliveries(
        self, stubbed_broker_helpers
    ):
        await self._parse_with_an_authorization_exception()

        RabbitMQBase._nack_prefetched_messages.assert_awaited_once()


@pytest.mark.asyncio
class TestParseAndAuthorizeReportsRefusals:
    """
    ``on_denied`` is told about a refused event once its skip-ack has
    succeeded -- the moment the event has left the queue -- and at no other
    time. A refusal reported at the decision instead would be counted again
    on every redelivery of a delivery whose skip-ack failed.
    """

    @pytest.fixture
    def on_denied(self):
        return MagicMock()

    @staticmethod
    async def _parse(message, authz_check, on_denied):
        return await RabbitMQBase._parse_and_authorize(
            message,
            authz_check,
            PUMP_CONSUMER_TAG,
            MagicMock(),
            asyncio.Queue(),
            on_denied=on_denied,
        )

    async def test_a_refused_event_is_reported_with_its_event_type(
        self, stubbed_broker_helpers, on_denied
    ):
        message = MockAckableMessage(REFUSED_BODY, delivery_tag=1)

        await self._parse(message, AsyncMock(return_value=False), on_denied)

        on_denied.assert_called_once_with(REFUSED_EVENT_TYPE)

    async def test_a_refused_event_is_reported_after_its_skip_ack(
        self, stubbed_broker_helpers
    ):
        message = MockAckableMessage(REFUSED_BODY, delivery_tag=1)
        acked_when_reported = []

        def _on_denied(_event_type):
            acked_when_reported.append(message.ack.await_count == 1)

        await self._parse(message, AsyncMock(return_value=False), _on_denied)

        assert acked_when_reported == [True]

    async def test_a_refused_event_without_a_type_is_reported_as_none(
        self, stubbed_broker_helpers, on_denied
    ):
        message = MockAckableMessage(AUTHORIZED_BODY, delivery_tag=1)

        await self._parse(message, AsyncMock(return_value=False), on_denied)

        on_denied.assert_called_once_with(None)

    async def test_an_allowed_event_is_not_reported(
        self, stubbed_broker_helpers, on_denied
    ):
        message = MockAckableMessage(REFUSED_BODY, delivery_tag=1)

        await self._parse(message, AsyncMock(return_value=True), on_denied)

        on_denied.assert_not_called()

    async def test_a_refusal_whose_skip_ack_raises_is_not_reported(
        self, stubbed_broker_helpers, on_denied
    ):
        # The delivery stays on the queue, and its redelivery is decided and
        # reported afresh.
        message = MockAckableMessage(REFUSED_BODY, delivery_tag=1)
        message.ack.side_effect = channel_invalid_state()

        with pytest.raises(type(message.ack.side_effect)):
            await self._parse(message, AsyncMock(return_value=False), on_denied)

        on_denied.assert_not_called()

    async def test_an_authorization_exception_is_not_reported(
        self, stubbed_broker_helpers, on_denied
    ):
        message = MockAckableMessage(REFUSED_BODY, delivery_tag=1)
        authz_check = AsyncMock(side_effect=PermissionError("check failed"))

        with pytest.raises(PermissionError):
            await self._parse(message, authz_check, on_denied)

        on_denied.assert_not_called()

    async def test_a_refusal_with_no_callback_is_still_skipped(
        self, stubbed_broker_helpers
    ):
        message = MockAckableMessage(REFUSED_BODY, delivery_tag=1)

        result = await self._parse(message, AsyncMock(return_value=False), None)

        assert result is None


#: The storage events that name no resource address, as published: the type
#: as written and a spelling routing delivers to its bindings.
_UNADDRESSED_STORAGE_BODIES = [
    pytest.param(
        json.dumps({"event_type": event_type, "resource_id": "/a/scene.usd"}).encode(),
        id=event_type,
    )
    for event_type in (STORAGE_CREATED, STORAGE_CREATED.upper())
]


@pytest.mark.asyncio
class TestParseAndAuthorizeOnAStorageEventWithNoResourceAddress:
    """
    The real non-durable decision refuses a storage event that names no
    resource address rather than raising, so the delivery is skip-acked and
    the stream goes on. A raise would nack it with requeue and end the
    stream, and the reconnect would receive it and fail the same way.
    """

    @pytest_asyncio.fixture
    async def parsed(self, storage_gate_on, stubbed_broker_helpers, body):
        message = MockAckableMessage(body, delivery_tag=1)
        result = await RabbitMQBase._parse_and_authorize(
            message,
            _REAL_CAN_CONSUME_NON_DURABLE_QUEUE_EVENT,
            PUMP_CONSUMER_TAG,
            MagicMock(),
            asyncio.Queue(),
        )
        return SimpleNamespace(message=message, result=result)

    @pytest.mark.parametrize("body", _UNADDRESSED_STORAGE_BODIES)
    async def test_returns_no_record(self, parsed):
        assert parsed.result is None

    @pytest.mark.parametrize("body", _UNADDRESSED_STORAGE_BODIES)
    async def test_acks_the_delivery_once(self, parsed):
        parsed.message.ack.assert_awaited_once_with()

    @pytest.mark.parametrize("body", _UNADDRESSED_STORAGE_BODIES)
    async def test_does_not_nack_the_delivery(self, parsed):
        parsed.message.nack.assert_not_awaited()

    @pytest.mark.parametrize("body", _UNADDRESSED_STORAGE_BODIES)
    async def test_does_not_cancel_the_consumer(self, parsed):
        RabbitMQBase._cancel_queue_consumer.assert_not_awaited()

    @pytest.mark.parametrize("body", _UNADDRESSED_STORAGE_BODIES)
    async def test_does_not_drain_the_prefetched_deliveries(self, parsed):
        RabbitMQBase._nack_prefetched_messages.assert_not_awaited()


@pytest.mark.asyncio
class TestConsumeWithDelayedAcksPastAStorageEventWithNoResourceAddress:
    @pytest.fixture(autouse=True)
    def long_ack_delay(self, mocker):
        live = _settings_module.settings
        mocker.patch.object(live, "server_ack_delay_seconds", 999.0)
        mocker.patch.object(
            live, "consumer_liveness_poll_seconds", IDLE_POLL_NEVER_FIRES_SECONDS
        )

    @pytest.mark.parametrize("body", _UNADDRESSED_STORAGE_BODIES)
    async def test_yields_the_event_that_follows_it(
        self, pump_boundary, storage_gate_on, body
    ):
        pump_boundary.put_nowait(MockAckableMessage(body, delivery_tag=1))
        marker_body = json.dumps(MARKER_MESSAGE).encode()
        pump_boundary.put_nowait(MockAckableMessage(marker_body, delivery_tag=2))
        generator = RabbitMQBase._consume_with_delayed_acks(
            MagicMock(), _REAL_CAN_CONSUME_NON_DURABLE_QUEUE_EVENT
        )

        try:
            record = await asyncio.wait_for(
                anext(generator), timeout=CONSUMER_LOSS_TIMEOUT_S
            )
        finally:
            await generator.aclose()

        assert record.message == MARKER_MESSAGE


# --------------------------------------------------------------------------
# Binding keys and resource ids stay out of the log lines (b.ezn)
# --------------------------------------------------------------------------


#: A refused event whose resource id is a storage path with a user name in it.
_SENTINEL_REFUSED_BODY = json.dumps(
    {"event_type": REFUSED_EVENT_TYPE, "resource_id": f"{SENTINEL_FOLDER}f.usd"}
).encode()


@pytest.mark.asyncio
class TestParseAndAuthorizeSkipLog:
    """
    The line written when an event is refused names its type, not its
    resource id, which can be a storage path.
    """

    @pytest.fixture
    def skip_records(self, stubbed_broker_helpers, caplog):
        async def _run():
            message = MockAckableMessage(_SENTINEL_REFUSED_BODY, delivery_tag=1)
            with caplog.at_level(logging.DEBUG, logger=rabbitmq_base.logger.name):
                await RabbitMQBase._parse_and_authorize(
                    message,
                    AsyncMock(return_value=False),
                    PUMP_CONSUMER_TAG,
                    MagicMock(),
                    asyncio.Queue(),
                )
            return caplog.records

        return _run

    async def test_no_record_carries_the_resource_id(self, skip_records):
        records = await skip_records()

        assert SENTINEL_NAME not in texts(records)

    async def test_the_line_names_the_event_type(self, skip_records):
        records = await skip_records()

        assert (
            f"Event skipped due to authorization: event_type={REFUSED_EVENT_TYPE}"
            in [r.getMessage() for r in records]
        )
