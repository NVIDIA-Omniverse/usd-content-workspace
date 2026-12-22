# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The status a gRPC call ended with after its handler raised.

This module is the single place that rule is written. The server metrics
interceptor labels a failed call with it, and the access-log interceptor
records it as the call's ``response.status``, so the two can never disagree on
how a call that raised ended.

It also holds the status message telemetry shows for the current call, when
that differs from the message the client receives (see
``record_telemetry_message``).
"""

from contextvars import ContextVar

from grpc import StatusCode
from grpc.aio import ServicerContext


def status_after_exception(context: ServicerContext) -> StatusCode:
    """
    Return the status a call that raised an Exception ended with.

    ``context.abort()`` sets the status before it raises ``AbortError``, so a
    status other than OK on the context is the one the client receives, and it
    is returned. Otherwise the call ended with UNKNOWN. Reading the context
    never raises out of here: a failure means UNKNOWN.

    :param context: The servicer context of the call
    :return: The status the client receives
    """
    try:
        code = context.code()
    except Exception:
        return StatusCode.UNKNOWN
    if isinstance(code, StatusCode) and code is not StatusCode.OK:
        return code
    return StatusCode.UNKNOWN


# The status message telemetry shows for the current call in place of the
# client's. Only ExceptionInterceptor sets it, when it converts an exception
# other than a GrpcException into a status through ErrorDetails. It is never
# reset: each RPC runs in its own task, whose context starts with it unset and
# ends with the call.
_telemetry_message: ContextVar[str | None] = ContextVar(
    "notification_common_telemetry_message", default=None
)


def record_telemetry_message(message: str) -> None:
    """
    Set the status message telemetry shows for the current call.

    ``ExceptionInterceptor`` calls it when it converts an exception other than
    a ``GrpcException`` into a status through ``ErrorDetails`` (a
    ``GrpcException`` sets none, so telemetry shows its own details): the
    client still receives the message ``ErrorDetails`` gives it, while the
    call's access record carries ``ErrorDetails.telemetry_message``, which
    never quotes a non-domain exception's text.

    :param message: The message telemetry shows in place of the client's
    """
    _telemetry_message.set(message)


def telemetry_message() -> str | None:
    """
    Return the status message telemetry shows for the current call.

    :return: The message ``record_telemetry_message`` set in this call, or None
        when it set none, in which case telemetry shows the client's message
    """
    return _telemetry_message.get()
