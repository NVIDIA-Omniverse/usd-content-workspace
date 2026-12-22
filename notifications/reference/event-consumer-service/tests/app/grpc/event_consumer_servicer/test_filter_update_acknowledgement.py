# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
ConsumeNonDurableEvents acknowledges each filter set it applies: at the opening
and mid-stream, never for a half-specified opening update, and with a log line
that carries counts and the redacted queue reference only.
"""

import asyncio
import logging

import grpc
import pytest

from app.grpc import event_consumer_servicer as servicer_module
from app.lib.models.event_message import EventMessage
from app.lib.queue_names import redact_reconnect_token
from notification_common.errors.error_details import ErrorDetails
from notification_common.errors.errors import BadRequestError
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ConsumeNonDurableEventsRequest,
)
from tests.app.grpc.event_consumer_servicer.rpcs import (
    FILTER_RESOURCE_ID,
    NON_DURABLE_QUEUE_ID,
    filter_update_rig,
    proto_filter_group,
)
from tests.fixtures.reconnect_token import RECONNECT_TOKEN

#: The response field carrying a filter-update acknowledgement. Every
#: assertion below reaches it through ``HasField``, never by truthiness: a
#: ``FilterUpdateAck`` whose echoed set happens to be empty is
#: indistinguishable from an absent one otherwise, and "no acknowledgement"
#: and "an acknowledgement of nothing" are different claims about the queue.
_ACK_FIELD = "filter_update_ack"

#: The prefix of the INFO line the servicer writes when it acknowledges an
#: update. Named so the log assertions can tell it from the two "received a
#: request" lines the same stream emits.
_ACK_LOG_PREFIX = "filter update acknowledged:"


def _acknowledgements(responses):
    """Every response on a stream that acknowledges a filter update."""
    return [r for r in responses if r.HasField(_ACK_FIELD)]


async def _fresh_connect_request():
    """
    A client that opens a brand new stream naming a filter set, with no
    token, and sends nothing more.

    ``get_instance`` created the queue and bound that set by the time the
    stream yields, so the opening response is the only acknowledgement
    this client ever gets for it.
    """
    yield ConsumeNonDurableEventsRequest(filter_groups=[proto_filter_group("e1")])


async def _reconnect_with_update_request(new_event_type):
    """
    A client that reattaches with its token AND names a connect-time
    filter update: both the set it wants and the set it believes the queue
    already holds.

    Naming both sets is what makes this shape admissible --
    ``get_instance`` refuses a token plus ``filter_groups`` alone (see
    ``TestConsumeNonDurableEventsHalfSpecifiedOpeningUpdate``). It applies
    the update before the stream yields anything, so the opening response
    is the only acknowledgement this client ever gets for it.

    ``new_event_type`` is the set the client asks for; the set it already
    has is always ``e1``, so passing ``"e1"`` makes this the reconnect
    that changes nothing.
    """
    yield ConsumeNonDurableEventsRequest(
        reconnect_token=RECONNECT_TOKEN,
        filter_groups=[proto_filter_group(new_event_type)],
        previous_filter_groups=[proto_filter_group("e1")],
    )


async def _token_only_request():
    """
    A client that reattaches with its token alone, naming no filter set.

    The service keeps no filter state and does not read a non-durable
    queue's bindings back from the broker, so there is no set it could echo
    to this client
    -- which is why this stream is the one every "no acknowledgement" case
    is driven with, and why the mid-stream cases below open with it: it
    leaves the acknowledgements on the stream to the updates alone.
    """
    yield ConsumeNonDurableEventsRequest(reconnect_token=RECONNECT_TOKEN)


async def _token_only_then_update_requests():
    """A token-only reattach followed by one filter change."""
    yield ConsumeNonDurableEventsRequest(reconnect_token=RECONNECT_TOKEN)
    yield ConsumeNonDurableEventsRequest(
        filter_groups=[proto_filter_group("e2")],
        previous_filter_groups=[proto_filter_group("e1")],
    )


async def _token_only_then_equal_set_requests():
    """
    A token-only reattach followed by a request that re-sends the set the
    client already has.

    This is the request the listener used to drop before the servicer could
    see it. It changes no bindings, and is acknowledged anyway so the
    client learns the queue is at the set it named.
    """
    yield ConsumeNonDurableEventsRequest(reconnect_token=RECONNECT_TOKEN)
    yield ConsumeNonDurableEventsRequest(
        filter_groups=[proto_filter_group("e1")],
        previous_filter_groups=[proto_filter_group("e1")],
    )


async def _token_only_then_empty_request():
    """
    A token-only reattach followed by a request naming neither a new set
    nor a previous one.

    It is not an update at all: there is nothing to apply and nothing to
    echo, and an acknowledgement carrying an empty set would assert that
    the queue holds no bindings.
    """
    yield ConsumeNonDurableEventsRequest(reconnect_token=RECONNECT_TOKEN)
    yield ConsumeNonDurableEventsRequest()


async def _two_filter_update_requests():
    """A token-only reattach followed by two filter changes, e2 then e3."""
    yield ConsumeNonDurableEventsRequest(reconnect_token=RECONNECT_TOKEN)
    yield ConsumeNonDurableEventsRequest(
        filter_groups=[proto_filter_group("e2")],
        previous_filter_groups=[proto_filter_group("e1")],
    )
    yield ConsumeNonDurableEventsRequest(
        filter_groups=[proto_filter_group("e3")],
        previous_filter_groups=[proto_filter_group("e2")],
    )


async def _two_updates_naming_one_set_requests():
    """
    Two updates whose new sets are identical and whose previous sets are
    not -- the second is the no-op the first left the queue at.

    Their echoed sets are therefore identical, so the only thing that can
    tell one acknowledgement from the other is the verdict ``update_queue``
    returned for it. That is what makes this stream, and not
    ``_two_filter_update_requests``, able to catch acknowledgements
    reordered against the updates that produced them.
    """
    yield ConsumeNonDurableEventsRequest(reconnect_token=RECONNECT_TOKEN)
    yield ConsumeNonDurableEventsRequest(
        filter_groups=[proto_filter_group("e2")],
        previous_filter_groups=[proto_filter_group("e1")],
    )
    yield ConsumeNonDurableEventsRequest(
        filter_groups=[proto_filter_group("e2")],
        previous_filter_groups=[proto_filter_group("e2")],
    )


async def _drive_non_durable_stream(servicer, context, requests):
    """Drain a non-durable stream driven by ``requests``; return every
    response."""
    return [r async for r in servicer.ConsumeNonDurableEvents(requests, context)]


class TestConsumeNonDurableEventsOpeningAcknowledgement:
    """
    Issue b.yvu: the stream's first response tells the client two things
    besides its reconnect token.

    The capability flag says that THIS server acknowledges filter updates.
    A client reads it as soon as the stream opens and uses it to choose
    between the token-resume recipe and opening a fresh queue, which is
    what lets one client build talk to a fleet mid-upgrade.

    The opening acknowledgement says that the set the opening request named
    has been applied. It is the only acknowledgement that set ever gets:
    ``get_instance`` applies a connect-time update before the stream yields
    anything, so it never passes through the mid-stream loop below.

    Three connect shapes reach that yield, one request builder each:

    * ``_fresh_connect_request`` -- no token, names a set. Acknowledged,
      and never as unchanged: the queue was just created and bound.
    * ``_reconnect_with_update_request`` -- a token plus BOTH sets.
      Acknowledged, as unchanged or not according to whether the two sets
      it named differ.
    * ``_token_only_request`` -- a token alone. Not acknowledged at all,
      because the service keeps no filter state and cannot report a set it
      was not told.

    The fourth shape -- a token plus a new set without its predecessor --
    never reaches that yield at all: the half-specified-opening-update class
    below pins ``get_instance`` refusing it.
    """

    @pytest.mark.asyncio
    async def test_the_opening_response_advertises_the_capability(
        self, servicer, mock_context, mocker
    ):
        filter_update_rig(mocker, connect_time_update_changed=True)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _fresh_connect_request()
        )

        assert responses[0].supports_filter_update_acks is True

    @pytest.mark.asyncio
    async def test_the_opening_response_acknowledges_the_first_requests_set(
        self, servicer, mock_context, mocker
    ):
        # A fresh connect: ``get_instance`` created the queue and bound the
        # set this request named, and records that as the connect-time
        # verdict.
        filter_update_rig(mocker, connect_time_update_changed=True)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _fresh_connect_request()
        )

        assert responses[0].HasField(_ACK_FIELD)

    @pytest.mark.asyncio
    async def test_the_opening_acknowledgement_echoes_the_groups_verbatim(
        self, servicer, mock_context, mocker
    ):
        # A verbatim echo of the request's own proto groups, not a
        # round trip through the app models: the service cannot read the
        # broker's bindings back, so what it reports is what the client
        # said, and a converted copy would risk differing from it.
        filter_update_rig(mocker, connect_time_update_changed=True)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _fresh_connect_request()
        )

        assert list(responses[0].filter_update_ack.applied_filter_groups) == [
            proto_filter_group("e1")
        ]

    @pytest.mark.asyncio
    async def test_a_fresh_connect_is_not_acknowledged_as_unchanged(
        self, servicer, mock_context, mocker
    ):
        # A fresh connect established the set it named, so ``get_instance``
        # recorded True. ``unchanged`` is a claim that a rebind was
        # unnecessary, and telling a client its brand new queue was left
        # unchanged would invite it to skip the bindings it just asked for.
        #
        # Read through ``_acknowledgements`` rather than off
        # ``responses[0]`` directly: an unset ``filter_update_ack``
        # sub-message reads ``unchanged`` as proto3's False, so a servicer
        # that emitted no opening acknowledgement at all would satisfy this
        # assertion. Indexing the acknowledgements makes that regression an
        # error here instead of a pass.
        filter_update_rig(mocker, connect_time_update_changed=True)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _fresh_connect_request()
        )

        assert _acknowledgements(responses)[0].filter_update_ack.unchanged is False

    @pytest.mark.asyncio
    async def test_a_connect_time_update_that_changed_nothing_is_marked_unchanged(
        self, servicer, mock_context, mocker
    ):
        # The reconnect where the client re-sent the set it already had --
        # the same set on both sides of the request, which is why the
        # verdict paired with it is the False ``get_instance`` records when
        # it issues no bind or unbind call. The verdict is read back from
        # what ``update_queue`` reported, so the "filters are unchanged"
        # predicate stays in the one place its docstring says it lives.
        #
        # The rebound arm of this shape is not repeated here: its opening
        # response is indistinguishable from the fresh connect's above, and
        # the two arms are told apart over the wire by
        # ``tests/integration_tests/grpc/test_consume_non_durable_events.py::
        # test_the_opening_acknowledgement_reports_the_connect_time_verdict``.
        filter_update_rig(mocker, connect_time_update_changed=False)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _reconnect_with_update_request("e1")
        )

        assert responses[0].filter_update_ack.unchanged is True

    @pytest.mark.asyncio
    async def test_a_token_only_reattach_carries_no_acknowledgement(
        self, servicer, mock_context, mocker
    ):
        # An echo here would be a claim the service is not entitled to
        # make: it was told no set, and AMQP offers no way to read the
        # queue's bindings back. The verdict is spelled out rather than left
        # to the rig's default, because it is the whole subject of the test:
        # None is what ``get_instance`` records for a reattach that named no
        # set.
        filter_update_rig(mocker, connect_time_update_changed=None)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _token_only_request()
        )

        assert not responses[0].HasField(_ACK_FIELD)

    @pytest.mark.asyncio
    async def test_a_token_only_reattach_still_advertises_the_capability(
        self, servicer, mock_context, mocker
    ):
        # The flag describes the server, not the response. Dropping it
        # alongside the acknowledgement would tell exactly the clients that
        # resumed by token -- the ones the recipe is for -- that this
        # server does not support it.
        filter_update_rig(mocker, connect_time_update_changed=None)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _token_only_request()
        )

        assert responses[0].supports_filter_update_acks is True


async def _half_specified_opening_update_request():
    """
    A reconnecting client whose opening request names a new filter set but
    not the previous one it is replacing.

    This is the shape that sits between the two acknowledged ones: it is
    neither the token-only reattach (which names nothing) nor a complete
    connect-time update (which names both sets). ``get_instance`` rejects
    it, so it never reaches the stream's first yield.
    """
    yield ConsumeNonDurableEventsRequest(
        reconnect_token=RECONNECT_TOKEN,
        filter_groups=[proto_filter_group("e2")],
    )


class TestConsumeNonDurableEventsHalfSpecifiedOpeningUpdate:
    """
    Issue b.yvu: an opening request naming a new set without its predecessor
    is refused, not acknowledged.

    The three connect shapes above all rest on this: the
    servicer gates its opening acknowledgement on the recorded verdict being
    non-None, and reads ``first_request.filter_groups`` as the set to echo.
    Were this shape admitted, it would arrive at that yield as a token-only
    reattach whose verdict is None but whose request DOES name filter groups
    -- so a servicer that ever gated on the request's shape instead would
    echo a set that no bind call was made for.

    Driven against the REAL ``get_instance`` -- no rig -- because the guard
    being pinned is its own, and the refusal must come from the code the
    servicer actually calls. The consumer-level tests pin the same guard at
    the source; this is what says the gRPC surface surfaces it rather than
    swallowing it into a stream that opens anyway. The mid-stream half of
    this shape is pinned over the wire by
    ``tests/integration_tests/grpc/test_consume_non_durable_events.py::
    test_validates_filter_groups_on_subsequent_requests``.
    """

    @pytest.mark.asyncio
    async def test_the_stream_ends_as_invalid_argument(self, servicer, mock_context):
        with pytest.raises(BadRequestError) as exc_info:
            await _drive_non_durable_stream(
                servicer, mock_context, _half_specified_opening_update_request()
            )

        assert (
            ErrorDetails(exc_info.value).grpc_code == grpc.StatusCode.INVALID_ARGUMENT
        )

    @pytest.mark.asyncio
    async def test_no_response_reaches_the_client(self, servicer, mock_context):
        # Including the opening one: the reconnect token and the capability
        # flag ride a response that is only sent once the consumer exists,
        # so a client that was refused is never handed a token for a stream
        # it does not have.
        responses = []

        with pytest.raises(BadRequestError):
            async for response in servicer.ConsumeNonDurableEvents(
                _half_specified_opening_update_request(), mock_context
            ):
                responses.append(response)

        assert responses == []


class TestConsumeNonDurableEventsFilterUpdateAcknowledgement:
    """
    Issue b.yvu: every mid-stream filter update the service processes is
    acknowledged, after the bind and unbind calls it required have
    returned.

    This is what restores a client's knowledge of its queue's bindings.
    Without it the only set a client can be sure of is the one it opened
    with, so a connection that drops with an update in flight leaves it
    unable to name a ``previous_filter_groups`` that is certainly right --
    and a wrong guess does not fail, it silently leaves a resource
    unbound.

    Each stream here opens with a token-only reattach, which carries no
    acknowledgement of its own, so every acknowledgement collected belongs
    to a mid-stream update.
    """

    @pytest.mark.asyncio
    async def test_an_applied_update_is_acknowledged(
        self, servicer, mock_context, mocker
    ):
        filter_update_rig(mocker)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _token_only_then_update_requests()
        )

        assert len(_acknowledgements(responses)) == 1

    @pytest.mark.asyncio
    async def test_the_acknowledgement_echoes_the_requests_filter_groups(
        self, servicer, mock_context, mocker
    ):
        filter_update_rig(mocker)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _token_only_then_update_requests()
        )

        ack = _acknowledgements(responses)[0].filter_update_ack
        assert list(ack.applied_filter_groups) == [proto_filter_group("e2")]

    @pytest.mark.asyncio
    async def test_the_acknowledgement_carries_no_events(
        self, servicer, mock_context, mocker
    ):
        # Clients today infer "this is not an event message" from an empty
        # events list, and an old client must be able to ignore an
        # acknowledgement entirely.
        filter_update_rig(mocker)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _token_only_then_update_requests()
        )

        assert list(_acknowledgements(responses)[0].events) == []

    @pytest.mark.asyncio
    async def test_the_acknowledgement_carries_the_reconnect_token(
        self, servicer, mock_context, mocker
    ):
        filter_update_rig(mocker)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _token_only_then_update_requests()
        )

        assert _acknowledgements(responses)[0].reconnect_token == NON_DURABLE_QUEUE_ID

    @pytest.mark.asyncio
    async def test_the_acknowledgement_advertises_the_capability(
        self, servicer, mock_context, mocker
    ):
        filter_update_rig(mocker)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _token_only_then_update_requests()
        )

        assert _acknowledgements(responses)[0].supports_filter_update_acks is True

    @pytest.mark.asyncio
    async def test_an_update_that_rebound_the_queue_is_not_marked_unchanged(
        self, servicer, mock_context, mocker
    ):
        filter_update_rig(mocker, update_result=True)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _token_only_then_update_requests()
        )

        assert _acknowledgements(responses)[0].filter_update_ack.unchanged is False

    @pytest.mark.asyncio
    async def test_an_equal_set_update_reaches_update_queue(
        self, servicer, mock_context, mocker
    ):
        # The listener used to drop a request whose two sets were equal, so
        # the servicer never saw it and could not acknowledge it. The drop
        # now belongs to ``update_queue`` alone, whose verdict the
        # acknowledgement reports.
        update_queue, _ = filter_update_rig(mocker, update_result=False)

        await _drive_non_durable_stream(
            servicer, mock_context, _token_only_then_equal_set_requests()
        )

        assert update_queue.await_count == 1

    @pytest.mark.asyncio
    async def test_an_equal_set_update_is_acknowledged(
        self, servicer, mock_context, mocker
    ):
        filter_update_rig(mocker, update_result=False)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _token_only_then_equal_set_requests()
        )

        assert len(_acknowledgements(responses)) == 1

    @pytest.mark.asyncio
    async def test_an_equal_set_update_is_marked_unchanged(
        self, servicer, mock_context, mocker
    ):
        # The point of acknowledging a no-op: a client replaying an update
        # it never saw confirmed has to be told that the queue was already
        # there, or it cannot tell a replayed no-op from a lost update.
        filter_update_rig(mocker, update_result=False)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _token_only_then_equal_set_requests()
        )

        assert _acknowledgements(responses)[0].filter_update_ack.unchanged is True

    @pytest.mark.asyncio
    async def test_a_request_naming_no_set_is_not_acknowledged(
        self, servicer, mock_context, mocker
    ):
        filter_update_rig(mocker)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _token_only_then_empty_request()
        )

        assert _acknowledgements(responses) == []

    @pytest.mark.asyncio
    async def test_a_request_naming_no_set_never_reaches_update_queue(
        self, servicer, mock_context, mocker
    ):
        # Still dropped by the listener, and dropped there rather than in
        # ``update_queue``: it names no sets at all, so there is nothing for
        # the rebind to compare.
        update_queue, _ = filter_update_rig(mocker)

        await _drive_non_durable_stream(
            servicer, mock_context, _token_only_then_empty_request()
        )

        update_queue.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_rejected_update_is_not_acknowledged(
        self, servicer, mock_context, mocker
    ):
        # The acknowledgement is yielded after ``update_queue`` returns, so
        # an update that raises out of it cannot be acknowledged. Hoisting
        # the yield above the await would tell the client a rejected update
        # had been applied, on the one path where the stream then dies.
        filter_update_rig(mocker, update_failure=BadRequestError("no such filter"))
        responses = []

        with pytest.raises(BadRequestError):
            async for response in servicer.ConsumeNonDurableEvents(
                _token_only_then_update_requests(), mock_context
            ):
                responses.append(response)

        assert _acknowledgements(responses) == []

    @pytest.mark.asyncio
    async def test_a_rejected_update_still_ends_the_stream_as_invalid_argument(
        self, servicer, mock_context, mocker
    ):
        filter_update_rig(mocker, update_failure=BadRequestError("no such filter"))

        with pytest.raises(BadRequestError) as exc_info:
            await _drive_non_durable_stream(
                servicer, mock_context, _token_only_then_update_requests()
            )

        assert (
            ErrorDetails(exc_info.value).grpc_code == grpc.StatusCode.INVALID_ARGUMENT
        )

    @pytest.mark.asyncio
    async def test_the_rebind_is_awaited_before_the_acknowledgement_is_yielded(
        self, servicer, mock_context, mocker
    ):
        # The acknowledgement's whole meaning is that the bind and unbind
        # calls have returned. ``merge`` forwards from each source as soon as
        # an item is available and orders neither against the other,
        # so an acknowledgement yielded from ``_listen_for_filter_updates``
        # would routinely reach the client ahead of the rebind it claims to
        # report -- and be believed. The ``sleep(0)`` inside the rebind
        # hands the loop a scheduling point, so a servicer that yielded
        # first is caught having done so rather than winning by luck.
        observed = []
        update_queue, _ = filter_update_rig(mocker)

        async def _record_rebind(*_args, **_kwargs):
            await asyncio.sleep(0)
            observed.append("rebind")
            return True

        update_queue.side_effect = _record_rebind

        async for response in servicer.ConsumeNonDurableEvents(
            _token_only_then_update_requests(), mock_context
        ):
            if response.HasField(_ACK_FIELD):
                observed.append("acknowledgement")

        assert observed == ["rebind", "acknowledgement"]

    @pytest.mark.asyncio
    async def test_acknowledgements_arrive_in_the_order_the_updates_were_sent(
        self, servicer, mock_context, mocker
    ):
        # The RPC comment promises this ordering, and the replay recipe
        # rests on it: a client takes the last acknowledgement it received
        # as the queue's current set and replays only what followed it. The
        # merged loop processes one update at a time, which is what makes
        # the promise true.
        filter_update_rig(mocker)

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _two_filter_update_requests()
        )

        assert [
            list(r.filter_update_ack.applied_filter_groups)
            for r in _acknowledgements(responses)
        ] == [[proto_filter_group("e2")], [proto_filter_group("e3")]]

    @pytest.mark.asyncio
    async def test_two_updates_naming_one_set_are_acknowledged_in_send_order(
        self, servicer, mock_context, mocker
    ):
        # The echo cannot tell these two acknowledgements apart, so the
        # verdicts do: the first update rebinds, the second is the no-op it
        # left the queue at. Reversed, coalesced, or matched to the wrong
        # request, the verdicts come back the other way round -- which the
        # echo-ordering test above would not see.
        filter_update_rig(mocker, update_result=[True, False])

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _two_updates_naming_one_set_requests()
        )

        assert [
            r.filter_update_ack.unchanged for r in _acknowledgements(responses)
        ] == [False, True]

    @pytest.mark.asyncio
    async def test_an_event_response_advertises_the_capability(
        self, servicer, mock_context, mocker, mock_record_success
    ):
        # proto3 has no absent bool, so a flag set on the opening response
        # alone has this server telling the client
        # ``supports_filter_update_acks=false`` on every event response that
        # follows -- and a client that read the flag off any message but the
        # first would conclude the capability was gone.
        filter_update_rig(mocker, events=[EventMessage({"event_type": "e1"})])

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _token_only_request()
        )

        event_responses = [r for r in responses if r.events]
        assert event_responses[0].supports_filter_update_acks is True

    @pytest.mark.asyncio
    async def test_an_event_response_carries_no_acknowledgement(
        self, servicer, mock_context, mocker, mock_record_success
    ):
        # The acknowledgement is present only on a response that
        # acknowledges something, so a client can partition the stream by
        # that field alone.
        filter_update_rig(mocker, events=[EventMessage({"event_type": "e1"})])

        responses = await _drive_non_durable_stream(
            servicer, mock_context, _token_only_request()
        )

        event_responses = [r for r in responses if r.events]
        assert not event_responses[0].HasField(_ACK_FIELD)


class TestFilterUpdateAcknowledgementLogging:
    """
    The line written when an update is acknowledged carries counts and the
    redacted queue reference, and nothing else.

    A client can drive this line arbitrarily often -- one per filter change
    for the life of the stream -- so anything sensitive in it is written
    down repeatedly. The filter groups name the client's resources and
    ``queue_id`` IS the reconnect token, so neither appears; what remains
    has to still be enough for an operator to follow one stream's filter
    changes through the logs.
    """

    @pytest.fixture
    def acknowledgement_records(self, servicer, mock_context, mocker, caplog):
        async def _run(**rig_kwargs):
            filter_update_rig(mocker, **rig_kwargs)

            with caplog.at_level(logging.INFO):
                await _drive_non_durable_stream(
                    servicer, mock_context, _token_only_then_update_requests()
                )

            # The SDD and the runbook name this line's logger, and the module
            # that emits it binds that name explicitly.
            return [
                r
                for r in caplog.records
                if r.name == servicer_module.logger.name
                and r.getMessage().startswith(_ACK_LOG_PREFIX)
            ]

        return _run

    @pytest.mark.asyncio
    async def test_the_line_is_emitted(self, acknowledgement_records):
        # Guards every assertion below: a stream that never acknowledged
        # anything would make them all vacuous.
        records = await acknowledgement_records()

        assert records != []

    @pytest.mark.asyncio
    async def test_the_line_names_the_redacted_queue_reference(
        self, acknowledgement_records
    ):
        records = await acknowledgement_records()

        expected = f"queue_ref={redact_reconnect_token(NON_DURABLE_QUEUE_ID)}"
        assert all(expected in r.getMessage() for r in records)

    @pytest.mark.asyncio
    async def test_the_line_does_not_name_the_reconnect_token(
        self, acknowledgement_records
    ):
        # ``record.__dict__`` covers the rendered message, the interpolation
        # args, and anything passed through ``extra`` -- all three reach the
        # log aggregator.
        records = await acknowledgement_records()

        assert [r for r in records if NON_DURABLE_QUEUE_ID in str(r.__dict__)] == []

    @pytest.mark.asyncio
    async def test_the_line_counts_the_filter_groups_rather_than_naming_them(
        self, acknowledgement_records
    ):
        # The groups carry resource ids -- the client's folder paths. A
        # count answers the operator's question ("did this stream's filters
        # churn?") without putting them in the log.
        records = await acknowledgement_records()

        assert "filter_groups=1" in records[0].getMessage()

    @pytest.mark.asyncio
    async def test_the_line_does_not_name_a_resource(self, acknowledgement_records):
        # The failure mode: interpolating the groups themselves renders
        # protobuf text format, which prints every resource id in them.
        records = await acknowledgement_records()

        assert all(FILTER_RESOURCE_ID not in r.getMessage() for r in records)

    @pytest.mark.asyncio
    async def test_the_line_reports_an_applied_update_as_changed(
        self, acknowledgement_records
    ):
        records = await acknowledgement_records(update_result=True)

        assert "unchanged=False" in records[0].getMessage()

    @pytest.mark.asyncio
    async def test_the_line_reports_a_no_op_update_as_unchanged(
        self, acknowledgement_records
    ):
        records = await acknowledgement_records(update_result=False)

        assert "unchanged=True" in records[0].getMessage()
