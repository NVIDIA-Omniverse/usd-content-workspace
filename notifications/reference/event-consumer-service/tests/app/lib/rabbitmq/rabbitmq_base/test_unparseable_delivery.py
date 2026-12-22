# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
import codecs
import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, AsyncMock

import pytest
import pytest_asyncio

from app.lib.queue_names import redact_queue_name
from app.lib.rabbitmq import rabbitmq_base
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.app.lib.rabbitmq.rabbitmq_base.samples import (
    AUTHORIZED_BODY,
    MARKER_MESSAGE,
    UNPARSEABLE_BODY,
    MockAckableMessage,
)
from tests.fixtures.consumer_liveness import (
    CONSUMER_LOSS_TIMEOUT_S,
    PUMP_CONSUMER_TAG,
    expect_cleanup,
)
from tests.fixtures.dead_channel import channel_invalid_state
from tests.fixtures.reconnect_token import NON_DURABLE_QUEUE_NAME, RECONNECT_TOKEN
from tests.fixtures.broker_returns import returns_of

#: A substring each unparseable delivery body below carries where its shape
#: allows one, so a body that leaks into a log record is found by name.
_BODY_MARKER = "b0dy-marker-do-not-log"

#: The marker for the JSON-number body, which can hold only digits.
_BODY_MARKER_DIGITS = "31415926535"

#: Deeper than the interpreter's recursion limit, so the JSON parser raises
#: ``RecursionError`` before it reaches the end of the body.
_NESTING_PAST_THE_RECURSION_LIMIT = 100_000

#: More digits than the interpreter's default integer string limit (4300), so
#: the JSON parser raises a plain ``ValueError``.
_DIGITS_PAST_THE_INT_LIMIT = 5_000

#: The UTF-8 byte-order mark. One at the front of a body is stripped before the
#: parse, so it neither makes nor saves an unparseable body.
_BOM = codecs.BOM_UTF8

#: A durable queue name, which ``redact_queue_name`` passes through unchanged.
_DURABLE_QUEUE_NAME = "event-queue:unparseable-body-queue-id"

_UNPARSEABLE_BODY_LINE = (
    "Dropped a delivery whose body is not a UTF-8 JSON object: "
    "queue={queue} body_bytes={body_bytes} error={error}"
)


def _unparseable_case(body, error, marker):
    return SimpleNamespace(body=body, error=error, marker=marker)


#: Delivery bodies that are not a UTF-8 JSON object, each with the exception
#: class name the WARNING reports for it and the marker it carries (None for
#: ``null``, which has no room for one). The lone surrogate is a JSON ``\u``
#: escape, spelled in raw bytes as the six characters a publisher would send.
_UNPARSEABLE_CASES = [
    pytest.param(
        _unparseable_case(
            b"\xff" + _BODY_MARKER.encode(), "UnicodeDecodeError", _BODY_MARKER
        ),
        id="not_utf8",
    ),
    pytest.param(
        _unparseable_case(_BODY_MARKER.encode(), "JSONDecodeError", _BODY_MARKER),
        id="not_json",
    ),
    pytest.param(
        _unparseable_case(
            json.dumps([_BODY_MARKER]).encode(), "TypeError", _BODY_MARKER
        ),
        id="array",
    ),
    pytest.param(
        _unparseable_case(json.dumps(_BODY_MARKER).encode(), "TypeError", _BODY_MARKER),
        id="string",
    ),
    pytest.param(
        _unparseable_case(
            _BODY_MARKER_DIGITS.encode(), "TypeError", _BODY_MARKER_DIGITS
        ),
        id="number",
    ),
    pytest.param(_unparseable_case(b"null", "TypeError", None), id="null"),
    pytest.param(
        _unparseable_case(
            b"[" * _NESTING_PAST_THE_RECURSION_LIMIT + _BODY_MARKER.encode(),
            "RecursionError",
            _BODY_MARKER,
        ),
        id="too_deep",
    ),
    pytest.param(
        _unparseable_case(
            rb'{"event_type": "x", "message": {"k": "\ud800'
            + _BODY_MARKER.encode()
            + b'"}}',
            "UnicodeEncodeError",
            _BODY_MARKER,
        ),
        id="lone_surrogate",
    ),
    pytest.param(
        _unparseable_case(
            b'{"'
            + _BODY_MARKER.encode()
            + b'": '
            + b"1" * _DIGITS_PAST_THE_INT_LIMIT
            + b"}",
            "ValueError",
            _BODY_MARKER,
        ),
        id="integer_past_the_digit_limit",
    ),
    pytest.param(
        _unparseable_case(
            _BOM + json.dumps([_BODY_MARKER]).encode(), "TypeError", _BODY_MARKER
        ),
        id="bom_then_array",
    ),
]

