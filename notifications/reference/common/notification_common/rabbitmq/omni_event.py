# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import datetime
import json

from notification_common.errors.errors import BadRequestError
from notification_common.storage.event_types import is_storage_event


class OmniEvent:
    """
    An event to publish to RabbitMQ.

    ``repr()`` -- and so ``str()``, f-strings, ``%s`` and the repr of a model
    that holds an event -- is a summary, ``OmniEvent(event_type='<type>')``.
    It never carries the message, the resource id or the principal, so an
    event rendered into a log line or a span by accident leaks nothing.
    ``encoded_for_publish()`` is the only wire form.
    """

    def __init__(
        self,
        event_type: str,
        occurred_at: str,
        resource_id: str,
        message: dict,
        principal_identity: str | None = None,
    ):
        self.event_type = event_type
        self.occurred_at = occurred_at
        self.resource_id = resource_id or ""
        self.message = message
        self.principal_identity = principal_identity
        super().__init__()

        self._validate()

    def _validate(self):
        if not self.occurred_at:
            raise BadRequestError("occurred_at must be specified")

        if not self.message:
            raise BadRequestError("message must be specified")

        if not self.event_type:
            raise BadRequestError("event_type must be specified")

        if is_storage_event(self.event_type) and not self.resource_id:
            raise BadRequestError("resource_id must be specified for storage events")

    def encoded_for_publish(self) -> bytes:
        """
        Return the event's wire form: the JSON body published to RabbitMQ.

        This is the only encoding of an event. The body holds, in order,
        ``event_type``, ``occurred_at``, ``resource_id``, ``message`` and
        ``published_at`` (the time of this call, in UTC with a ``Z`` suffix),
        then ``principal_identity`` when it is set. It is written by
        ``json.dumps`` with the standard library's defaults, so non-ASCII
        characters are escaped; consumers size their limits on that.

        :return: The UTF-8 encoded JSON body
        """
        published_at = (
            datetime.datetime.now(datetime.UTC).isoformat().replace("+00:00", "Z")
        )

        data = {
            "event_type": self.event_type,
            "occurred_at": self.occurred_at,
            "resource_id": self.resource_id,
            "message": self.message,
            "published_at": published_at,
        }

        if self.principal_identity:
            data["principal_identity"] = self.principal_identity

        return json.dumps(data).encode("utf-8")

    def __repr__(self) -> str:
        """
        Return a summary that names the event type only.

        It never carries the message, the resource id or the principal, and it
        never serializes the event, so it cannot raise. There is no
        ``__str__``: ``str()`` falls back to this summary.
        """
        return f"OmniEvent(event_type={self.event_type!r})"
