# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
from enum import StrEnum

from notification_common.config.common_settings import common_settings
from notification_common.errors.errors import AuthorizationError
from notification_common.permissions import permissions_client
from notification_common.permissions.models import Resource
from notification_common.storage.event_types import (
    STORAGE_CREATED,
    STORAGE_DELETED,
    STORAGE_DIR_DELETED,
    STORAGE_DIR_CREATED,
    STORAGE_EVENTS,
    is_storage_event,
)

from app.config import settings
from app.config.settings import event_permissions_config
from app.lib.permissions.actions import (
    CONSUME_DURABLE_QUEUES,
    CREATE_DURABLE_QUEUES,
    DELETE_DURABLE_QUEUES,
    CONSUME_STORAGE_CREATE_EVENTS,
    CONSUME_STORAGE_DELETE_EVENTS,
    INSPECT_AND_REPLAY_ALL_DLQ,
)
from app.lib.permissions.storage_permissions.storage_permissions import (
    can_access_created_event,
    can_access_deleted_event,
    can_access_dir_created_event,
    can_access_dir_deleted_event,
)

logger = logging.getLogger(__name__)

# Folder events are authorized by the same actions as file events, because
# creating or deleting a folder is a storage create or delete.
_DURABLE_STORAGE_EVENT_ACTIONS: dict[str, str] = {
    STORAGE_CREATED: CONSUME_STORAGE_CREATE_EVENTS,
    STORAGE_DIR_CREATED: CONSUME_STORAGE_CREATE_EVENTS,
    STORAGE_DELETED: CONSUME_STORAGE_DELETE_EVENTS,
    STORAGE_DIR_DELETED: CONSUME_STORAGE_DELETE_EVENTS,
}


# The Cedar resource type a per-queue durable-queue check names. It must stay a
# plain Cedar identifier: no "-", and no "Namespace::Type" form, because the
# permission service splits a stored policy's resource scope on its first
# "::", so a namespaced type would never match the policies written for it.
# The operator docs register every resource type this module sends
# (DurableQueue here, EventResourceId in can_do_something_event_specific)
# together, so a new type must be added to that registration step too.
DURABLE_QUEUE_RESOURCE_TYPE = "DurableQueue"


# The durable-queue gates below make exactly one Permissions API check each.
#
# With ``per_queue_permissions_enabled`` off (the default) that check carries
# no resource, so the answer is "may this principal do this to durable queues
# at all", and neither the request nor the refusal message names a queue. The
# off-mode request and messages are a compatibility surface: a deployment
# that has not opted in must see no difference.
#
# With it on, the same action is checked with ``DurableQueue::"<queue_id>"`` as
# the resource. A policy that names that queue applies to it, and a policy
# that leaves ``resource`` unconstrained (every grant written for the coarse
# check) applies to every queue, which is how an "all queues" grant is
# written. The per-queue check replaces the coarse one rather than adding a
# second: a separate no-resource check could only be met by an
# unconstrained grant, which would then satisfy every per-queue check too.
#
# Each caller validates the id against QUEUE_ID_PATTERN before calling, so the
# id quoted in a refusal is at most 200 characters of [A-Za-z0-9._-]. Durable
# ids are logged verbatim by design, and the refusal is logged at ERROR.
#
# The switch is read from ``settings.settings`` on every call rather than
# captured at import, so whatever replaces that settings object is honored.


async def raise_if_cant_consume_durable(queue_id: str) -> bool:
    """
    Refuse a consume from the durable queue ``queue_id`` unless permitted.

    :param queue_id: The validated id of the queue about to be consumed.

    :raises AuthorizationError: If the principal may not consume from it.
    """
    if not _per_queue_permissions_enabled():
        return await _can_or_raise(
            CONSUME_DURABLE_QUEUES, "Not allowed to consume from durable queue"
        )

    return await _can_or_raise(
        CONSUME_DURABLE_QUEUES,
        f"Not allowed to consume from durable queue '{queue_id}'",
        resource=_durable_queue_resource(queue_id),
    )


async def raise_if_cant_inspect_and_replay_all_dlq():
    # Deployment-wide in both modes: the action is an operator's view of
    # every queue's dead letters, and a replay's target comes from the
    # message's own x-death header, never from the caller.
    return await _can_or_raise(
        INSPECT_AND_REPLAY_ALL_DLQ,
        "Not allowed to inspect and replay dead-lettered messages",
    )