#: The cases whose body carries a marker a leak can be searched for.
_MARKED_UNPARSEABLE_CASES = [
    param for param in _UNPARSEABLE_CASES if param.values[0].marker is not None
]


def _queue_named(name):
    queue = MagicMock()
    queue.name = name
    return queue


def _warnings_from_the_module(records):
    """
    The records at WARNING or above written under the logger name the module
    under test writes with.
    """
    return [
        (record.levelno, record.getMessage())
        for record in records
        if record.name == rabbitmq_base.logger.name
        and record.levelno >= logging.WARNING
    ]


@pytest.fixture
def drop_unparseable_delivery(stubbed_broker_helpers, caplog):
    """
    Hand ``_parse_and_authorize`` one delivery with a chosen body, capturing
    every log record at every level.

    The authorization check allows everything and ``on_denied`` is a mock,
    so a test can assert that neither was reached.

    :returns: A coroutine function taking the body and, optionally, the
        queue name, and returning what the call did.
    """

    async def _drop(body, queue_name=_DURABLE_QUEUE_NAME):
        message = MockAckableMessage(body, delivery_tag=1)
        authz_check = AsyncMock(return_value=True)
        on_denied = MagicMock()
        with (
            caplog.at_level(logging.DEBUG),
            caplog.at_level(logging.DEBUG, logger=rabbitmq_base.logger.name),
        ):
            result = await RabbitMQBase._parse_and_authorize(
                message,
                authz_check,
                PUMP_CONSUMER_TAG,
                _queue_named(queue_name),
                asyncio.Queue(),
                on_denied=on_denied,
            )
        return SimpleNamespace(
            message=message,
            result=result,
            authz_check=authz_check,
            on_denied=on_denied,
            records=list(caplog.records),
            text=caplog.text,
        )

    return _drop


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _UNPARSEABLE_CASES)
class TestParseAndAuthorizeOnAnUnparseableBody:
    """
    A delivery whose body is not a UTF-8 JSON object is skip-acked by the
    parse guard and the stream goes on: it is settled once, never requeued
    or dead-lettered, never handed to the authorization check, and logged
    once by queue, size and error class.
    """

    @pytest_asyncio.fixture
    async def dropped(self, drop_unparseable_delivery, case):
        return await drop_unparseable_delivery(case.body)

    async def test_returns_no_record(self, dropped):
        assert dropped.result is None

    async def test_acks_the_delivery_once(self, dropped):
        dropped.message.ack.assert_awaited_once_with()

    async def test_does_not_hand_the_delivery_back(self, dropped):
        assert returns_of(dropped.message) == 0

    async def test_does_not_cancel_the_consumer(self, dropped):
        RabbitMQBase._cancel_queue_consumer.assert_not_awaited()

    async def test_does_not_drain_the_prefetched_deliveries(self, dropped):
        RabbitMQBase._nack_prefetched_messages.assert_not_awaited()

    async def test_does_not_run_the_authorization_check(self, dropped):
        dropped.authz_check.assert_not_awaited()

    async def test_does_not_report_a_refusal(self, dropped):
        dropped.on_denied.assert_not_called()

    async def test_logs_one_warning_naming_the_queue_size_and_error_class(
        self, dropped, case
    ):
        expected = _UNPARSEABLE_BODY_LINE.format(
            queue=redact_queue_name(_DURABLE_QUEUE_NAME),
            body_bytes=len(case.body),
            error=case.error,
        )

        assert _warnings_from_the_module(dropped.records) == [
            (logging.WARNING, expected)
        ]


#: A JSON object behind a leading byte-order mark.
_BOM_MESSAGE = {"event_type": "test.bom", "resource_id": "r"}
_BOM_BODY = _BOM + json.dumps(_BOM_MESSAGE).encode()


@pytest.mark.asyncio
class TestParseAndAuthorizeOnABodyWithALeadingByteOrderMark:
    """
    A JSON object behind one leading UTF-8 byte-order mark is an ordinary
    event: it is authorized and returned, not dropped as unparseable.
    """

    @pytest_asyncio.fixture
    async def parsed(self, stubbed_broker_helpers):
        message = MockAckableMessage(_BOM_BODY, delivery_tag=1)
        authz_check = AsyncMock(return_value=True)
        result = await RabbitMQBase._parse_and_authorize(
            message,
            authz_check,
            PUMP_CONSUMER_TAG,
            _queue_named(_DURABLE_QUEUE_NAME),
            asyncio.Queue(),
        )
        return SimpleNamespace(message=message, authz_check=authz_check, result=result)

    async def test_returns_the_event(self, parsed):
        assert parsed.result.message == _BOM_MESSAGE

    async def test_runs_the_authorization_check_on_the_object(self, parsed):
        parsed.authz_check.assert_awaited_once_with(_BOM_MESSAGE)

    async def test_does_not_ack_the_delivery(self, parsed):
        parsed.message.ack.assert_not_awaited()


