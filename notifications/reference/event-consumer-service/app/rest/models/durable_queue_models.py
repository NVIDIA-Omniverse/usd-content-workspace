# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Models for durable queue management.

Only the shapes a route actually declares live here. The delete and durable
consume endpoints take their ``queue_id`` as a query parameter rather than a
request body, so they carry the shared ``QUEUE_ID_PATTERN`` on the ``Query``
declaration in the route modules (``app.rest.event_stream_routes``,
``app.rest.durable_queue_routes``) and need no model of their own.
"""

from typing import Any, Self

from pydantic import (
    BaseModel,
    Field,
    ModelWrapValidatorHandler,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import (
    ErrorDetails,
    InitErrorDetails,
    PydanticCustomError,
    PydanticKnownError,
)

from app.config import settings
from app.lib.models.filter_group import FilterGroup
from app.lib.queue_ids import QUEUE_ID_PATTERN


class CreateDurableQueueRequest(BaseModel):
    """
    Request model for creating a durable queue.
    """

    filter_groups: list[FilterGroup] = Field(
        max_length=100,
        description=(
            "Filter groups that define the sets of filters to apply to events based "
            "on the resource id of the messages. If omitted or empty, all events "
            "for an event type are added to the queue for later consumption."
        ),
        default_factory=list,
    )
    queue_id: str | None = Field(
        default=None,
        pattern=QUEUE_ID_PATTERN,
        max_length=200,
        description=(
            "Optional client-specified id for the durable queue. If supplied, it "
            "must match the shared character and length constraints (1-200 "
            "characters, each one of A-Z, a-z, 0-9, '.', '_', or '-'). If omitted, "
            "the service generates a queue_id.\n\n"
            "A supplied queue_id must be unique across the whole deployment. Queue "
            "ids share a single namespace: this endpoint attaches to an existing "
            "queue with the supplied id regardless of who created it or which "
            "filter_groups are passed, provided the caller is permitted to create "
            "it, returning created=false and that queue with its existing filters. "
            "Two callers that pick the same id and are both permitted it therefore "
            "share one queue - each receives the other's events, and either can "
            "delete it if permitted to. Use a UUID, or a namespaced convention "
            "such as <service-name>-<purpose>; never a bare generic word like "
            "'events'.\n\n"
            "The create check runs before the queue is looked up, so a refused "
            "call gets 403 whether or not the queue exists. By default the "
            "durable-queue permissions are deployment-wide: any authenticated "
            "principal that knows a durable queue's id can create (attach to), "
            "consume from, update or delete that queue if it holds the "
            "deployment-wide permission ('create-durable-queues', which also "
            "covers updating, 'consume-durable-queues' or 'delete-durable-queues'), "
            "and receives only the events its own event permissions allow. "
            "Operators should therefore grant these permissions deliberately - to "
            "service accounts rather than to broad user groups. Where the "
            "deployment enforces per-queue authorization, each check names the "
            'queue as DurableQueue::"<queue_id>", and a principal can do so only '
            "if a permission-service policy grants it that permission on that "
            "queue, or on every queue; knowing the id grants nothing by itself. "
            "An omitted queue_id is then checked against the id the server "
            "assigns, so it needs a create grant that covers every queue."
        ),
    )


class CreateDurableQueueResponse(BaseModel):
    """
    Response model for creating a durable queue.
    """

    queue_id: str = Field(
        max_length=256,
        description=(
            "The queue_id identifies the durable queue. This ID must be persisted "
            "somewhere and sent on all ConsumeDurableEvents calls."
        ),
    )
    created: bool = Field(
        description=(
            "Indicates whether the durable queue was newly created (true) versus "
            "already existed (false)."
        ),
    )


class DeleteDurableQueueResponse(BaseModel):
    """
    Response model for deleting a durable queue.
    """

    success: bool = Field(
        default=True,
        description="Indicates whether the queue was successfully deleted",
    )


class UpdateDurableQueueRequest(BaseModel):
    """
    Request model for updating a durable queue's filters.
    """

    queue_id: str = Field(
        pattern=QUEUE_ID_PATTERN,
        max_length=200,
        description=(
            "The id of the durable queue to update. It must match the shared "
            "character and length constraints (1-200 characters, each one of "
            "A-Z, a-z, 0-9, '.', '_', or '-').\n\n"
            "queue_ids share one deployment-wide namespace, so this must be the "
            "id of a queue that was created by (or for) your client; see the "
            "queue_id field of POST /queues/durable."
        ),
    )
    current_filter_groups: list[FilterGroup] = Field(
        default_factory=list,
        max_length=100,
        description=(
            "The filters the durable queue has now: your client's stored "
            "record of the filter groups the queue was created or last updated "
            "with. How it is used depends on whether the deployment uses the "
            "RabbitMQ management API.\n\n"
            "**Without the management API (the default):** required. The "
            "service binds the filters new_filter_groups adds to this list and "
            "unbinds the filters this list has that new_filter_groups lacks, so "
            "this list must exactly match the queue's real filters. A filter "
            "the queue has that this list leaves out stays in place, and the "
            "queue keeps receiving its events. Omitting the field is rejected "
            "with a 422; an empty list is accepted and removes nothing.\n\n"
            "**With the management API:** ignored. The service reads the "
            "queue's current filters from the message broker itself.\n\n"
            "A client cannot tell which of the two a deployment uses, so always "
            "send it, equal to your stored record. At most 100 filter groups, "
            "each validated like those in new_filter_groups."
        ),
    )
    # No min_length here: an empty list is refused only while the deployment
    # uses the management API, which this static schema cannot say, so
    # _refuse_empty_with_management_api enforces it.
    new_filter_groups: list[FilterGroup] = Field(
        max_length=100,
        description=(
            "The complete set of filters the durable queue should have "
            "afterwards. Required non-empty when the deployment uses the "
            "RabbitMQ management API; may be empty otherwise.\n\n"
            "**Without the management API (the default):** the service binds "
            "the filters this list adds to current_filter_groups and unbinds "
            "the filters current_filter_groups has that this list lacks. An "
            "empty list unbinds every filter current_filter_groups names, and "
            "the queue then receives nothing from those filters.\n\n"
            "**With the management API:** these filters replace the queue's "
            "existing filters, whatever those are: afterwards the queue "
            "receives exactly the events these filters select, and nothing that "
            "only an earlier filter selected. An empty list is rejected with a "
            "422.\n\n"
            "Either way, sending the same request again changes nothing, and "
            "messages already in the queue stay there."
        ),
    )

    @model_validator(mode="wrap")
    @classmethod
    def _require_current_without_management_api(
        cls, data: Any, handler: ModelWrapValidatorHandler[Self]
    ) -> Self:
        """
        Refuse a body that omits ``current_filter_groups`` while the deployment
        does not use the RabbitMQ management API.

        In that mode the update diffs ``current_filter_groups`` against
        ``new_filter_groups``, so an omitted field would silently mean "remove
        nothing". The field stays optional in the static schema, which is true
        of the other mode, so the requirement is enforced here, keyed on the
        ``rabbitmq_management_enabled`` switch. An explicit ``[]`` is accepted,
        and input that is not an object reaches the ordinary validation and its
        own error.

        The refusal reads as a required field's would: one 422 that lists every
        error in the body. The rest of the body is validated as usual
        (``handler``), and the ``missing`` error, located at the field so that
        FastAPI names ``body.current_filter_groups``, is placed among the
        other errors in field declaration order.

        A ``ValidationError`` is raised rather than a ``ValueError`` because
        only it carries the field's location; pydantic passes its errors
        through unchanged. The other errors are rebuilt by
        ``_rebuild_error`` so they read as the handler reported them.
        """
        if (
            settings.settings.rabbitmq_management_enabled
            or not isinstance(data, dict)
            or "current_filter_groups" in data
        ):
            return handler(data)

        try:
            handler(data)
            errors = []
        except ValidationError as exc:
            errors = exc.errors(include_url=False)

        line_errors = [_rebuild_error(error) for error in errors]

        # Before the first error of a field declared after this one, as a
        # required field's error would be.
        field_names = list(cls.model_fields)
        position = field_names.index("current_filter_groups")
        index = next(
            (
                i
                for i, error in enumerate(errors)
                if not error["loc"]
                or error["loc"][0] not in field_names
                or field_names.index(error["loc"][0]) > position
            ),
            len(errors),
        )
        line_errors.insert(
            index,
            InitErrorDetails(
                type=PydanticCustomError(
                    "missing",
                    "Field required: this deployment does not read a queue's "
                    "filters from the message broker, so the update needs "
                    "current_filter_groups, exactly the filters the queue has "
                    "now",
                ),
                loc=("current_filter_groups",),
                input=data,
            ),
        )
        raise ValidationError.from_exception_data(cls.__name__, line_errors)

    @field_validator("new_filter_groups")
    @classmethod
    def _refuse_empty_with_management_api(
        cls, value: list[FilterGroup]
    ) -> list[FilterGroup]:
        """
        Refuse an empty ``new_filter_groups`` while the deployment uses the
        RabbitMQ management API.

        In that mode the update replaces the queue's filters, and a queue
        without filters receives nothing, so an empty set is refused, as
        create refuses one. Without the management API an empty set is
        accepted: it unbinds the filters ``current_filter_groups`` names. The
        static schema cannot state a per-mode rule, so the field carries no
        ``min_length`` and the rule lives here, keyed on the
        ``rabbitmq_management_enabled`` switch. The error is the one
        ``min_length=1`` raised (type ``too_short``, the same message and
        context), so the 422 a client gets in that mode is unchanged.
        """
        if settings.settings.rabbitmq_management_enabled and not value:
            raise PydanticKnownError(
                "too_short",
                {"field_type": "List", "min_length": 1, "actual_length": 0},
            )
        return value


class UpdateDurableQueueResponse(BaseModel):
    """
    Response model for updating a durable queue.
    """

    success: bool = Field(
        default=True,
        description="Indicates whether the queue was successfully updated",
    )


def _rebuild_error(error: ErrorDetails) -> InitErrorDetails:
    """
    Turn a reported validation error back into one that can be raised again,
    reading the same.

    An error pydantic itself raised is rebuilt from its type name and context,
    so pydantic renders its message again, exactly as it did the first time.
    Any other error is rebuilt as ``PydanticCustomError``, which needs a
    message template: its rendered message is passed as one, so a ``{key}`` in
    it that names a context key would be substituted again.

    The type name alone cannot tell the two apart, because a custom error may
    reuse a known name (``value_error``, say) with a context that type's
    message cannot be built from; rebuilding that one by name would fail with
    a ``TypeError`` and turn the 422 into a 500. So the name path is taken
    only when pydantic builds exactly the reported message from the type name
    and context, which a genuine known error almost always does. One that does
    not (an integer bound beyond 64 bits is re-rendered as a float, for
    instance) takes the custom path, which keeps its type, message and context
    unchanged, so the fallback is needed for known names too.

    :param error: One entry of ``ValidationError.errors()``.

    :return: The same error, ready for ``ValidationError.from_exception_data``.
    """
    ctx = error.get("ctx")
    try:
        known = PydanticKnownError(error["type"], ctx).message() == error["msg"]
    except KeyError, TypeError, ValueError:
        # KeyError: not a known type name. TypeError or ValueError: a known
        # name whose message cannot be built from this context.
        known = False

    if known:
        details = InitErrorDetails(
            type=error["type"], loc=error["loc"], input=error["input"]
        )
        if ctx is not None:
            details["ctx"] = ctx
        return details
    return InitErrorDetails(
        type=PydanticCustomError(error["type"], error["msg"], ctx),
        loc=error["loc"],
        input=error["input"],
    )