async def raise_if_cant_create_durable_queue(
    queue_id: str, *, server_assigned: bool = False
) -> bool:
    """
    Refuse a create of the durable queue ``queue_id`` unless permitted.

    The check is the same whether the queue then turns out to exist (an
    ensure-exists attach) or not, and it runs before anything looks, so a
    refusal says nothing about whether the queue exists.

    :param queue_id: The validated id the create will use. For a create
        that named no id it is the id the server has just minted, so a
        server-named queue is checked like any other.
    :param server_assigned: True when ``queue_id`` was minted by the server.
        The per-queue refusal then tells the caller to supply an id instead
        of quoting one it never chose.

    :raises AuthorizationError: If the principal may not create that queue.
    """
    if not _per_queue_permissions_enabled():
        return await _can_or_raise(
            CREATE_DURABLE_QUEUES, "Not allowed to create durable queues"
        )

    if server_assigned:
        message = (
            "Not allowed to create a durable queue with a server-assigned "
            "queue_id. Supply a queue_id that your permissions allow."
        )
    else:
        message = f"Not allowed to create durable queue '{queue_id}'"

    return await _can_or_raise(
        CREATE_DURABLE_QUEUES, message, resource=_durable_queue_resource(queue_id)
    )


async def raise_if_cant_update_durable_queue(queue_id: str) -> bool:
    """
    Refuse an update of the durable queue ``queue_id``'s filters unless
    permitted.

    Updating is authorized by ``create-durable-queues`` in both modes: there
    is no separate update action, because a create grant on a queue already
    means "may define this queue". With the switch off the refusal text is
    the create gate's, exactly as before this gate existed.

    :param queue_id: The validated id of the queue about to be updated.

    :raises AuthorizationError: If the principal may not update it.
    """
    if not _per_queue_permissions_enabled():
        return await _can_or_raise(
            CREATE_DURABLE_QUEUES, "Not allowed to create durable queues"
        )

    return await _can_or_raise(
        CREATE_DURABLE_QUEUES,
        f"Not allowed to update durable queue '{queue_id}'",
        resource=_durable_queue_resource(queue_id),
    )


async def raise_if_cant_delete_durable_queue(queue_id: str) -> bool:
    """
    Refuse a delete of the durable queue ``queue_id`` unless permitted.

    :param queue_id: The validated id of the queue about to be deleted.

    :raises AuthorizationError: If the principal may not delete it.
    """
    if not _per_queue_permissions_enabled():
        return await _can_or_raise(
            DELETE_DURABLE_QUEUES, "Not allowed to delete durable queues"
        )

    return await _can_or_raise(
        DELETE_DURABLE_QUEUES,
        f"Not allowed to delete durable queue '{queue_id}'",
        resource=_durable_queue_resource(queue_id),
    )


def _per_queue_permissions_enabled() -> bool:
    return settings.settings.per_queue_permissions_enabled


def _durable_queue_resource(queue_id: str) -> Resource:
    return Resource(type=DURABLE_QUEUE_RESOURCE_TYPE, id=queue_id)


def authorization_event_type(event_type: str | None) -> str | None:
    """
    The event type that per-event authorization decides ``event_type`` as.

    Routing treats event types that differ only in case or in leading and
    trailing dots as one name, so an event published as, say,
    ``OMNI.Storage.Created`` reaches the subscriptions of
    ``omni.storage.created``. Authorization must decide such an event exactly
    as it decides the type it was routed as, so every per-event check reads
    the event type through this function. The rule is routing's own:
    ``event_type.lower().strip(".")``, with Python's ``str.lower``, so it is
    not ASCII-only. It mirrors ``notification_common.rabbitmq.routing``
    (``_build_key`` and ``_encode_event_type``) and is pinned by a unit test
    against ``routing.routing_key``.

    - A value that is not a non-empty ``str`` (None, an empty string, or any
      other type) is returned unchanged, so it is allowed or refused exactly
      as its own value is.
    - A type that spells a storage event type under the rule is that storage
      type. Storage types take precedence over configured event permissions.
    - Otherwise, a type that spells the ``event_type`` of a configured event
      permission under the rule is the ``event_type`` of the first such entry
      in ``settings.event_permissions``, as written in the configuration.
    - Any other type is returned unchanged.

    So a configured entry that spells a storage type, or the same type as an
    earlier entry, is never selected; ``warn_shadowed_event_permissions``
    reports each such entry at startup.

    It is idempotent. It reads the live settings on every call and does not
    memoize, for the reason ``event_permissions_config`` gives. Only the
    authorization decision and the durable denial report use the result: the
    delivered event keeps the type it was published with.

    :param event_type: The ``event_type`` of the event being authorized.
    :return: The storage or configured event type that ``event_type`` names,
        or ``event_type`` itself when it names neither.
    """
    if not isinstance(event_type, str) or not event_type:
        return event_type

    spelling = _routing_spelling(event_type)
    if spelling in STORAGE_EVENTS:
        return spelling

    for permission in settings.settings.event_permissions:
        if _routing_spelling(permission.event_type) == spelling:
            return permission.event_type

    return event_type


