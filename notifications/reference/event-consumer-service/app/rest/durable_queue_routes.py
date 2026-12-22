# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The durable-queue routes: create, delete and update a durable queue.

Their router is included in the REST router in ``routes``, after the event-stream
router.
"""

from fastapi import APIRouter, Query, Depends, Response

from app.lib.auth import authenticate
from app.lib.observability.access_log_hooks import (
    CREATE_DURABLE_QUEUE,
    DELETE_DURABLE_QUEUE,
    UPDATE_DURABLE_QUEUE,
)
from app.lib.rabbitmq import DurableQueueConsumer
from app.lib.queue_ids import QUEUE_ID_PATTERN
from app.rest.models.durable_queue_models import (
    CreateDurableQueueRequest,
    CreateDurableQueueResponse,
    DeleteDurableQueueResponse,
    UpdateDurableQueueRequest,
    UpdateDurableQueueResponse,
)
from app.rest.route_common import (
    CHANNEL_POOL_EXHAUSTED_RESPONSE,
    INVALID_QUEUE_ID_RESPONSE,
    STANDARD_ERROR_RESPONSES,
    check_durable_capacity,
    http_bearer,
    validation_error_response,
)

router = APIRouter()


# The operationId is the operation name this call's access records report, so
# changing it renames a published operation.
@router.post(
    "/queues/durable",
    operation_id=CREATE_DURABLE_QUEUE,
    description=(
        "Creates a durable queue which will immediately begin receiving "
        "and queuing up messages for later consumption. A durable queue "
        "exists until it is explicitly deleted with a call to the "
        "DeleteDurableQueue endpoint, or until it has gone without an "
        "attached consumer for the broker's configured idle window (24 "
        "hours by default; operator-tunable), at which point the broker "
        "deletes it along with any messages it still holds. Only an "
        "attached consumer keeps a queue alive - publishing to it and "
        "re-declaring it do not. Consuming from a queue that has been "
        "reaped this way returns 404; a client recovers by calling this "
        "endpoint again with the same queue_id, so it must persist BOTH "
        "the queue_id AND the filter groups the queue was created with "
        "(the bindings are rebuilt from the filters). A config object "
        "will be returned that includes an ID that must be reused as an "
        "argument in all future ConsumeDurableEvents calls."
        "\n\n**Queue ID Uniqueness:**\n"
        "A client-supplied queue_id must be unique across the whole "
        "deployment. Queue ids share a single namespace, and this endpoint "
        "is ensure-exists: if a queue with the supplied id already exists "
        "- regardless of who created it or which filter groups are passed "
        "- and the caller is permitted to create it (see Authorization "
        "below), the call returns created=false along with that existing "
        "queue, still bound to its existing filters. Two callers that pick "
        "the same id and are both permitted it therefore share one queue: "
        "each receives the other's events, and either can delete it if "
        "permitted to. Use a UUID, or a namespaced convention such as "
        "`<service-name>-<purpose>`; never a bare generic word like "
        "`events`."
        "\n\n**Making an existing queue's filters match yours:**\n"
        "Because an existing queue keeps its existing filters, a client "
        "that needs the queue to have exactly the filter groups it stores "
        "calls this endpoint with its queue_id and those filter groups, "
        "then calls PATCH /queues/durable with the same filter groups as "
        "new_filter_groups. On a deployment that uses the RabbitMQ "
        "management API, the update replaces whatever filters the queue has "
        "with them. On a deployment that does not (the default), the update "
        "can remove only filters the request names in current_filter_groups, "
        "so a queue whose real filters the client does not know is reset by "
        "deleting and re-creating it, which loses the messages it holds."
        "\n\n**Authorization:**\n"
        "Three permissions govern durable queues: `create-durable-queues` "
        "(creating a queue, attaching to an existing one, and updating a "
        "queue's filters), `consume-durable-queues` and "
        "`delete-durable-queues`. Each operation is checked before the queue "
        "is looked up, so a refused call gets 403 whether or not the queue "
        "exists.\n\n"
        "By default these permissions are deployment-wide: any authenticated "
        "principal that knows a durable queue's id can create (attach to), "
        "consume from, update or delete that queue if it holds the "
        "deployment-wide permission, and receives only the events its own "
        "event permissions allow. Operators should therefore grant these "
        "permissions deliberately - to service accounts rather than to broad "
        "user groups.\n\n"
        "A deployment can instead enforce per-queue authorization, in which "
        'each check names the queue as `DurableQueue::"<queue_id>"`. A '
        "principal can then do each of these only if a permission-service "
        "policy grants it that permission on that queue, or on every queue; "
        "knowing the id grants nothing by itself. A request that omits "
        "queue_id is then checked against the id the server assigns, so it "
        "needs a create grant that covers every queue; a client whose grants "
        "name its queues supplies its own queue_id."
    ),
    response_model=CreateDurableQueueResponse,
    dependencies=[
        Depends(http_bearer),
        Depends(check_durable_capacity),
        Depends(authenticate),
    ],
    responses={
        200: {
            "description": (
                "Queue created (no queue_id supplied), or an existing queue "
                "with the supplied queue_id was returned unchanged "
                "(created=false)."
            )
        },
        201: {
            "description": (
                "A new durable queue was created with the supplied queue_id "
                "(created=true)."
            )
        },
        400: {"description": "Invalid request"},
        **INVALID_QUEUE_ID_RESPONSE,
        **STANDARD_ERROR_RESPONSES,
        **CHANNEL_POOL_EXHAUSTED_RESPONSE,
    },
)
async def create_durable_queue(
    body: CreateDurableQueueRequest,
    response: Response,
) -> CreateDurableQueueResponse:
    """
    Create a durable queue for consuming events.

    Creates a durable queue which will immediately begin receiving
    and queuing up messages for later consumption. A durable queue exists
    until it is explicitly deleted, or until it has gone without an
    attached consumer for the broker's configured idle window (24 hours by
    default; operator-tunable), at which point the broker deletes it along
    with any messages it still holds. Only an attached consumer keeps a
    queue alive - publishing to it and re-declaring it do not. Consuming
    from a queue reaped this way returns 404, and the client recovers by
    calling this endpoint again with the same queue_id -- so a client must
    persist BOTH the queue_id AND the filter groups, because the bindings
    are rebuilt from the filters.

    When building a service that uses the Notification APIs,
    this will typically be called outside the code base
    of that service, and then the "queue_id" value
    retrieved will be used as configuration for that service.

    This is not required for non-durable events,
    e.g., when ConsumeNonDurableEvents is called the client only
    receives events that occur while the client is connected.

    An optional client-supplied ``queue_id`` may be provided in the request
    body to make queue creation idempotent (ensure-exists). When ``queue_id``
    is omitted the call returns ``200`` and a server-minted id. When a
    ``queue_id`` is supplied, a newly created queue returns ``201`` with
    ``created=true`` and an already-existing queue returns ``200`` with
    ``created=false``.

    A client-supplied ``queue_id`` must be unique across the whole
    deployment. Queue ids share a single namespace, so an id that is already
    in use attaches this call to the existing queue -- regardless of who
    created it or which filter groups are passed, provided the caller is
    permitted to create it -- and that queue is returned with its existing
    filters. Two callers that pick the same id and are both permitted it
    share one queue: each receives the other's events, and either can delete
    it if permitted to. Use a UUID, or a namespaced convention such as
    ``<service-name>-<purpose>``; never a bare generic word.

    Because an existing queue keeps its existing filters, a client that needs
    the queue to have exactly the filter groups it stores calls this endpoint
    with its queue_id and those filter groups, then PATCH /queues/durable with
    the same filter groups. With the management API switch on, that update
    replaces whatever filters the queue has. With it off, the update removes
    only the filters its current_filter_groups names, so a queue whose real
    filters the client does not know is reset by deleting and re-creating it.

    The create check (``create-durable-queues``, which also covers attaching
    and updating) runs before the queue is looked up, so a refused call gets
    403 whether or not the queue exists. By default the durable-queue
    permissions are deployment-wide: any authenticated principal that knows a
    durable queue's id can create (attach to), consume from, update or delete
    that queue if it holds the deployment-wide permission, and receives only
    the events its own event permissions allow. With per-queue authorization
    enforced, each check names the queue as ``DurableQueue::"<queue_id>"``,
    and a principal can do so only if a permission-service policy grants it
    that permission on that queue, or on every queue; knowing the id grants
    nothing by itself. A request without a ``queue_id`` is then checked
    against the id the server assigns, so it needs a create grant covering
    every queue.

    :param body: The request containing filter groups and an optional queue_id
    :param response: The injected response used to set the status code

    :return: CreateDurableQueueResponse: The queue ID and whether it was newly
        created
    """
    queue_id, created = await DurableQueueConsumer.create_queue(
        body.filter_groups, queue_id=body.queue_id
    )
    if body.queue_id is not None and created:
        response.status_code = 201
    return CreateDurableQueueResponse(queue_id=queue_id, created=created)


# The operationId is the operation name this call's access records report, so
# changing it renames a published operation.
@router.delete(
    "/queues/durable",
    operation_id=DELETE_DURABLE_QUEUE,
    description=(
        "Deletes a durable consumer queue. This is called if a durable consumer "
        "queue was created and used, and it is no longer required. "
        "This typically only happens if the consumer client is being taken "
        "down permanently."
    ),
    response_model=DeleteDurableQueueResponse,
    dependencies=[
        Depends(http_bearer),
        Depends(check_durable_capacity),
        Depends(authenticate),
    ],
    responses={
        200: {"description": "Queue deleted successfully"},
        400: {"description": "Invalid request"},
        404: {"description": "Queue not found"},
        **INVALID_QUEUE_ID_RESPONSE,
        **STANDARD_ERROR_RESPONSES,
        **CHANNEL_POOL_EXHAUSTED_RESPONSE,
    },
)
async def delete_durable_queue(
    queue_id: str = Query(
        ...,
        pattern=QUEUE_ID_PATTERN,
        max_length=200,
        description=(
            "The queue_id identifies the durable queue to delete. "
            "It was created with a call to the CreateDurableQueue endpoint. "
            "It must match the shared character and length constraints (1-200 "
            "characters, each one of A-Z, a-z, 0-9, '.', '_', or '-').\n\n"
            "queue_ids share one deployment-wide namespace, so this must be the "
            "id of a queue that was created by (or for) your client; see the "
            "queue_id field of `POST /queues/durable`."
        ),
    ),
) -> DeleteDurableQueueResponse:
    """
    Delete a durable queue.

    Deletes a durable consumer queue. This is called if a durable consumer
    queue was created and used, and it is no longer required.
    This typically only happens if the consumer client is being taken
    down permanently.

    :param queue_id: The queue ID to delete

    :return: DeleteDurableQueueResponse: Success response
    """
    await DurableQueueConsumer.delete_queue(queue_id)
    return DeleteDurableQueueResponse()


# The operationId is the operation name this call's access records report, so
# changing it renames a published operation.
@router.patch(
    "/queues/durable",
    operation_id=UPDATE_DURABLE_QUEUE,
    description=(
        "Changes the filters on an existing durable queue that was created "
        "with POST /queues/durable. new_filter_groups is the complete set of "
        "filters the queue should have afterwards. Messages already in the "
        "queue stay there, which is why this is preferable to deleting and "
        "re-creating the queue, which loses them. What the update starts from "
        "depends on whether the deployment uses the RabbitMQ management API; "
        "a client cannot tell which, so it should always send "
        "current_filter_groups equal to its stored record of the queue's "
        "filters."
        "\n\n**Without the management API (the default):** "
        "current_filter_groups is required and must exactly match the "
        "queue's real filters. The service binds the filters new_filter_groups "
        "adds to it and unbinds the filters it has that new_filter_groups "
        "lacks. A filter the queue has that current_filter_groups leaves out "
        "stays in place, and the queue keeps receiving its events. The "
        "service stores no filters and cannot read them back in this mode, "
        "so keep a durable record of the filters you set on the queue, and "
        "send exactly that record. To reset a queue whose real filters you do "
        "not know, delete and re-create it "
        "(the messages it holds are lost), or ask the operator to enable the "
        "management API. Omitting current_filter_groups is rejected with a "
        "422; an empty current_filter_groups removes nothing, and an empty "
        "new_filter_groups is accepted and removes every filter "
        "current_filter_groups names. Sending the same request again changes "
        "nothing."
        "\n\n**With the management API:** current_filter_groups is "
        "ignored. The service reads the queue's current filters from the "
        "message broker and replaces them: afterwards the queue receives "
        "exactly the events new_filter_groups selects, and nothing that only "
        "an earlier filter selected. Sending the same filters again changes "
        "nothing. An empty new_filter_groups is rejected with a 422. Updates "
        "of the same queue are not serialized: two at once can leave a mix of "
        "both filter sets, and the next update leaves exactly its own "
        "filters. A 500 whose message says the queue's current filters could "
        "not be read from the message broker means nothing was changed, and "
        "the update can be retried."
    ),
    response_model=UpdateDurableQueueResponse,
    dependencies=[
        Depends(http_bearer),
        Depends(check_durable_capacity),
        Depends(authenticate),
    ],
    responses={
        200: {"description": "Queue updated successfully"},
        400: {"description": "Invalid request"},
        404: {"description": "Queue not found"},
        **validation_error_response(
            "Invalid queue_id (failed pattern validation); more than 100 filter "
            "groups in either list; on a deployment that uses the RabbitMQ "
            "management API, an empty new_filter_groups; or, on a deployment "
            "without the management API, an omitted current_filter_groups"
        ),
        **STANDARD_ERROR_RESPONSES,
        **CHANNEL_POOL_EXHAUSTED_RESPONSE,
    },
)
async def update_durable_queue(
    body: UpdateDurableQueueRequest,
) -> UpdateDurableQueueResponse:
    """
    Change the filters on a durable queue.

    Changes the filters on an existing durable queue created with
    POST /queues/durable; messages already in the queue stay there. The
    ``rabbitmq_management_enabled`` switch decides what the update starts
    from:

    - Off (the default): ``current_filter_groups`` is the client's record of
      the queue's filters, and the update binds what ``new_filter_groups``
      adds to it and unbinds what it has that ``new_filter_groups`` lacks.
      The model refuses a body that omits it with a 422; an empty
      ``new_filter_groups`` is accepted.
    - On: ``current_filter_groups`` is ignored. The update reads the queue's
      current filters from the message broker and replaces them with
      ``new_filter_groups``, which the model refuses with a 422 when empty.
      Concurrent updates of one queue are not serialized; the next update
      leaves exactly its own filters. A 500 whose message says the queue's
      current filters could not be read means nothing was changed, so the
      client can retry; other 500s can come after binds have started.

    The route passes both lists in either mode; ``update_queue`` reads the
    switch and uses ``current_filter_groups`` only while it is off.

    :param body: The request containing the queue ID and both filter sets

    :return: UpdateDurableQueueResponse: Success response
    """
    await DurableQueueConsumer.update_queue(
        body.queue_id,
        body.new_filter_groups,
        current_filter_groups=body.current_filter_groups,
    )
    return UpdateDurableQueueResponse()
