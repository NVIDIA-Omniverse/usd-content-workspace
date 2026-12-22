# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from pydantic import BaseModel


class EventPermission(BaseModel):
    """
    Fine-grained permissions may be
    needed, based on the messages for a given event_type.

    Fine-grained permissions are specified per event_type. An event matches
    an entry when its event_type spells the entry's event_type under the
    routing rule, ignoring case and leading and trailing dots, so every
    spelling that routing treats as the entry's event_type is checked. The first
    matching entry applies. An event_type that spells a storage event type
    is authorized as that storage type, never by an entry here. The service
    logs a WARNING at startup for each entry that has no effect for either
    reason.

    The action is used in the permissions service api call,
    along with the resource_id which comes from the event.
    """

    event_type: str
    action: str