@pytest.mark.asyncio
class TestParseAndAuthorizeLogHygieneOnAnUnparseableBody:
    """
    The WARNING for an unparseable body names the queue, never the body,
    and names a non-durable queue only in its redacted form: that name
    embeds the stream's reconnect token.
    """

    @pytest.mark.parametrize("case", _UNPARSEABLE_CASES)
    async def test_the_warning_carries_no_exception(
        self, drop_unparseable_delivery, case
    ):
        # The parse error's message, attributes and traceback frames can hold
        # the body, and a record carrying it would export them with the log.
        dropped = await drop_unparseable_delivery(case.body)

        assert [
            (
                record.exc_info,
                [arg for arg in record.args if isinstance(arg, BaseException)],
            )
            for record in dropped.records
            if record.name == rabbitmq_base.logger.name
            and record.levelno >= logging.WARNING
        ] == [(None, [])]

    @pytest.mark.parametrize("case", _MARKED_UNPARSEABLE_CASES)
    async def test_the_body_appears_in_no_log_record(
        self, drop_unparseable_delivery, case
    ):
        dropped = await drop_unparseable_delivery(case.body)

        assert case.marker not in dropped.text

    async def test_a_non_durable_queue_is_named_in_its_redacted_form(
        self, drop_unparseable_delivery
    ):
        dropped = await drop_unparseable_delivery(
            UNPARSEABLE_BODY, queue_name=NON_DURABLE_QUEUE_NAME
        )

        expected = _UNPARSEABLE_BODY_LINE.format(
            queue=redact_queue_name(NON_DURABLE_QUEUE_NAME),
            body_bytes=len(UNPARSEABLE_BODY),
            error="JSONDecodeError",
        )
        assert _warnings_from_the_module(dropped.records) == [
            (logging.WARNING, expected)
        ]

    async def test_the_reconnect_token_appears_in_no_log_record(
        self, drop_unparseable_delivery
    ):
        dropped = await drop_unparseable_delivery(
            UNPARSEABLE_BODY, queue_name=NON_DURABLE_QUEUE_NAME
        )

        assert RECONNECT_TOKEN not in dropped.text


@pytest.mark.asyncio
class TestParseAndAuthorizeOnAnUnparseableBodyWhoseAckFails:
    """
    The parse guard's skip-ack runs outside its ``except`` block, so an ack
    that fails escapes as itself, carrying nothing of the parse error: that
    error's message and attributes can quote the body, and a chained one
    would carry it into the traceback. No WARNING is written, because the
    delivery did not leave the queue, and the authorization-failure branch
    does not run.
    """

    @pytest_asyncio.fixture
    async def failed_ack(self, stubbed_broker_helpers, caplog):
        message = MockAckableMessage(UNPARSEABLE_BODY, delivery_tag=1)
        failure = channel_invalid_state()
        message.ack.side_effect = failure
        with caplog.at_level(logging.DEBUG, logger=rabbitmq_base.logger.name):
            with pytest.raises(type(failure)) as exc_info:
                await RabbitMQBase._parse_and_authorize(
                    message,
                    AsyncMock(return_value=True),
                    PUMP_CONSUMER_TAG,
                    _queue_named(_DURABLE_QUEUE_NAME),
                    asyncio.Queue(),
                )
        return SimpleNamespace(
            message=message,
            failure=failure,
            escaped=exc_info.value,
            records=list(caplog.records),
        )

    async def test_the_ack_error_escapes_as_itself(self, failed_ack):
        assert failed_ack.escaped is failed_ack.failure

    async def test_the_ack_error_has_no_context(self, failed_ack):
        assert failed_ack.escaped.__context__ is None

    async def test_the_ack_error_has_no_cause(self, failed_ack):
        assert failed_ack.escaped.__cause__ is None

    async def test_no_warning_is_logged(self, failed_ack):
        assert _warnings_from_the_module(failed_ack.records) == []

    async def test_does_not_hand_the_delivery_back(self, failed_ack):
        assert returns_of(failed_ack.message) == 0

    async def test_does_not_cancel_the_consumer(self, failed_ack):
        RabbitMQBase._cancel_queue_consumer.assert_not_awaited()

    async def test_does_not_drain_the_prefetched_deliveries(self, failed_ack):
        RabbitMQBase._nack_prefetched_messages.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "make_error",
    [
        lambda: ValueError("the authorization check failed"),
        lambda: RecursionError("the authorization check failed"),
    ],
    ids=["value_error", "recursion_error"],
)
class TestParseAndAuthorizeOnAnAuthorizationErrorOfAParseErrorClass:
    """
    The parse guard covers only the parse. An authorization check that
    raises a class the parse guard catches still takes the
    authorization-failure branch: the delivery and the prefetched ones go
    back on the queue, the consumer is cancelled, and the error is re-raised
    as itself rather than skip-acked away as an unparseable body.
    """

    @pytest_asyncio.fixture
    async def authorization_error(self, stubbed_broker_helpers, make_error):
        message = MockAckableMessage(AUTHORIZED_BODY, delivery_tag=1)
        error = make_error()
        with pytest.raises(type(error)) as exc_info:
            await RabbitMQBase._parse_and_authorize(
                message,
                AsyncMock(side_effect=error),
                PUMP_CONSUMER_TAG,
                _queue_named(_DURABLE_QUEUE_NAME),
                asyncio.Queue(),
            )
        return SimpleNamespace(message=message, error=error, escaped=exc_info.value)

    async def test_the_error_is_re_raised_as_itself(self, authorization_error):
        assert authorization_error.escaped is authorization_error.error

    async def test_nacks_the_delivery_with_requeue(self, authorization_error):
        authorization_error.message.nack.assert_awaited_once_with(requeue=True)

    async def test_does_not_ack_the_delivery(self, authorization_error):
        authorization_error.message.ack.assert_not_awaited()

    async def test_cancels_the_consumer(self, authorization_error):
        RabbitMQBase._cancel_queue_consumer.assert_awaited_once()

    async def test_drains_the_prefetched_deliveries(self, authorization_error):
        RabbitMQBase._nack_prefetched_messages.assert_awaited_once()


