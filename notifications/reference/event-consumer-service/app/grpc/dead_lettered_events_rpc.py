# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The ``ManageDeadLetteredEvents`` RPC: browse, replay and discard dead letters.

``DeadLetteredEventsRpc`` is a mixin over ``EventConsumerServicerBase``;
``EventConsumerServicer`` is composed from it.
"""

import asyncio
import functools
import logging
from contextlib import aclosing
from typing import AsyncIterator, AsyncGenerator

import grpc
from google.protobuf.timestamp_pb2 import Timestamp
from notification_common.access_log import record_request_message
from notification_common.config.common_settings import common_settings

from app.config import settings
from app.grpc.grpc_helpers import convert_to_event_proto
from app.grpc.servicer_base import EventConsumerServicerBase
from app.lib.auth import authenticate
from app.lib.observability.access_log_params import dead_letter_actions_params
from app.lib.permissions import permissions
from app.lib.rabbitmq import capacity_guard
from app.lib.rabbitmq.ack_tracker import AckTracker
from app.lib.rabbitmq.dead_letter import DecodedDeadLetter
from app.lib.rabbitmq.dead_letter_actions import ActionStatus, ReplayStatus
from app.lib.rabbitmq.dead_letter_consumer import DeadLetterConsumer
from app.lib.rabbitmq.dead_letter_limit_check import warn_if_no_delivery_limit
from app.lib.observability import tracing
from app.lib.streams import merge
from nvidia.omniverse.notifications.consumer.v1beta.event_consumer_pb2 import (
    ManageDeadLetteredEventsRequest,
    ManageDeadLetteredEventsResponse,
)

# Lines moved out of event_consumer_servicer keep its logger, as the docs name it.
logger = logging.getLogger("app.grpc.event_consumer_servicer")


class DeadLetteredEventsRpc(EventConsumerServicerBase):

    @tracing.trace_grpc_event_stream(
        stream_name="grpc.manage_dead_lettered_events",
        attributes={"stream_type": "dead_letter"},
    )
    async def ManageDeadLetteredEvents(
        self,
        request_iterator: AsyncIterator[ManageDeadLetteredEventsRequest],
        context: grpc.aio.ServicerContext,
    ):
        # Dead-letter browse borrows a channel from the durable pool. This
        # check must stay the first statement in the method: this RPC's
        # HTTPProxy route retries resource-exhausted (SDD SR-3.7), so the
        # refusal has to leave as a trailers-only response, and nothing above
        # it may commit a response. Reading nothing from the client before
        # refusing is also what guarantees the request bytes Envoy replays
        # were never consumed by the refusing pod, so a REPLAY or DISCARD
        # action cannot be acted on twice. "First statement in the method" is
        # the requirement -- the shared AuthInterceptor's token resolution
        # runs above the handler and refuses an unresolvable token
        # UNAUTHENTICATED before the guard is reached, which is intended. See
        # ConsumeNonDurableEvents for the full rationale.
        capacity_guard.raise_if_at_capacity(durable_pool=True)

        await authenticate()

        await permissions.raise_if_cant_inspect_and_replay_all_dlq()

        logger.info("Received manage dead-lettered events request")

        # Warn-only, in the background so it never delays the session: a
        # dead-letter queue with no delivery limit of its own deletes dead
        # letters whose returns reach RabbitMQ's default limit. Started after
        # the permission check, so a refused caller costs no broker read, and
        # held here and cancelled in the outer `finally`, so it ends with the
        # session however the session ends, including a failed browse().
        limit_check = asyncio.create_task(
            warn_if_no_delivery_limit(), name="dead-letter-delivery-limit-check"
        )
        try:
            generator, ack_tracker, channel = await DeadLetterConsumer.browse()

            try:
                # Same merge-of-settles shape as the durable consume-with-acks
                # stream, so it gets the same classification: a REPLAY /
                # DISCARD / LEAVE that settles against a channel the broker
                # has killed fails ahead of the browse side's liveness poll.
                # That failing settle marks the browse's OWN tracker (one per
                # browse session, from DeadLetterConsumer.browse), which is
                # the one the browse generator's cleanup reads.
                async with self._dead_channel_mapped(
                    settings.settings.dead_letter_queue_name
                ):
                    async with aclosing(
                        merge(
                            self._stream_dead_letters(generator),
                            self._listen_for_dead_letter_actions(
                                request_iterator, channel, ack_tracker
                            ),
                        )
                    ) as streamer:
                        async for stream_response in streamer:
                            yield stream_response
            finally:
                await generator.aclose()
        finally:
            limit_check.cancel()

    _Outcome = ManageDeadLetteredEventsResponse.ActionOutcome.Outcome

    # Maps a structured REPLAY result status to the proto ActionOutcome.Outcome.
    _REPLAY_STATUS_TO_OUTCOME = {
        ReplayStatus.REPLAYED: _Outcome.OUTCOME_REPLAYED,
        ReplayStatus.ORIGIN_QUEUE_DELETED: _Outcome.OUTCOME_ORIGIN_QUEUE_DELETED,
        ReplayStatus.REPLAY_FAILED: _Outcome.OUTCOME_REPLAY_FAILED,
        ReplayStatus.REPLAY_REFUSED: _Outcome.OUTCOME_REPLAY_REFUSED,
    }

    # Maps a non-replay (DISCARD / LEAVE) action status to the proto
    # ActionOutcome.Outcome. UNKNOWN_TAG is filtered by the early return in
    # _dispatch_dead_letter_action and never reaches this map, so an unmapped
    # future ActionStatus raises KeyError loudly rather than mapping silently.
    _ACTION_STATUS_TO_OUTCOME = {
        ActionStatus.DISCARDED: _Outcome.OUTCOME_DISCARDED,
        ActionStatus.LEFT: _Outcome.OUTCOME_LEFT,
    }

    @staticmethod
    async def _stream_dead_letters(
        generator: AsyncGenerator[DecodedDeadLetter, None],
    ) -> AsyncGenerator[ManageDeadLetteredEventsResponse, None]:
        """
        Build the dead_lettered_event-arm responses from the browse generator.

        Each decoded dead-letter becomes a ``ManageDeadLetteredEventsResponse``
        whose ``dead_lettered_event`` arm carries the decoded reason, origin
        queue, delivery count, dead-letter timestamp, resource id, the session
        delivery tag, and the embedded ``Event`` (event_type /
        principal_identity / payload) built via ``convert_to_event_proto``.

        A placeholder record, for a dead letter whose body could not be
        decoded (``undecodable_problem`` is set), carries the same metadata
        and tag, but ``undecodable_body`` (the body's size and the ``Problem``
        value) in place of the ``Event``: neither ``event`` nor
        ``resource_id`` is set, and ``convert_to_event_proto`` is not called.
        The body itself is never put on the response.
        """
        DeadLetteredEvent = ManageDeadLetteredEventsResponse.DeadLetteredEvent
        UndecodableBody = DeadLetteredEvent.UndecodableBody
        async for record in generator:
            if record.undecodable_problem is None:
                body_fields = {
                    "event": convert_to_event_proto(record.message),
                    "resource_id": record.resource_id,
                }
            else:
                problem = UndecodableBody.Problem.Value(record.undecodable_problem)
                body_fields = {
                    "undecodable_body": UndecodableBody(
                        size_bytes=record.body_size_bytes, problem=problem
                    ),
                }

            dead_lettered_event = DeadLetteredEvent(
                reason=DeadLetteredEvent.Reason.Value(record.reason),
                origin_queue=record.origin_queue,
                delivery_count=record.delivery_count,
                delivery_tag=record.delivery_tag,
                **body_fields,
            )

            if record.dead_lettered_at is not None:
                timestamp = Timestamp()
                timestamp.FromDatetime(record.dead_lettered_at)
                dead_lettered_event.dead_lettered_at.CopyFrom(timestamp)

            yield ManageDeadLetteredEventsResponse(
                dead_lettered_event=dead_lettered_event
            )

    @classmethod
    async def _listen_for_dead_letter_actions(
        cls,
        request_iterator: AsyncIterator[ManageDeadLetteredEventsRequest],
        channel,
        ack_tracker: AckTracker,
    ) -> AsyncGenerator[ManageDeadLetteredEventsResponse, None]:
        """
        Dispatch per-tag REPLAY / DISCARD / LEAVE actions and report outcomes.

        Mirrors ``_listen_for_durable_acks`` in shape, but YIELDS an
        ``action_outcome``-arm ``ManageDeadLetteredEventsResponse`` for each
        REPLAY, DISCARD, or LEAVE on a tag the session holds, so the operator
        observes each result, correlated by ``delivery_tag`` (SR-3.4). REPLAY
        republishes on the SAME publisher-confirm browse ``channel`` so the DLQ
        copy is acked only on publish-confirm; an ORIGIN_QUEUE_DELETED or
        REPLAY_FAILED result leaves the DLQ copy in place (no loss). A REPLAY of
        a dead letter whose body could not be decoded is refused with
        REPLAY_REFUSED and settles nothing: the session keeps holding the
        delivery under the same tag, so a later DISCARD or LEAVE acts on it.
        An action on an unknown or already-actioned tag, and an action that is
        unspecified or unrecognized, yields no outcome and does not crash the
        stream.

        While access records are on, each request message after the first
        that carries a REPLAY or DISCARD action writes one request-message
        access record listing them (see ``_record_dead_letter_actions``). The
        first message's actions are listed on the stream's opening record.
        """
        Action = ManageDeadLetteredEventsRequest.Action
        position = 0
        async for request in request_iterator:
            # Recorded before any of the message's entries is dispatched: a
            # settle evicts the tag, and with it the dead letter the record
            # describes.
            if position > 0 and common_settings.access_log_enabled:
                cls._record_dead_letter_actions(request, ack_tracker)
            position += 1
            for entry in request.actions:
                outcome = await cls._dispatch_dead_letter_action(
                    entry, channel, ack_tracker, Action
                )
                if outcome is not None:
                    yield outcome

    @staticmethod
    def _record_dead_letter_actions(
        request: ManageDeadLetteredEventsRequest, ack_tracker: AckTracker
    ) -> None:
        """
        Write the access record of one request message's REPLAY and DISCARD
        actions, if it carries any.

        Each listed action carries its delivery tag and, for a dead letter the
        session holds, its origin queue, event type and resource id, decoded
        again from the held message (``DeadLetterConsumer.held_dead_letter``).
        The library writes the record at the message's position in the
        inbound stream, and writes nothing when the call is excluded or
        dropped by the operation filter. The caller checks that access records
        are on first, so nothing is decoded while they are off.
        """
        params = dead_letter_actions_params(
            request.actions,
            held=functools.partial(DeadLetterConsumer.held_dead_letter, ack_tracker),
        )
        if params is not None:
            record_request_message(params)

    @classmethod
    async def _dispatch_dead_letter_action(
        cls,
        entry: ManageDeadLetteredEventsRequest.ActionEntry,
        channel,
        ack_tracker: AckTracker,
        Action,
    ) -> ManageDeadLetteredEventsResponse | None:
        """
        Dispatch one action entry to its handler and map it to an outcome.

        Returns the ``action_outcome``-arm response to stream back, or ``None``
        (skipped without crashing the stream) in two cases: an unknown or
        already-actioned tag, which is a REPLAY whose tag has no cached origin
        queue or an UNKNOWN_TAG result from DISCARD or LEAVE; and an action
        that is ``ACTION_UNSPECIFIED`` or a value this server does not
        recognize, which is logged and not dispatched.
        """
        tag = entry.delivery_tag

        if entry.action == Action.ACTION_REPLAY:
            origin_queue = cls._origin_queue_for_tag(ack_tracker, tag)
            if origin_queue is None:
                logger.warning(
                    "REPLAY for unknown delivery_tag=%s (already actioned?)", tag
                )
                return None
            result = await DeadLetterConsumer.replay(
                channel, ack_tracker, tag, origin_queue
            )
            return cls._outcome_response(
                tag, cls._REPLAY_STATUS_TO_OUTCOME[result.status], result.detail
            )

        if entry.action == Action.ACTION_DISCARD:
            result = await DeadLetterConsumer.discard(ack_tracker, tag)
        elif entry.action == Action.ACTION_LEAVE:
            result = await DeadLetterConsumer.leave(ack_tracker, tag)
        else:
            logger.warning(
                "Received unspecified dead-letter action=%s for delivery_tag=%s",
                entry.action,
                tag,
            )
            return None

        if result.status == ActionStatus.UNKNOWN_TAG:
            return None

        outcome = cls._ACTION_STATUS_TO_OUTCOME[result.status]
        return cls._outcome_response(tag, outcome, result.detail)

    @staticmethod
    def _origin_queue_for_tag(ack_tracker: AckTracker, delivery_tag: int) -> str | None:
        """
        Resolve the origin queue for a REPLAY from the tracker's per-tag cache.

        The origin queue MUST come from the message's ``x-death`` entry, never
        from client input (replay-target invariant in
        ``DeadLetterConsumer.replay``). The browse path decodes each message
        once and caches its ``origin_queue`` in the tracker keyed by
        ``delivery_tag``, so REPLAY recovers the same value without a second
        full decode of the body. Returns ``None`` for an unknown /
        already-actioned tag so the caller can skip without crashing the
        stream.
        """
        return ack_tracker.origin_queue(delivery_tag)

    @staticmethod
    def _outcome_response(
        delivery_tag: int,
        outcome,
        detail: str | None,
    ) -> ManageDeadLetteredEventsResponse:
        action_outcome = ManageDeadLetteredEventsResponse.ActionOutcome(
            delivery_tag=delivery_tag,
            outcome=outcome,
            detail=detail or "",
        )
        return ManageDeadLetteredEventsResponse(action_outcome=action_outcome)
