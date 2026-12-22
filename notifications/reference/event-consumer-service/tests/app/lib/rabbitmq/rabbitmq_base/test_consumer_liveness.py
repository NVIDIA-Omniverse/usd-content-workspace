# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from app.config import settings as _settings_module
from app.lib.rabbitmq import consumer_liveness
from app.lib.rabbitmq.consumer_liveness import ConsumerCancelledError
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase
from tests.app.lib.rabbitmq.rabbitmq_base.samples import MockAckableMessage
from tests.fixtures.consumer_liveness import (
    CONSUMER_LOSS_TIMEOUT_S,
    IDLE_POLL_FIRES_IMMEDIATELY_SECONDS,
    LIVENESS_QUEUE_NAME,
    PUMP_CONSUMER_TAG,
    FakeConnection,
)

# ---------------------------------------------------------------------------
# Consumer-liveness detection (issue b.9gj)
#
# aio-pika surfaces no notification when the broker cancels our consumer or
# kills the channel it lives on, so the consume loops poll a liveness
# predicate off their idle path. The queue/channel doubles and the shared
# fixtures built on them live in ``tests/fixtures/consumer_liveness.py`` and
# ``tests/app/lib/rabbitmq/conftest.py``, because the DLQ browse loop's tests
# need them too.
# ---------------------------------------------------------------------------


class TestConnectionIsDown:
    """
    The predicate for "is the shared AMQP connection actually up right now".

    Every case builds a ``FakeConnection`` whose ``connected`` is a real
    ``asyncio.Event``. A ``MagicMock`` will not do: its auto-created
    ``connected.is_set()`` is truthy, so the predicate would read "up" on
    every one of these and the down cases would pass without ever consulting
    the flag that moves.
    """

    @pytest.fixture
    def connection(self, mocker):
        def _install(**kwargs):
            handle = None if kwargs.pop("absent", False) else FakeConnection(**kwargs)
            mocker.patch.object(RabbitMQBase.connector, "_connection", handle)
            return handle

        return _install

    def test_a_connection_that_never_opened_is_down(self, connection):
        # Before the first connect -- and after a teardown -- the connector
        # holds no handle at all.
        connection(absent=True)

        assert RabbitMQBase._connection_is_down() is True

    def test_a_closed_connection_is_down(self, connection):
        # The signal for a connection that is down for good: an explicit local
        # close, which is the only thing that resolves ``is_closed``.
        connection(is_closed=True)

        assert RabbitMQBase._connection_is_down() is True

    def test_a_disconnected_connection_is_down(self, connection):
        # THE case the original ``is_closed``-only predicate missed. A
        # broker-side drop leaves a RobustConnection reading is_closed=False
        # while it is plainly not connected (verified against the pinned
        # aio-pika); ``connected`` is the flag aio-pika actually clears on
        # every disconnect and re-sets once a reconnect succeeds.
        connection(is_closed=False, connected=False)

        assert RabbitMQBase._connection_is_down() is True

    def test_a_live_connection_is_not_down(self, connection):
        # The control, with ``connected`` genuinely SET -- otherwise the three
        # cases above would hold for a predicate that simply always said
        # "down".
        connection()

        assert RabbitMQBase._connection_is_down() is False

    def test_a_reconnected_connection_is_not_down(self, connection):
        # ``RobustConnection.reconnecting`` is deliberately not consulted: it
        # is the reconnect lock, and aio-pika holds it for a further
        # ``reconnect_interval`` AFTER a successful reconnect. Reading it would
        # declare a connection that is already back up to be down, and end
        # every stream on the pod for it.
        connection(reconnecting=True)

        assert RabbitMQBase._connection_is_down() is False