@pytest_asyncio.fixture
async def stream_past_an_unparseable_body(
    pump_boundary,
    cancellable_queue,
    quiet_liveness_poll,
    no_server_acks,
    background_tasks,
):
    """
    Run a stream over an unparseable delivery followed by a JSON-object one.

    The stream is closed once it yields, and the cleanup task is awaited
    before the result is returned. ``no_server_acks`` keeps the delayed-ack
    loop from acking the yielded delivery, so the cleanup still owes it a
    return.

    :returns: A coroutine function taking a callable that builds the loop
        over a queue, and optionally one read once the record is yielded,
        before the stream is closed.
    """

    async def _run(make_loop, observe=None):
        unparseable = MockAckableMessage(UNPARSEABLE_BODY, delivery_tag=1)
        follower = MockAckableMessage(
            json.dumps(MARKER_MESSAGE).encode(), delivery_tag=2
        )
        for message in (unparseable, follower):
            pump_boundary.put_nowait(message)
        generator = make_loop(cancellable_queue)

        try:
            record = await asyncio.wait_for(
                anext(generator), timeout=CONSUMER_LOSS_TIMEOUT_S
            )
            observed = observe() if observe is not None else None
        finally:
            await generator.aclose()
        await expect_cleanup(background_tasks)

        return SimpleNamespace(
            record=record,
            observed=observed,
            unparseable=unparseable,
            follower=follower,
        )

    return _run


@pytest.mark.asyncio
class TestConsumeLoopPastAnUnparseableBody:
    """Both durable loops skip an unparseable delivery and go on."""

    async def test_yields_the_delivery_that_follows_it(
        self, stream_past_an_unparseable_body, consume_loop, authz_true
    ):
        stream = await stream_past_an_unparseable_body(
            lambda queue: consume_loop(queue, authz_true)
        )

        assert stream.record.message == MARKER_MESSAGE

    async def test_acks_the_unparseable_delivery_once(
        self, stream_past_an_unparseable_body, consume_loop, authz_true
    ):
        stream = await stream_past_an_unparseable_body(
            lambda queue: consume_loop(queue, authz_true)
        )

        stream.unparseable.ack.assert_awaited_once_with()


@pytest.mark.asyncio
class TestConsumeWithClientAcksPastAnUnparseableBody:
    async def test_tracks_only_the_yielded_delivery(
        self, stream_past_an_unparseable_body, authz_true
    ):
        ack_tracker = AckTracker()

        stream = await stream_past_an_unparseable_body(
            lambda queue: RabbitMQBase._consume_with_client_acks(
                queue, authz_true, ack_tracker
            ),
            observe=lambda: ack_tracker.in_flight_count,
        )

        assert stream.observed == 1


@pytest.mark.asyncio
class TestConsumeWithDelayedAcksPastAnUnparseableBody:
    @pytest_asyncio.fixture
    async def stream(self, stream_past_an_unparseable_body, authz_true):
        return await stream_past_an_unparseable_body(
            lambda queue: RabbitMQBase._consume_with_delayed_acks(queue, authz_true)
        )

    async def test_cleanup_requeues_the_yielded_delivery_as_failed(self, stream):
        stream.follower.reject.assert_awaited_once_with(requeue=True)

    async def test_cleanup_does_not_hand_back_the_unparseable_delivery(self, stream):
        assert returns_of(stream.unparseable) == 0
