# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
What a publish on a publisher-confirm channel settles with, for test doubles.

A REPLAY republishes with ``mandatory=True`` on the browse channel, which is
in publisher-confirm mode and, like every pool channel, opened with
aio-pika's default ``on_return_raises=False``. On such a channel the broker's
settlement reaches the caller of ``Exchange.publish`` in one of these shapes:

- :func:`publish_confirmed`: the publish was routed and confirmed. aio-pika
  RETURNS the broker's ``Basic.Ack`` frame.
- :func:`publish_returned`: the publish was unroutable (no queue by that
  name), and the broker returned it. aio-pika RETURNS the returned message,
  an ``aiormq.abc.DeliveredMessage``, without raising.
- :func:`publish_error`: the same return, on a channel opened with
  ``on_return_raises=True``, where aio-pika RAISES it as ``PublishError``.
- :func:`broker_nack`: the broker refused the publish. aio-pika RAISES a
  plain ``DeliveryError`` carrying the ``Basic.Nack`` frame.

A double that returns ``None`` or a bare mock models none of these: on a
confirm channel it is a publish nothing confirmed.

Shared across test modules because test modules cannot import from each
other.
"""

import aio_pika
import aiormq
import aiormq.abc
from pamqp.header import ContentHeader

_Basic = aiormq.spec.Basic

#: The reply code a broker returns an unroutable mandatory publish with.
NO_ROUTE = 312


def publish_confirmed():
    """The ``Basic.Ack`` a confirmed publish resolves with."""
    return _Basic.Ack()


def publish_returned(routing_key="origin-queue"):
    """The returned message an unroutable mandatory publish resolves with."""
    return aiormq.abc.DeliveredMessage(
        delivery=_Basic.Return(
            reply_code=NO_ROUTE,
            reply_text="NO_ROUTE",
            exchange="",
            routing_key=routing_key,
        ),
        header=ContentHeader(),
        body=b"",
        channel=None,
    )


def publish_error(routing_key="origin-queue"):
    """The ``PublishError`` the same return raises with ``on_return_raises``."""
    return aio_pika.exceptions.PublishError(
        publish_returned(routing_key),
        _Basic.Publish(exchange="", routing_key=routing_key, mandatory=True),
    )


def broker_nack():
    """The plain ``DeliveryError`` a broker ``Basic.Nack`` raises."""
    return aio_pika.exceptions.DeliveryError(None, _Basic.Nack())