def warn_shadowed_event_permissions() -> None:
    """
    Log one WARNING for each configured event permission that has no effect.

    ``authorization_event_type`` never selects an entry in either of these
    cases, so the entry's action is never checked:

    - Its ``event_type`` spells a storage event type under routing's rule.
      Storage types take precedence, so such an event is authorized as that
      storage type.
    - Its ``event_type`` spells the same type as an earlier entry's under
      routing's rule. The first matching entry applies.

    Each line names the entry's index in ``settings.event_permissions``, its
    ``event_type`` as written, and the reason; for the second case it also
    names the earlier entry. A configuration with no such entry logs nothing.
    Nothing is refused: the service starts either way.

    It uses the same rule and storage set as ``authorization_event_type``, so
    the warning and the decision cannot disagree. Call it once at startup,
    after logging is configured, so the lines reach the service's log output.
    """
    first_index_by_spelling: dict[str, int] = {}
    permissions_config = settings.settings.event_permissions
    for index, permission in enumerate(permissions_config):
        spelling = _routing_spelling(permission.event_type)
        if spelling in STORAGE_EVENTS:
            logger.warning(
                "Configured event permission event_permissions[%d] "
                "(event_type=%r) has no effect: it names the storage event "
                "type %s, which is authorized by the storage permissions, "
                "never by a configured event permission",
                index,
                permission.event_type,
                spelling,
            )
            continue

        earlier = first_index_by_spelling.setdefault(spelling, index)
        if earlier != index:
            logger.warning(
                "Configured event permission event_permissions[%d] "
                "(event_type=%r) has no effect: it names the same event type as "
                "event_permissions[%d] (event_type=%r), and only the first "
                "matching entry applies",
                index,
                permission.event_type,
                earlier,
                permissions_config[earlier].event_type,
            )


def _routing_spelling(event_type: str) -> str:
    """The spelling routing builds an event type's key from."""
    return event_type.lower().strip(".")


async def can_consume_durable_queue_event(rabbitmq_message: dict) -> bool:
    """
    Permissions for events from durable queues.

    The event's type is read through ``authorization_event_type``, so a type
    that spells a storage event type in the durable storage action table is
    checked against that type's action, and any other type falls through to
    ``can_do_something_event_specific``.
    """
    if not common_settings.permissions_enabled:
        return True

    event_type = authorization_event_type(rabbitmq_message.get("event_type"))
    action = _DURABLE_STORAGE_EVENT_ACTIONS.get(event_type)
    if action is not None:
        return await can_consume_durable_storage_action(action)

    return await can_do_something_event_specific(rabbitmq_message)


class DurableDenialReason(StrEnum):
    """
    Why ``can_consume_durable_queue_event`` refused a durable event.

    The values are the ``reason`` label of the durable denial counter and the
    ``reason`` field of the durable denial log line, so they are part of what
    an operator searches for; rename one only together with its docs.
    """

    # A storage event type whose consume action the principal does not hold.
    MISSING_STORAGE_GRANT = "missing_storage_grant"
    # An event type with a configured permission the principal does not hold
    # for the event's resource. Configured permissions are per resource, so
    # this can be filtering the deployment intends.
    CONFIGURED_PERMISSION_DENIED = "configured_permission_denied"
    # A storage event type with no entry in the durable action table, refused
    # by the fail-closed tail of ``can_do_something_event_specific``.
    UNMAPPED_STORAGE_TYPE = "unmapped_storage_type"
    # A refusal none of the cases above explains.
    UNCLASSIFIED = "unclassified"


def durable_storage_action(event_type: str | None) -> str | None:
    """
    The action that authorizes consuming ``event_type`` from a durable queue,
    or None when the type is not in the durable storage action table.

    The same table ``can_consume_durable_queue_event`` reads, so a caller that
    asks for a storage grant ahead of time asks for the one the per-event
    check will ask for.

    It matches ``event_type`` exactly. Pass a canonical storage type, or an
    event's type already read through ``authorization_event_type``, as the
    per-event check does.
    """
    return _DURABLE_STORAGE_EVENT_ACTIONS.get(event_type)


async def can_consume_durable_storage_action(action: str) -> bool:
    """
    Whether the caller may consume durable storage events that ``action``
    authorizes.

    The one place the durable storage grant is asked for: the per-event check
    (``can_consume_durable_queue_event``) and the connect-time grant check
    (``app.lib.rabbitmq.durable_denials.check_storage_grants``) both call it,
    so the two cannot ask different questions. It asks
    ``permissions_client.can(action)`` with no resource, so both share one
    cached answer per token and action. Like that call, it answers True while
    permissions are off.

    :param action: An action from the durable storage action table, as
        ``durable_storage_action`` returns it.
    """
    return await permissions_client.can(action)


