# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
How many times a fake aio-pika delivery was handed back to the broker.

The service returns a delivery with one of two methods: a reject with
requeue for one its client received (a failed delivery, which spends the
queue's delivery limit), and a nack for one the client never received and
for every dead-letter-queue return (a release). A "nothing was handed back"
assertion that counted only one method would pass vacuously for deliveries
that take the other, so every such assertion counts both through here.
"""


def returns_of(message) -> int:
    """How many times ``message`` was handed back, by either method."""
    return message.reject.await_count + message.nack.await_count


def returns_by_method(message) -> tuple[int, int]:
    """``message``'s ``(reject, nack)`` await counts, for asserting the method."""
    return message.reject.await_count, message.nack.await_count