class TestLivenessPollTimeout:
    """
    The jittered deadline for one idle liveness wait.

    Every stream on the pod shares one AMQP connection, so a connection-level
    event leaves them all idle from the same instant; without jitter their
    next polls land together as one synchronized burst against the broker.
    The band is UPWARD-ONLY -- ``[poll, poll * 1.15)`` -- so that the spread
    survives at the setting's own 1.0-second floor. A downward half would have
    to be clamped there (the setting refuses sub-second polling), and the clamp
    would swallow it whole, leaving the tightest deployments with jitter that
    is inert at exactly the value they chose. Stretching up instead keeps the
    full spread everywhere and needs no clamp: the result is never below
    ``poll``, which the setting already bounds at 1.0.
    """

    # Enough draws that a band edge would have to be missed ~200 times over to
    # slip through, while still costing nothing: the helper does no I/O.
    _SAMPLES = 200

    @pytest.fixture
    def poll_seconds(self, mocker):
        def _set(value):
            mocker.patch.object(
                _settings_module.settings, "consumer_liveness_poll_seconds", value
            )

        return _set

    @pytest.fixture
    def uniform(self, mocker):
        """
        Pin ``random.uniform`` so the band edges can be hit exactly.

        Defaults to the no-jitter draw so a test that only inspects the CALL
        still gets a usable float back out of the helper.
        """
        return mocker.patch.object(
            consumer_liveness.random, "uniform", return_value=1.0
        )

    def test_no_sampled_deadline_falls_below_the_floor(self, poll_seconds):
        # The anti-spin property, asserted where it is tightest: the setting
        # refuses to poll sub-second for broker-timescale events, so at its own
        # minimum no draw may land under a second.
        poll_seconds(1.0)

        deadlines = [
            RabbitMQBase._liveness_poll_timeout() for _ in range(self._SAMPLES)
        ]

        assert min(deadlines) >= 1.0

    def test_every_sampled_deadline_stays_inside_the_jitter_band(self, poll_seconds):
        poll_seconds(15.0)

        deadlines = [
            RabbitMQBase._liveness_poll_timeout() for _ in range(self._SAMPLES)
        ]

        assert 15.0 <= min(deadlines) and max(deadlines) <= 17.25

    def test_the_default_window_is_not_flattened_to_a_single_deadline(
        self, poll_seconds
    ):
        # Non-vacuity for the band: an implementation that returned the
        # configured window unjittered would satisfy every "inside the band"
        # assertion above while destroying the spread the jitter exists for.
        poll_seconds(15.0)

        deadlines = {
            RabbitMQBase._liveness_poll_timeout() for _ in range(self._SAMPLES)
        }

        assert len(deadlines) > 1

    def test_the_band_stretches_upward_only(self, poll_seconds, uniform):
        poll_seconds(15.0)

        RabbitMQBase._liveness_poll_timeout()

        uniform.assert_called_once_with(1.0, 1.15)

    def test_the_full_spread_survives_at_the_floor(self, poll_seconds):
        # THE property the upward-only band buys, and the reason a symmetric
        # one was not kept. A symmetric band needs a 1.0-second clamp, and at
        # poll=1.0 that clamp swallows its whole downward half -- measured, the
        # deadlines collapsed to a 0.007 s spread here while still spreading
        # 0.55 s at poll=2.0, so the anti-stampede jitter went inert at exactly
        # the setting the tightest deployments would choose.
        poll_seconds(1.0)

        deadlines = [
            RabbitMQBase._liveness_poll_timeout() for _ in range(self._SAMPLES)
        ]

        assert max(deadlines) - min(deadlines) > 0.1

    def test_the_bottom_of_the_default_band_is_the_configured_window(
        self, poll_seconds, uniform
    ):
        # The band starts AT the configured window: the deadline is stretched,
        # never shortened, so detection latency is only ever bought, not sold.
        poll_seconds(15.0)
        uniform.return_value = 1.0

        assert RabbitMQBase._liveness_poll_timeout() == pytest.approx(15.0)

    def test_the_top_of_the_default_band_is_reachable(self, poll_seconds, uniform):
        poll_seconds(15.0)
        uniform.return_value = 1.15

        assert RabbitMQBase._liveness_poll_timeout() == pytest.approx(17.25)

    def test_the_bottom_of_the_band_at_the_floor_is_the_floor(
        self, poll_seconds, uniform
    ):
        # The floor holds without a clamp, which is what makes the clamp
        # removable: the lowest draw at poll=1.0 IS 1.0.
        poll_seconds(1.0)
        uniform.return_value = 1.0

        assert RabbitMQBase._liveness_poll_timeout() == pytest.approx(1.0)

    def test_the_top_of_the_band_at_the_floor_is_reachable(self, poll_seconds, uniform):
        # The floor is a starting point, not a pin: upward jitter still applies
        # there, which is the whole spread at the tightest setting.
        poll_seconds(1.0)
        uniform.return_value = 1.15

        assert RabbitMQBase._liveness_poll_timeout() == pytest.approx(1.15)


