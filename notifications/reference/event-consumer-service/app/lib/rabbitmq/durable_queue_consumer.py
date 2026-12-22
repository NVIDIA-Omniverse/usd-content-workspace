# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The durable queue consumer, composed from its consume and update mixins.

``DurableQueueConsumer`` carries the durable queue's create (and attach, with
their attribution log lines), get and delete. It is composed with
``DurableConsume`` (``app/lib/rabbitmq/durable_consume.py``: the two durable
consume paths, ``authorize_consume`` and the stream's refusal signal) and
``DurableUpdate`` (``app/lib/rabbitmq/durable_update.py``: the filter update,
UpdateDurableQueue) over ``RabbitMQBase``. The class is defined here, so every
importer reaches all of its operations, the consume and update sides included,
through this module.
"""

import logging
import uuid

import aio_pika
from aio_pika.abc import AbstractQueue
from notification_common.auth import principal_id
from notification_common.config.auth_settings import auth_settings

from app.lib.models.filter_group import FilterGroup
from app.lib.permissions import permissions
from app.lib.queue_ids import validate_queue_id
from app.lib.queue_names import NO_PRINCIPAL
from app.lib.rabbitmq.durable_consume import DurableConsume
from app.lib.rabbitmq.durable_update import DurableUpdate
from app.lib.rabbitmq.rabbitmq_base import RabbitMQBase

logger = logging.getLogger(__name__)


class DurableQueueConsumer(DurableConsume, DurableUpdate, RabbitMQBase):
    """
    Class for consuming from a durable queue in rabbitmq.
    """

    @classmethod
    async def get_queue(cls, channel, queue_id: str) -> AbstractQueue:
        """
        Resolve a durable queue id to its broker queue, validating the id.

        This is where the ``QUEUE_ID_PATTERN`` bound is actually enforced
        for every operation on an EXISTING durable queue. Consume, consume
        with acks, update, and delete all reach the broker through this one
        method, so validating here makes "no over-long id ever becomes a
        broker name" a property of the code rather than a claim about an
        enumerated list of call sites that a future surface could quietly
        fall off. ``create_queue`` is the only other door, and it validates
        directly. Each of those operations also validates before its
        permission check, so the check names a well-formed id; this method
        stays the backstop that does not depend on that.

        The check deliberately lives in this subclass rather than in
        ``RabbitMQBase.get_queue``: the non-durable reconnect path uses the
        base method with an id that is a reconnect token, which has its own,
        deliberately wider constraint in ``validate_reconnect_token`` and
        must NOT be held to the durable-id character pattern (an
        unrecognised token has to reach the lookup and fail as "queue not
        found").

        :param channel: The channel to declare the queue on.
        :param queue_id: The durable queue id to resolve.

        :raises UnprocessableError: If the id fails ``QUEUE_ID_PATTERN``.
        """
        validate_queue_id(queue_id)
        return await super().get_queue(channel, queue_id)

    @classmethod
    async def create_queue(
        cls, filter_groups: list[FilterGroup], queue_id: str | None = None
    ) -> tuple[str, bool]:
        """
        Creates a durable queue that will immediately start receiving any
        published messages for the event type.

        When ``queue_id`` is omitted, a server-side uuid4 is minted and a
        new queue is always created. When ``queue_id`` is supplied, the
        call is idempotent (ensure-exists): if a queue with that id
        already exists it is returned unchanged, with its existing
        bindings and regardless of who created it; otherwise it is
        created. Queue ids are therefore a deployment-wide namespace.

        The create gate runs before anything looks at the broker, and it is
        the same check whether the id turns out to exist or not. With
        per-queue authorization off it asks only whether the caller may
        create durable queues at all, so any such caller attaches to an
        existing id. With it on, the check names the queue, so a caller
        attaches to (or creates) only an id a policy grants it, and a refused
        caller cannot tell whether the queue exists. A server-assigned id is
        minted before the gate and checked like a supplied one.

        The returned queue_id must be passed in to the consume method
        every time this client wants to consume events.

        :param filter_groups: The types of events to consume.
        :param queue_id: Optional client-supplied queue id. When omitted a
            server-side uuid4 is generated.

        :return: A tuple of (queue_id, created) where ``created`` is True
            when this call declared/bound the queue and False when an
            existing queue with the supplied id was found.
        """
        if queue_id is not None:
            validate_queue_id(queue_id)

        # The principal is needed here as a *value*: it is the attribution
        # carried by the create/attach log lines below. It is resolved BEFORE
        # the permissions round trip and any broker work, not at the log line
        # at the end, so that the one thing that can fail here -- the caller's
        # own credential -- fails as a pre-flight 401 with no side effects,
        # instead of after the queue has already been declared and bound.
        #
        # This is a cached read that can still raise; what it reports when it
        # does depends on the configured principal_source, stated once in
        # ``app.lib.auth.authenticate``'s docstring. The ordering stands under
        # every source -- nothing above it has a side effect to undo.
        principal = await cls._resolve_principal()

        # A server-assigned id is minted here, before the gate, so the gate
        # can name the exact queue this call then creates: with per-queue
        # authorization on, "creating queue X needs create on X" holds for
        # every create, and only a grant covering every queue lets a caller
        # create a queue whose id it does not choose.
        server_assigned = queue_id is None
        if server_assigned:
            queue_id = str(uuid.uuid4())

        # Before the channel checkout and the existence probe below, so a
        # refused create takes nothing, never learns whether the id exists,
        # and writes neither the created nor the attached line.
        await permissions.raise_if_cant_create_durable_queue(
            queue_id, server_assigned=server_assigned
        )

        async with cls.connector.get_channel(durable_pool=True) as channel:
            if server_assigned:
                # A fresh uuid4 names no existing queue, so there is nothing
                # to probe for: create it outright.
                _, queue = await cls._create_queue(
                    channel, filter_groups, True, queue_id=queue_id
                )
                cls._log_queue_created(queue_id, queue.name, principal)
                return queue_id, True

            # Lightweight passive existence probe for the ensure-exists
            # path. Unlike _assert_queue_exists, this does a single
            # declare_queue(passive=True) with NO retry/sleep loop: on a
            # fresh create a miss is the normal case, so the broker-restart
            # retry rationale does not apply and the loop would add latency
            # to every create-new call.
            #
            # robust=False prevents aio_pika's RobustChannel from caching
            # the passive queue reference (see _assert_queue_exists), and
            # the probe runs on a temporary channel so a ChannelClosed miss
            # does not poison the pool channel used for the declare/bind
            # below.
            name = await cls._queue_name(queue_id)
            try:
                async with cls.connector.get_temporary_channel() as temp_channel:
                    await temp_channel.declare_queue(
                        name,
                        passive=True,
                        robust=False,
                    )
                # The queue already exists; return without declaring or
                # binding.
                cls._log_queue_attached(queue_id, principal)
                return queue_id, False
            except aio_pika.exceptions.ChannelClosed:
                # Not found: fall through to create below.
                pass

            # The check-then-create race here is benign: declare_queue and
            # queue.bind are both idempotent for matching arguments, so
            # concurrent racers converge on the same queue. ``created`` is
            # best-effort — two racers may both report True. Accepted
            # limitation: two concurrent creates with the same id but
            # different filter_groups may union their bindings;
            # UpdateDurableQueue is the path for deterministic binding
            # changes. With the management API switch on it removes such a
            # union: it diffs against the bindings the broker reports and
            # leaves exactly its own filters. With the switch off it unbinds
            # only the keys the client's current_filter_groups names, so a
            # union survives unless the client names the other racer's
            # filters; deleting and re-creating the queue clears it.
            _, queue = await cls._create_queue(
                channel, filter_groups, True, queue_id=queue_id
            )
            cls._log_queue_created(queue_id, queue.name, principal)
            return queue_id, True

    @staticmethod
    async def _resolve_principal() -> str:
        """
        Name the principal making this request, for the create log line and,
        through ``_resolve_consumer_principal``, for a durable consume
        stream's refusal log lines.

        Obtaining that name is the primary purpose of this call, and it is
        why ``create_queue`` makes it before it does anything with a side
        effect: the value is needed either way, and taking it first means a
        failure to produce it costs nothing. The transport-level resolution
        and the entry point's ``authenticate`` have both already resolved the
        token, so on the ordinary path this is a cached read -- one that can
        still raise, on the terms ``app.lib.auth.authenticate``'s docstring
        states for every in-request resolution.

        :return: The caller's principal id, or ``authn-disabled`` when
            authentication is off and there is no token to name one.

        :raises AuthenticationError: If the request's token is no longer
            usable.
        """
        if not auth_settings.authentication_enabled():
            return NO_PRINCIPAL

        principal = await principal_id.principal_id()
        return principal if principal is not None else NO_PRINCIPAL

    @staticmethod
    def _log_queue_created(queue_id: str, name: str, principal: str) -> None:
        """
        Record which principal created a durable queue, for operator triage.

        A broker queue name carries nothing about its creator, so this line is
        the only place the pair is written down: an operator looking at a queue
        in the broker finds who asked for it by searching the service logs for
        this line. It is emitted only for a queue this call actually declared;
        the ensure-exists path, where the queue belongs to whoever created it
        first, has its own line -- see ``_log_queue_attached``.

        The principal is passed in, resolved by ``create_queue`` before any of
        the work this line reports on. Reading it here instead would put a
        credential check after the queue exists: an in-request resolution
        raises on the terms ``app.lib.auth.authenticate``'s docstring states,
        and the stretch of work between that pre-flight resolution and this
        line -- the permissions round trip, the channel checkout, the
        existence probe and the declare-and-bind -- can outlast even the
        derived cache lifetime, so the raise would fail a create that had
        already happened.

        :param queue_id: The client-facing id of the queue just created.
        :param name: The broker queue name derived from that id.
        :param principal: The resolved creator, from ``_resolve_principal``.
        """
        logger.info(
            "Durable queue created: id=%s name=%s principal=%s",
            queue_id,
            name,
            principal,
        )

    @staticmethod
    def _log_queue_attached(queue_id: str, principal: str) -> None:
        """
        Record a create call that attached to a queue somebody else had
        already created.

        Queue ids are a deployment-wide namespace and ensure-exists is
        silent about it: the caller gets ``created: false`` and a working
        queue whether it is re-creating its own queue after a restart or has
        collided with another client's id. With per-queue authorization on,
        only a caller granted create on that id gets this far, so a collision
        here is between principals the policy lets share the queue. Only the
        service sees both sides, so this line is where an operator finds out
        that a queue has more than one principal creating against it -- the
        pairing that ``_log_queue_created`` records for the first caller,
        continued for every one after it. It is written only after the create
        gate has allowed the call.

        The broker name is deliberately absent: it is a pure function of the
        id, ``_log_queue_created`` already spells it out for this queue, and
        this branch has done nothing to it.

        :param queue_id: The client-supplied id that already existed.
        :param principal: The caller, from ``_resolve_principal``.
        """
        logger.info(
            "Durable queue attached (existing): id=%s principal=%s",
            queue_id,
            principal,
        )

    @classmethod
    async def delete_queue(cls, queue_id: str) -> None:
        """
        Deletes a durable queue

        The id is validated and the delete gate run before the channel
        checkout, so a refused delete takes nothing and is refused whether or
        not the queue exists.
        """
        validate_queue_id(queue_id)
        await permissions.raise_if_cant_delete_durable_queue(queue_id)

        async with cls.connector.get_channel(durable_pool=True) as channel:
            queue = await cls.get_queue(channel, queue_id)

            logger.info(f"Deleting durable queue: {queue.name}")
            await queue.delete(if_unused=False, if_empty=False)
            logger.info(f"Durable queue deleted successfully: {queue.name}")
