# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The filter update of ``DurableQueueConsumer`` (UpdateDurableQueue).

``DurableUpdate`` holds ``update_queue`` and its error type,
``QueueBindingsUnreadableError``. It is a mixin composed into
``DurableQueueConsumer`` in ``app/lib/rabbitmq/durable_queue_consumer.py``.

The update has two modes, chosen by the ``rabbitmq_management_enabled``
setting (off by default):

- **On:** the update replaces the queue's filters. It diffs the new filters
  against the bindings the broker reports through its management API, and the
  client's ``current_filter_groups`` is ignored.
- **Off:** the update diffs the client's ``current_filter_groups`` (its record
  of the queue's filters) against ``new_filter_groups``, with the same per-key
  rule the non-durable filter update uses, and never contacts the management
  API.
"""

import logging

from notification_common.errors.errors import (
    ClientFacingServerError,
    NotificationBaseException,
    UnprocessableError,
)

from app.config import settings
from app.lib.binding_keys import binding_keys_from_filters
from app.lib.models.filter_group import FilterGroup
from app.lib.permissions import permissions
from app.lib.queue_ids import validate_queue_id
from app.lib.rabbitmq.management_api import (
    ManagementApiReadError,
    read_queue_binding_keys,
)

# Lines moved out of durable_queue_consumer keep its logger name, the name
# operators filter the durable consumer's lines on.
logger = logging.getLogger("app.lib.rabbitmq.durable_queue_consumer")


class QueueBindingsUnreadableError(ClientFacingServerError):
    """
    UpdateDurableQueue could not read the queue's current bindings, so it
    changed nothing.

    Raised only by ``DurableUpdate.update_queue``, and only while the
    management API switch is on: it reads the bindings before it binds or
    unbinds anything; that ordering is what makes "nothing was changed" true,
    and it is why the client is told to retry. It keeps the 500 status of its
    base (gRPC ``INTERNAL``) rather than 503, which this service reserves for
    capacity shedding.

    The cause from ``ManagementApiReadError`` goes to the log-only
    ``internal_message``; the client gets generic guidance. It is already free
    of the password and of any URL carrying credentials.
    NotificationBaseException is called directly because
    ClientFacingServerError.__init__ accepts no ``internal_message``; the
    "Internal Server Error: " prefix is restated because that is exactly what
    it would have added.
    """

    def __init__(self, cause: str):
        NotificationBaseException.__init__(
            self,
            "Internal Server Error: The service could not read the queue's "
            "current filters from the message broker, so nothing was changed. "
            "Retry the update.",
            internal_message=f"bindings read failed: {cause}",
        )


class DurableUpdate:
    """
    The filter update of ``DurableQueueConsumer``, which is composed from it.

    It reaches that class's validating ``get_queue`` and ``RabbitMQBase``'s
    ``connector``, ``_queue_name``, ``_binding_key_changes`` and
    ``_apply_binding_changes`` through ``cls``.
    """

    @classmethod
    async def update_queue(
        cls,
        queue_id: str,
        new_filter_groups: list[FilterGroup],
        *,
        current_filter_groups: list[FilterGroup],
    ) -> None:
        """
        Move a durable queue's filters to ``new_filter_groups``.

        What the move starts from depends on the ``rabbitmq_management_enabled``
        setting:

        - **On:** the queue's argument-less bindings to the events exchange
          become exactly the binding keys ``new_filter_groups`` derives,
          whatever the queue was bound to before, so the queue receives
          exactly the events those filters select. The diff is against the
          bindings the broker reports through its management API
          (``read_queue_binding_keys``); ``current_filter_groups`` is
          ignored. That is what removes a binding the client has forgotten
          about, including one a concurrent create added (see
          ``create_queue``).
        - **Off:** ``current_filter_groups`` is trusted as the client's record
          of the queue's filters. The keys only ``new_filter_groups`` derives
          are bound, and the keys only ``current_filter_groups`` derives are
          unbound, per binding key (``RabbitMQBase._binding_key_changes``). A
          binding the queue holds that ``current_filter_groups`` does not name
          stays in place, and naming a key the queue does not hold unbinds
          nothing. The management API is never contacted.

        In both modes, repeating the call with the same request changes
        nothing, and messages already in the queue stay there.

        - The id is validated and the update gate is run first, in that
          order, so a malformed id or a refused caller is refused before the
          management API or the broker is contacted. The gate is checked
          under ``create-durable-queues``; with per-queue authorization on it
          names this queue.
        - On: an empty ``new_filter_groups`` is refused next, as create
          refuses one: a queue without bindings receives nothing. Off: it is
          accepted, and the update then only unbinds the keys
          ``current_filter_groups`` derives.
        - The keys are derived before anything else is contacted, so a group
          whose key cannot be derived (in either list, when off) is refused
          with the queue unchanged.
        - On: the bindings are read before a durable-pool channel is checked
          out, so no pool channel is held across the HTTP read (up to 6.5 s).
          The broker name read is ``_queue_name(queue_id)``, the same name
          ``get_queue`` resolves. If the read fails, nothing has been changed
          and no channel was taken, and the update fails as
          :class:`QueueBindingsUnreadableError`. This holds for an unknown id
          too: with the management API down, an id that names no queue is
          ``INTERNAL`` rather than ``NOT_FOUND``. With the API up, the listing
          for a missing queue is empty, and the ``get_queue`` that follows
          reports ``NOT_FOUND``. Off: an unknown id is ``NOT_FOUND``.
        - Missing keys are bound before obsolete keys are unbound, so an
          update that fails partway never takes away a key the new set wants
          that was already bound: the queue holds every key it held plus the
          new keys bound so far, or every new key plus the obsolete keys not
          yet unbound. On, the next update diffs against the broker again and
          leaves exactly its own set; off, the next update with the same
          request finishes the move.
        - Concurrent updates of one queue are not serialized. Two of them can
          leave a blend of both; on, the next update leaves exactly its own
          filters.
        - On: bindings that carry arguments are never created by the service
          and are left in place (the reader logs them).

        :param queue_id: The client-facing id of the durable queue.
        :param new_filter_groups: The complete filter set the queue should
            have afterwards.
        :param current_filter_groups: The client's record of the queue's
            filters. Used only while the management API switch is off;
            ignored while it is on.

        :raises UnprocessableError: If the id is malformed, or, with the
            switch on, ``new_filter_groups`` is empty.
        :raises AuthorizationError: If the caller may not update this queue.
        :raises QueueNotFoundError: If no queue has this id.
        :raises QueueBindingsUnreadableError: With the switch on, if the
            queue's current bindings could not be read; the queue is
            unchanged.
        """
        # Validated here as well as in get_queue, because the gate names the
        # queue and, with the switch on, the name is built and sent to the
        # management API before get_queue runs.
        validate_queue_id(queue_id)

        # Before the bindings read and the channel checkout, so a refused
        # update contacts neither the management API nor the broker.
        await permissions.raise_if_cant_update_durable_queue(queue_id)

        if settings.settings.rabbitmq_management_enabled:
            keys_to_bind, keys_to_unbind = await cls._replace_from_broker_bindings(
                queue_id, new_filter_groups
            )
        else:
            keys_to_bind, keys_to_unbind = await cls._move_from_client_record(
                queue_id, current_filter_groups, new_filter_groups
            )

        # Counts only: the filter groups carry the client's resource ids,
        # which do not belong in an INFO log line.
        logger.info(
            "Durable queue filters updated: id=%s bound=%d unbound=%d",
            queue_id,
            len(keys_to_bind),
            len(keys_to_unbind),
        )

    @classmethod
    async def _replace_from_broker_bindings(
        cls, queue_id: str, new_filter_groups: list[FilterGroup]
    ) -> tuple[list[str], list[str]]:
        """
        The update with the management API switch on: replace the queue's
        bindings with the keys ``new_filter_groups`` derives, diffing against
        the bindings the broker reports. See ``update_queue``.

        :return: The keys bound and the keys unbound, in that order.
        """
        if not new_filter_groups:
            raise UnprocessableError(
                "new_filter_groups must contain at least one filter group: a "
                "durable queue cannot consume events without any filters"
            )

        desired_keys = binding_keys_from_filters(new_filter_groups)

        try:
            actual_keys = await read_queue_binding_keys(await cls._queue_name(queue_id))
        except ManagementApiReadError as exc:
            raise QueueBindingsUnreadableError(str(exc)) from exc

        async with cls.connector.get_channel(durable_pool=True) as channel:
            queue = await cls.get_queue(channel, queue_id)

            desired_key_set = set(desired_keys)
            # dict.fromkeys de-duplicates in first-seen order, so the binds are
            # issued in the order the filters derive them.
            keys_to_bind = list(
                dict.fromkeys(key for key in desired_keys if key not in actual_keys)
            )
            keys_to_unbind = sorted(actual_keys - desired_key_set)

            await cls._apply_binding_changes(
                channel, queue, keys_to_bind, keys_to_unbind
            )

        return keys_to_bind, keys_to_unbind

    @classmethod
    async def _move_from_client_record(
        cls,
        queue_id: str,
        current_filter_groups: list[FilterGroup],
        new_filter_groups: list[FilterGroup],
    ) -> tuple[list[str], list[str]]:
        """
        The update with the management API switch off: move the queue's
        bindings from the keys ``current_filter_groups`` derives to the keys
        ``new_filter_groups`` derives, trusting the client's record. See
        ``update_queue``.

        :return: The keys bound and the keys unbound, in that order.
        """
        # Both sides' keys are derived before the channel checkout, so a group
        # whose key cannot be derived is refused before the broker is
        # contacted.
        keys_to_bind, keys_to_unbind = cls._binding_key_changes(
            current_filter_groups, new_filter_groups
        )

        async with cls.connector.get_channel(durable_pool=True) as channel:
            queue = await cls.get_queue(channel, queue_id)
            await cls._apply_binding_changes(
                channel, queue, keys_to_bind, keys_to_unbind
            )

        return keys_to_bind, keys_to_unbind