class TestChannelIncarnation:
    """
    The identity a consume loop pins at start so it can spot a reopen later.

    A ``RobustChannel`` the broker kills is reopened IN PLACE, reusing the same
    wrapper object, so nothing the wrapper exposes distinguishes "died and came
    back" from "never died". The underlay does: ``Channel._open`` builds a
    fresh one on every open. Reading it means reading a private attribute, so
    the answer is best-effort and must degrade to "unknown" rather than raise
    -- this runs at consume start for every stream, and a pinned-library change
    here must not fail streams that would otherwise work.
    """

    @pytest.mark.asyncio
    async def test_identifies_the_underlay_the_consumer_registry_lives_on(
        self, live_queue
    ):
        # Asserted against the PUBLIC accessor rather than restating the
        # private attribute name, so what is pinned is the invariant the
        # liveness check depends on: the incarnation it compares and the
        # registry it reads are one and the same object.
        underlay = await live_queue.channel.get_underlay_channel()

        assert RabbitMQBase._channel_incarnation(live_queue) is underlay

    def test_is_stable_while_the_channel_lives(self, live_queue):
        # Non-vacuity for every "different incarnation" case below: an identity
        # that churned on its own would read as a reopen on the first idle poll
        # of every healthy stream.
        first = RabbitMQBase._channel_incarnation(live_queue)

        assert RabbitMQBase._channel_incarnation(live_queue) is first

    def test_changes_when_the_channel_reopens(self, live_queue):
        # THE signal the whole fix rests on, and the only in-process trace an
        # in-place reopen leaves behind.
        before = RabbitMQBase._channel_incarnation(live_queue)

        live_queue.channel.reopen()

        assert RabbitMQBase._channel_incarnation(live_queue) is not before

    def test_is_unknown_when_the_queue_has_no_channel(self):
        # There is nothing to identify before a queue is bound to a channel,
        # and the read has to answer rather than raise.
        assert RabbitMQBase._channel_incarnation(SimpleNamespace()) is None

    def test_is_unknown_when_the_channel_has_no_underlay(self):
        # A channel that never opened -- or a pinned-library change that moved
        # the attribute -- must degrade the liveness check to its coarser
        # fallback instead of failing every stream at consume start.
        channel_without_underlay = SimpleNamespace(channel=SimpleNamespace())

        assert RabbitMQBase._channel_incarnation(channel_without_underlay) is None


