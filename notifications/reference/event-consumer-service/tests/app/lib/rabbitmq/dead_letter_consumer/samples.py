# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The undecodable dead letter shared by the ``DeadLetterConsumer`` tests."""

#: A dead-letter body the shared parser cannot decode into an event.
UNDECODABLE_BODY = b"this dead-letter body is not json"


def undecodable_dead_letter(make_dead_lettered_message, delivery_tag=0):
    """A dead-lettered message with x-death headers and an undecodable body."""
    message = make_dead_lettered_message(delivery_tag=delivery_tag)
    message.body = UNDECODABLE_BODY
    return message
