# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Queue lookup, declaration and binding, and the base of every consumer.

``RabbitMQBase`` carries the queue lookup, declaration and binding. It is
composed from five mixins in sibling modules: ``DelayedAckLoop`` and
``ClientAckLoop`` (the two consume loops), ``DeliveryAuthorization`` (the
per-delivery parse and authorization step), ``ConsumerLifecycle`` (the
consumer's start and cleanup) and ``ConsumerLiveness`` (the idle liveness
check). The class is defined here, so every importer and every subclass reaches
all of its helpers through this module.
"""

import asyncio
import logging
import uuid
from abc import ABC

import aio_pika
from aio_pika.abc import AbstractQueue
from notification_common.errors.errors import (
    QueueNotFoundError,
    UnprocessableError,
)
from notification_common.rabbitmq.rabbitmq_connector import RabbitMQConnector

from app.lib.binding_keys import binding_keys_from_filters
from app.lib.models.filter_group import FilterGroup
from app.lib.queue_names import (
    QUEUE_NAME_PREFIX,
    redact_queue_name,
    redact_reconnect_token,
)
from app.lib.rabbitmq.client_ack_loop import ClientAckLoop
from app.lib.rabbitmq.consumer_lifecycle import ConsumerLifecycle
from app.lib.rabbitmq.consumer_liveness import ConsumerLiveness
from app.lib.rabbitmq.delayed_ack_loop import DelayedAckLoop
from app.lib.rabbitmq.delivery_authorization import DeliveryAuthorization
from app.lib.rabbitmq.event_consumer_connector import EventConsumerConnector
from app.lib.rabbitmq.stream_queue_shape import stream_queue_arguments

logger = logging.getLogger(__name__)


rabbitmq_connector: RabbitMQConnector = EventConsumerConnector()


class RabbitMQBase(
    DelayedAckLoop,
    ClientAckLoop,
    DeliveryAuthorization,
    ConsumerLifecycle,
    ConsumerLiveness,
    ABC,
):
    """
    Abstract base class for rabbitmq consumer clients.

    The class carries the queue lookup, declaration and binding, and is
    composed from the two consume loops (``DelayedAckLoop``, ``ClientAckLoop``),
    the delivery parse and authorization step (``DeliveryAuthorization``), the
    consumer's start and cleanup (``ConsumerLifecycle``) and the liveness check
    (``ConsumerLiveness``), each in its own module under ``app/lib/rabbitmq/``.

    This module creates an instance, and it is that instance that should be
    imported in other modules.
    """

    connector: RabbitMQConnector = rabbitmq_connector

    _QUEUE_EXISTS_RETRIES = 3
    _QUEUE_EXISTS_RETRY_DELAY_S = 1

    @classmethod
    async def get_queue(cls, channel, queue_id: str) -> AbstractQueue:
        queue_name = await cls._queue_name(queue_id)

        # This is the LOOKUP path, so `queue_id` is client input -- on the
        # non-durable reconnect path it is the token straight off the wire --
        # and nothing here has established that it names a real queue. That
        # costs the rendering nothing: `redact_queue_name` decides by the
        # name's SHAPE and always hashes the id it finds, so a client that
        # presented `sha256-<12 hex>` as its token is recorded under the
        # digest of that value, not under the value itself.
        log_name = redact_queue_name(queue_name)

        # Check existence with a temporary channel first
        # because pool channels may have the queue cached
        # due to the way aio_pika works.
        await cls._assert_queue_exists(queue_name)

        # Both calls use robust=False to prevent aio_pika's
        # RobustChannel from storing passive queue references
        # in _queues. Without this, a RabbitMQ restart causes
        # an infinite reconnect loop (see robust=False comment
        # in _assert_queue_exists).
        try:
            return await channel.declare_queue(  # type: ignore
                queue_name,
                passive=True,
                robust=False,
            )
        except aio_pika.exceptions.ChannelClosed:
            raise QueueNotFoundError(queue_name=log_name)

    @classmethod
    async def _assert_queue_exists(cls, queue_name: str) -> None:
        """
        Verify a queue exists on RabbitMQ using a temporary
        channel.

        Retries a few times to handle the brief window after
        a broker restart where durable queues -- both API
        classes are declared broker-durable -- may not yet be
        available while RabbitMQ is still loading the metadata
        store from disk.

        Uses robust=False so that aio_pika's RobustChannel
        does not store the passive queue reference in its
        internal _queues dict. Without this, on reconnection
        after a RabbitMQ restart, RobustConnection tries to
        restore these passive references by sending
        queue_declare(passive=True). For non-durable queues
        that no longer exist, this returns NOT_FOUND and
        kills the entire connection in an infinite reconnect
        loop.

        The retry log line and the not-found error name the queue, and a
        non-durable name embeds the stream's reconnect token, so the name is
        redacted here for both. Deciding by the name's shape is safe on
        every path into this method, including the lookup path where the name
        was built from an id the broker has not confirmed:
        ``redact_queue_name`` always hashes the id it finds.

        :param queue_name: The broker queue name to assert, verbatim, as it
            must be sent to the broker.
        """
        log_name = redact_queue_name(queue_name)
        last = cls._QUEUE_EXISTS_RETRIES - 1
        for attempt in range(cls._QUEUE_EXISTS_RETRIES):
            try:
                async with cls.connector.get_temporary_channel() as temp_channel:
                    await temp_channel.declare_queue(
                        queue_name,
                        passive=True,
                        robust=False,
                    )
                    return
            except aio_pika.exceptions.ChannelClosed:
                if attempt == last:
                    raise QueueNotFoundError(queue_name=log_name)
                logger.debug(
                    "Queue '%s' not found on attempt " "%d, retrying in %ds",
                    log_name,
                    attempt + 1,
                    cls._QUEUE_EXISTS_RETRY_DELAY_S,
                )
                await asyncio.sleep(cls._QUEUE_EXISTS_RETRY_DELAY_S)

    @classmethod
    async def _create_queue(
        cls,
        channel,
        filter_groups: list[FilterGroup],
        durable: bool,
        queue_id: str | None = None,
    ) -> tuple[str, AbstractQueue]:
        """
        Declare a stream queue, bind it to the event exchange and return it.

        ``durable`` selects the queue's API class, not the broker's ``durable``
        flag; see :mod:`app.lib.rabbitmq.stream_queue_shape`.
        """
        if not filter_groups:
            raise UnprocessableError("Cannot consume events without any filters")

        keys = binding_keys_from_filters(filter_groups)

        # Use the queue_id the caller passes; otherwise mint a server-side
        # uuid4. The durable caller always passes one -- the client's id, or
        # one it minted itself so its permission check could name the queue
        # -- so this mint serves the non-durable caller.
        queue_id = queue_id if queue_id is not None else str(uuid.uuid4())
        name = await cls._queue_name(queue_id)

        # A non-durable queue's id is the reconnect token the client is
        # about to be handed, so neither it nor the name derived from it can
        # be written down. A durable id is an ordinary identifier and is
        # logged verbatim, which is what an operator needs to find the queue
        # in the broker.
        #
        # The name is rendered by `redact_queue_name`, exactly as on the
        # lookup path: one rule, keyed on the name's shape, everywhere. The
        # id beside it is rendered to match -- redacted iff the name was.
        log_name = redact_queue_name(name)
        redacted = log_name != name
        log_queue_id = redact_reconnect_token(queue_id) if redacted else queue_id

        creation_log_message = "durable" if durable else "non-durable"
        creation_log_message = (
            f"Creating {creation_log_message} "
            f"queue with id {log_queue_id} and name {log_name}"
        )
        if not durable:
            logger.debug(creation_log_message)
        else:
            # A count, not the groups: they carry the client's resource ids
            # (folder paths), which do not belong in an INFO log line.
            logger.info(f"{creation_log_message}: filter_groups={len(filter_groups)}")

        # Both classes are broker-durable, non-exclusive: see stream_queue_shape.
        # robust=False prevents aio_pika's RobustChannel from storing
        # a reference in its internal _queues dict. Without this, channel
        # recovery re-declares every queue that was ever created through
        # the channel — even ones that were already deleted — because
        # queue.delete() does not remove the _queues entry.
        queue = await channel.declare_queue(  # type: ignore
            name,
            arguments=stream_queue_arguments(durable),  # type: ignore
            durable=True,
            robust=False,
        )
        exchange = await cls.connector.get_exchange(channel)

        for binding_key in keys:
            await queue.bind(exchange, binding_key)

        # A count, not the keys: each key segment is a short hash of a path
        # segment, which a list of candidate names can reverse.
        logger.debug(f"Queue {log_name} bound to exchange with {len(keys)} bindings")

        return str(queue_id), queue

    @classmethod
    async def _update_bindings(
        cls,
        channel,
        queue: AbstractQueue,
        current_filter_groups: list[FilterGroup],
        new_filter_groups: list[FilterGroup],
    ) -> None:
        """
        Move the queue's bindings from the current filter groups to the new ones.

        The current filter groups are the caller's record of what the queue is
        bound to; this method trusts that record and does not look at the
        broker. Its caller is the non-durable filter update, which passes the
        previous filter groups its client sent. The durable update does not
        come through here: with the management API switch off it derives the
        keys before it checks out a channel, which this method, handed a
        channel already, cannot do; it applies the same rule through
        ``_binding_key_changes`` (``DurableQueueConsumer.update_queue``). With
        the switch on it diffs against the bindings the broker reports.

        Both sides' keys are derived before any broker call, so a group whose
        key cannot be derived rejects the update before the queue changes.
        """
        keys_to_bind, keys_to_unbind = cls._binding_key_changes(
            current_filter_groups, new_filter_groups
        )

        await cls._apply_binding_changes(channel, queue, keys_to_bind, keys_to_unbind)

    @staticmethod
    def _binding_key_changes(
        current_filter_groups: list[FilterGroup],
        new_filter_groups: list[FilterGroup],
    ) -> tuple[list[str], list[str]]:
        """
        Diff a client's record of a queue's filters against its new filters.

        This is the one rule for an update that trusts the client's record of
        what the queue is bound to: the non-durable filter update
        (``_update_bindings``) and the durable update with the management API
        switch off both use it. It is pure: it derives both sides' keys and
        contacts nothing.

        - The diff is per binding key: a key both sides derive is never
          touched, however the filters are grouped.
        - Both sides' keys are derived before the result is returned, so a
          group whose key cannot be derived raises before the caller makes any
          broker call.

        A diff by filter group or by filter would unbind keys the new set still
        wants, because different groups and different filters can derive the
        same key (event types are case-folded, trailing slashes are dropped,
        and a blank lazy filter derives the same key as a group without
        filters).

        :param current_filter_groups: The caller's record of the queue's
            filters.
        :param new_filter_groups: The filters the queue should have afterwards.

        :return: The keys to bind and the keys to unbind, each de-duplicated in
            first-seen order, so the broker calls are deterministic and no key
            is bound or unbound twice.
        """
        current_keys = binding_keys_from_filters(current_filter_groups)
        new_keys = binding_keys_from_filters(new_filter_groups)

        current_key_set = set(current_keys)
        new_key_set = set(new_keys)

        # dict.fromkeys de-duplicates in first-seen order.
        keys_to_bind = list(
            dict.fromkeys(key for key in new_keys if key not in current_key_set)
        )
        keys_to_unbind = list(
            dict.fromkeys(key for key in current_keys if key not in new_key_set)
        )

        return keys_to_bind, keys_to_unbind

    @classmethod
    async def _apply_binding_changes(
        cls,
        channel,
        queue: AbstractQueue,
        keys_to_bind: list[str],
        keys_to_unbind: list[str],
    ) -> None:
        """
        Bind and unbind the given routing keys on the events exchange.

        - Bindings here carry no arguments, so the routing key alone
          identifies one; passing arguments to bind would break the diff
          every caller makes by routing key.
        - New keys are bound before stale keys are unbound, so a call that
          fails partway never takes away a key the new set wants that was
          already bound: the queue holds every key it held plus the new keys
          bound so far, or every new key plus the stale keys not yet unbound.
          The caller's next update reconciles it.
        - When both lists are empty, no broker call is made, not even the
          exchange lookup.

        :param keys_to_bind: Keys to bind, in the order to bind them, with no
            duplicates.
        :param keys_to_unbind: Keys to unbind, in the order to unbind them,
            with no duplicates.
        """
        if not keys_to_bind and not keys_to_unbind:
            return

        # Counts, not the keys, for the reason given where a queue is bound.
        logger.debug(
            "Updating bindings. "
            f"Adding {len(keys_to_bind)}, and removing {len(keys_to_unbind)}."
        )

        exchange = await cls.connector.get_exchange(channel)

        for binding_key in keys_to_bind:
            await queue.bind(exchange, binding_key)

        for binding_key in keys_to_unbind:
            await queue.unbind(exchange, binding_key)

    @staticmethod
    async def _queue_name(queue_id) -> str:
        """
        Map a queue id onto its broker queue name.

        The name is derived from the queue id alone, so the same id always
        resolves to the same broker queue no matter who asks. Nothing about
        the caller's identity is mixed in: a broker name is immutable once
        declared, so deriving it from an identity string would let any
        change to that string (a different principal-id claim, an identity
        provider migration, a re-created service account) silently orphan
        every queue the client owns.

        It stays a coroutine because subclasses override it, callers await
        it on the lookup path, and the tests patch it as an async mock.
        """
        return f"{QUEUE_NAME_PREFIX}:{queue_id}"