@pytest.mark.asyncio
class TestNextMessage:
    """The idle-polling wrapper around ``messages_queue.get()``."""

    async def test_returns_a_queued_message(self, live_queue, mocker):
        liveness = mocker.patch.object(
            RabbitMQBase, "_raise_if_consumer_lost", new_callable=AsyncMock
        )
        messages_queue = asyncio.Queue()
        message = MockAckableMessage(b'{"a": "b"}', delivery_tag=1)
        messages_queue.put_nowait(message)

        result = await RabbitMQBase._next_message(
            messages_queue, live_queue, PUMP_CONSUMER_TAG
        )

        assert result is message
        liveness.assert_not_awaited()

    async def test_checks_liveness_when_the_queue_stays_idle(
        self, live_queue, fast_liveness_poll, mocker
    ):
        liveness = mocker.patch.object(
            RabbitMQBase,
            "_raise_if_consumer_lost",
            new_callable=AsyncMock,
            side_effect=ConsumerCancelledError(
                LIVENESS_QUEUE_NAME, channel_closed=False
            ),
        )

        with pytest.raises(ConsumerCancelledError):
            await RabbitMQBase._next_message(
                asyncio.Queue(), live_queue, PUMP_CONSUMER_TAG
            )

        liveness.assert_awaited_once_with(live_queue, PUMP_CONSUMER_TAG, None)

    async def test_hands_the_check_the_incarnation_the_consumer_started_on(
        self, live_queue, fast_liveness_poll, mocker
    ):
        # The liveness check cannot tell a reopened channel from one that never
        # closed unless the caller's captured incarnation reaches it, so this
        # hand-off is the whole fix's carrier. A sentinel rather than a real
        # incarnation, because what is asserted is that the value travels
        # unchanged, not what it means.
        started_incarnation = object()
        liveness = mocker.patch.object(
            RabbitMQBase,
            "_raise_if_consumer_lost",
            new_callable=AsyncMock,
            side_effect=ConsumerCancelledError(
                LIVENESS_QUEUE_NAME, channel_closed=True
            ),
        )

        with pytest.raises(ConsumerCancelledError):
            await RabbitMQBase._next_message(
                asyncio.Queue(), live_queue, PUMP_CONSUMER_TAG, started_incarnation
            )

        liveness.assert_awaited_once_with(
            live_queue, PUMP_CONSUMER_TAG, started_incarnation
        )

    async def test_keeps_waiting_when_the_consumer_is_still_alive(
        self, live_queue, fast_liveness_poll, mocker
    ):
        # A clean liveness check must not end the stream: a quiet queue is
        # the normal state of a healthy consumer.
        mocker.patch.object(
            RabbitMQBase, "_raise_if_consumer_lost", new_callable=AsyncMock
        )
        messages_queue = asyncio.Queue()
        message = MockAckableMessage(b'{"a": "b"}', delivery_tag=1)

        async def deliver_late():
            await asyncio.sleep(IDLE_POLL_FIRES_IMMEDIATELY_SECONDS * 3)
            messages_queue.put_nowait(message)

        deliver = asyncio.ensure_future(deliver_late())
        try:
            result = await RabbitMQBase._next_message(
                messages_queue, live_queue, PUMP_CONSUMER_TAG
            )
        finally:
            await deliver

        assert result is message

    @pytest_asyncio.fixture
    async def idle_poll_that_met_a_shutdown(
        self, live_queue, fast_liveness_poll, mocker
    ):
        """
        An idle wait whose deadline fires with the connector already closing.

        The queue stays empty throughout, so the fast path is genuinely
        bypassed and the poll deadline really does fire -- which is the only
        way to reach the shutdown branch, since a buffered delivery would
        short-circuit ahead of it.
        """
        liveness = mocker.patch.object(
            RabbitMQBase,
            "_raise_if_consumer_lost",
            new_callable=AsyncMock,
            side_effect=ConsumerCancelledError(
                LIVENESS_QUEUE_NAME, channel_closed=False
            ),
        )
        messages_queue = asyncio.Queue()
        get = mocker.spy(messages_queue, "get")
        RabbitMQBase.connector.closing = True

        result = await asyncio.wait_for(
            RabbitMQBase._next_message(messages_queue, live_queue, PUMP_CONSUMER_TAG),
            timeout=CONSUMER_LOSS_TIMEOUT_S,
        )
        return SimpleNamespace(result=result, liveness=liveness, get=get)

    async def test_ends_the_wait_when_the_connector_is_closing(
        self, idle_poll_that_met_a_shutdown
    ):
        # The clean-shutdown sentinel. ``start_servers`` contracts that marking
        # the connector closing makes the consume loops return, and an idle
        # stream has no delivery to hand back and no error to report.
        assert idle_poll_that_met_a_shutdown.result is None

    async def test_does_not_re_enter_the_wait_after_a_shutdown(
        self, idle_poll_that_met_a_shutdown
    ):
        # Non-vacuity for the sentinel above: without it the loop would park on
        # a fresh ``get`` and keep polling a draining broker until gRPC
        # cancelled the stream.
        assert idle_poll_that_met_a_shutdown.get.call_count == 1

    async def test_skips_the_check_while_the_connector_is_closing(
        self, idle_poll_that_met_a_shutdown
    ):
        # Graceful shutdown drains the pools; a consumer going away then is
        # expected, so classifying it would manufacture an INTERNAL out of an
        # ordinary pod rollout.
        idle_poll_that_met_a_shutdown.liveness.assert_not_awaited()

    async def test_still_returns_a_buffered_delivery_while_closing(
        self, live_queue, fast_liveness_poll, mocker
    ):
        # The sentinel is for an IDLE wait only. A delivery already in hand is
        # returned even during shutdown, because the loops -- not this helper --
        # own nacking it back to the broker.
        liveness = mocker.patch.object(
            RabbitMQBase, "_raise_if_consumer_lost", new_callable=AsyncMock
        )
        RabbitMQBase.connector.closing = True
        messages_queue = asyncio.Queue()
        message = MockAckableMessage(b'{"a": "b"}', delivery_tag=1)
        messages_queue.put_nowait(message)

        result = await RabbitMQBase._next_message(
            messages_queue, live_queue, PUMP_CONSUMER_TAG
        )

        assert result is message
        liveness.assert_not_awaited()

    @pytest_asyncio.fixture
    async def delivery_that_raced_the_poll_deadline(
        self, live_queue, fast_liveness_poll, mocker
    ):
        """
        A delivery that lands while the idle poll's deadline is expiring.

        The queue is empty when ``_next_message`` commits to waiting, so the
        fast path is genuinely bypassed; the delivery is then enqueued from
        inside the awaited ``get``, which never returns, so the real
        ``wait_for`` deadline really does fire on a queue that is no longer
        empty. That is the exact boundary a delivery can be dropped at, and
        the fake ``get`` is what makes it happen every run instead of once in
        a thousand.
        """
        liveness = mocker.patch.object(
            RabbitMQBase, "_raise_if_consumer_lost", new_callable=AsyncMock
        )
        messages_queue = asyncio.Queue()
        message = MockAckableMessage(b'{"a": "b"}', delivery_tag=1)

        async def deliver_then_never_return():
            messages_queue.put_nowait(message)
            await asyncio.Event().wait()

        mocker.patch.object(
            messages_queue, "get", side_effect=deliver_then_never_return
        )

        result = await asyncio.wait_for(
            RabbitMQBase._next_message(messages_queue, live_queue, PUMP_CONSUMER_TAG),
            timeout=CONSUMER_LOSS_TIMEOUT_S,
        )
        return SimpleNamespace(result=result, message=message, liveness=liveness)

    async def test_returns_a_delivery_that_raced_the_poll_deadline(
        self, delivery_that_raced_the_poll_deadline
    ):
        # ``asyncio.Queue.get`` leaves the item queued when its getter is
        # cancelled, so the next iteration's fast path must hand it back. A
        # loop that treated the timeout as "still idle" would strand a
        # delivery the broker considers delivered until the stream ended.
        episode = delivery_that_raced_the_poll_deadline

        assert episode.result is episode.message

    async def test_still_polls_liveness_at_that_deadline(
        self, delivery_that_raced_the_poll_deadline
    ):
        # Non-vacuity: without this the case above could pass by taking the
        # fast path on entry and never reaching the boundary at all.
        delivery_that_raced_the_poll_deadline.liveness.assert_awaited_once()