def durable_denial_cause(
    event_type: str | None,
) -> tuple[DurableDenialReason, str | None]:
    """
    Classify a durable event that ``can_consume_durable_queue_event`` refused.

    A pure function of the event type, with no I/O: once permissions are on,
    the type alone decides which branch of ``can_consume_durable_queue_event``
    made the decision, so the classification matches the decision without
    that function having to return more than a ``bool``.

    It reads the type through ``authorization_event_type`` first, as the
    decision does, so a refused type that spells a storage type or a
    configured event type under routing's rule is classified as that type.

    It is meaningful only for an event that was refused. A refused event's
    type names a storage type or a type with a configured permission, because
    every other type is allowed; ``unclassified`` covers anything else.

    A new deny branch in ``can_consume_durable_queue_event`` (or in the
    ``can_do_something_event_specific`` it falls through to) needs a matching
    case here; the agreement test in ``test_durable_denial_cause.py`` fails
    until it has one.

    :param event_type: The refused event's ``event_type``, as published.
    :return: The reason, and the action the principal lacks: the mapped
        storage action, the configured permission's action, or None when no
        single action explains the refusal.
    """
    event_type = authorization_event_type(event_type)
    action = durable_storage_action(event_type)
    if action is not None:
        return DurableDenialReason.MISSING_STORAGE_GRANT, action

    if is_storage_event(event_type):
        return DurableDenialReason.UNMAPPED_STORAGE_TYPE, None

    permissions_config = event_permissions_config(event_type)
    if permissions_config:
        reason = DurableDenialReason.CONFIGURED_PERMISSION_DENIED
        return reason, permissions_config.action

    return DurableDenialReason.UNCLASSIFIED, None


async def can_consume_non_durable_queue_event(rabbitmq_message: dict) -> bool:
    """
    Permissions for events from non-durable queues.

    Each branch is gated by the backend it ultimately calls. The storage
    branches dispatch to the storage-API readers and are governed by
    ``storage_permissions_enabled``; when that gate is disabled they
    short-circuit (the readers return True). The non-storage tail flows
    through ``can_do_something_event_specific`` -> ``permissions_client.can``,
    which short-circuits internally on ``permissions_enabled``.

    The branch is chosen by the event's type read through
    ``authorization_event_type``, so a type that spells a storage event type
    is checked by that type's reader. The readers receive the event as
    published. With ``storage_permissions_enabled`` on, a storage reader
    refuses an event whose ``message`` names no usable resource address,
    and raises only when a backend cannot answer.
    """
    event_type = authorization_event_type(rabbitmq_message.get("event_type"))

    if event_type == STORAGE_CREATED:
        return await can_access_created_event(rabbitmq_message)

    if event_type == STORAGE_DELETED:
        return await can_access_deleted_event(rabbitmq_message)

    if event_type == STORAGE_DIR_CREATED:
        return await can_access_dir_created_event(rabbitmq_message)

    if event_type == STORAGE_DIR_DELETED:
        return await can_access_dir_deleted_event(rabbitmq_message)

    return await can_do_something_event_specific(rabbitmq_message)


async def can_do_something_event_specific(rabbitmq_message: dict) -> bool:
    """
    Per event type permissions defined through configuration.

    The event's type is read through ``authorization_event_type``. A type
    that names a storage event type is refused here, because storage events
    are authorized only by the storage branches of the callers. A type that
    names a configured event type is checked with the first configured
    permission for it. Any other type is allowed.
    """
    event_type = authorization_event_type(rabbitmq_message["event_type"])

    if is_storage_event(event_type):
        logger.debug(
            "Event skipped: storage event %s not allowed through this path",
            rabbitmq_message["event_type"],
        )
        return False

    permissions_config = event_permissions_config(event_type)

    if not permissions_config:
        return True

    resource = Resource(type="EventResourceId", id=rabbitmq_message["resource_id"])

    result = await permissions_client.can(permissions_config.action, resource=resource)
    if not result:
        # No resource id: it can be a storage path, which stays out of
        # telemetry.
        logger.debug(
            "Event skipped: user not authorized for action=%s",
            permissions_config.action,
        )
    return result


async def _can_or_raise(
    action: str,
    message: str,
    resource: Resource | None = None,
) -> bool:
    """
    Ask the permission service whether the caller may perform ``action``.

    :param action: The action name, without the service prefix.
    :param message: The refusal text the caller receives.
    :param resource: The resource the check names, or None for a check that
        names no resource. ``None`` sends the same request a call without
        the argument always sent.

    :raises AuthorizationError: Carrying ``message``, if the answer is not allow.
        The client receives ``message`` with 403 / PERMISSION_DENIED. As a
        ``NotificationBaseException`` its text is also rendered into
        telemetry (the ERROR line, the span's exception event and the gRPC
        access record), so ``message`` names the refused operation and at
        most a durable queue id, which telemetry carries verbatim.
    """
    if await permissions_client.can(action, resource=resource):
        return True

    raise AuthorizationError(message)
