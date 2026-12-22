# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The reason text a FailedPublishingResult carries.

The reason goes back to the caller that sent the event, so it keeps the
exception's text, except where aio-pika or aiormq puts an object repr, a memory
address or the broker's address into that text. Those failures get a fixed
message instead, so that the reason is stable and readable.
"""

import aio_pika
import aiormq

# A confirm frame other than Basic.Ack: the broker nacked the publish (or, in
# theory, rejected it; RabbitMQ only ever sends Ack or Nack to a publisher).
NOT_ACCEPTED = "the broker did not accept the event"
# aio-pika's Exchange.publish and aiormq's Channel.lock on a closed channel.
CHANNEL_CLOSED = "the channel was closed"
# aiormq's Connection.channel on a closed connection, reached when the channel
# pool opens a new channel.
CONNECTION_CLOSED = "the connection was closed"
# Any other exception that carries an AMQP frame object, such as aiormq's
# InvalidFrameError or pamqp's AMQPInternalError from the connection handshake.
PROTOCOL_ERROR = "an AMQP protocol error occurred"
# A plain AMQPConnectionError: aiormq's frame reader puts the repr of the socket
# error into its text, and its TCP connect puts the broker's address there.
# Subclasses such as ConnectionClosed carry a reply code and text instead, and
# keep them.
CONNECTION_FAILED = "the connection to the broker failed"


def failure_reason(error: Exception) -> str:
    """
    Compose the reason a FailedPublishingResult carries for one event.

    :param error: The exception that failed the publish.
    :return: "Failed to publish event: " followed by failure_detail(error).
    """
    return f"Failed to publish event: {failure_detail(error)}"


def failure_detail(error: Exception) -> str:
    """
    Describe a publish failure for a reason, without the caller's prefix.

    :param error: The exception that failed the publish or the channel access.
    :return: A fixed message when the exception's text would carry an object
             repr or the broker's address; otherwise "<exception class name>
             - <exception text>".
    """
    if isinstance(error, aio_pika.exceptions.DeliveryError) and isinstance(
        error.frame, (aiormq.spec.Basic.Nack, aiormq.spec.Basic.Reject)
    ):
        return NOT_ACCEPTED
    if isinstance(error, aiormq.exceptions.ChannelInvalidStateError):
        if _names_a_closed_object(error):
            return CHANNEL_CLOSED
    elif isinstance(error, RuntimeError) and _names_a_closed_object(error):
        return CONNECTION_CLOSED
    if any(_is_amqp_frame(arg) for arg in error.args):
        return PROTOCOL_ERROR
    if type(error) is aiormq.exceptions.AMQPConnectionError:
        return CONNECTION_FAILED
    return f"{type(error).__name__} - {error}"


def _names_a_closed_object(error: Exception) -> bool:
    """
    Report whether the error's text is the "<object repr> closed" form.

    aio-pika and aiormq raise it as ``"%r closed" % channel_or_connection``.
    Other texts of the same exception classes, such as "Channel was not
    opened", carry no repr and keep their reason.
    """
    text = str(error)
    return text.startswith("<") and text.endswith("> closed")


def _is_amqp_frame(value: object) -> bool:
    """
    Report whether a value is an AMQP frame object, whose repr is its address.

    pamqp renders a frame as ``<Basic.Nack object at 0x…>``. aiormq.spec is
    pamqp's commands module, which defines every method frame.
    """
    return type(value).__module__ == aiormq.spec.__name__
