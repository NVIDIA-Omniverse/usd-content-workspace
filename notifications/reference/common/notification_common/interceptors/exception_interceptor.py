# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging

from grpc import ServicerContext, StatusCode
from grpc_interceptor import AsyncExceptionToStatusInterceptor
from grpc_interceptor.exceptions import GrpcException
from opentelemetry import trace

from notification_common.errors.error_details import ErrorDetails
from notification_common.interceptors import status
from notification_common.observability import safe_exceptions

logger = logging.getLogger(__name__)


class ExceptionInterceptor(AsyncExceptionToStatusInterceptor):
    """
    Convert an exception a gRPC handler raised into the call's status.

    **Aborts.** A ``grpc.aio.AbortError`` is the handler's own
    ``context.abort``: deliberate control flow, not a fault. It is logged at
    DEBUG with the method and the status code only, with no traceback and no
    text, and the status the handler set stands. The access record captures
    every abort.

    **Other exceptions.** Any other exception is logged at ERROR with the
    method, ``describe_exception`` of it and its safe traceback (every frame,
    no exception text; see ``observability.safe_exceptions``), recorded the
    same way on the current span (the OpenTelemetry gRPC server span when
    tracing is on), and converted into a status by ``context.abort``: a
    ``GrpcException`` keeps its own code and details, and any other exception
    gets the code and message ``ErrorDetails`` gives it. For the latter, the
    call's access record carries ``ErrorDetails.telemetry_message`` (see
    ``interceptors.status.record_telemetry_message``). What the client receives
    is unchanged by any of this.
    """

    async def handle_exception(
        self,
        error: Exception,
        request_or_iterator,
        context: ServicerContext,
        method_name: str,
    ):
        if type(error).__name__ == "AbortError":
            logger.debug(
                "The gRPC call %s was aborted with %s",
                method_name,
                status.status_after_exception(context).name,
            )
            return

        safe_exceptions.log_exception(
            logger,
            logging.ERROR,
            "Exception while handling the gRPC call %s: %s",
            method_name,
            safe_exceptions.describe_exception(error),
            exc=error,
        )

        # noinspection PyBroadException
        try:
            raise error

        except GrpcException as error:
            safe_exceptions.record_exception(trace.get_current_span(), error)
            await _abort(context, error.status_code, error.details)

        except Exception:
            error_details = ErrorDetails(error)
            safe_exceptions.record_exception(trace.get_current_span(), error)
            status.record_telemetry_message(error_details.telemetry_message)
            await _abort(context, error_details.grpc_code, error_details.message)


async def _abort(context: ServicerContext, code: StatusCode, details: str) -> None:
    """
    Abort the call with ``code`` and ``details``, without chaining the handler's
    exception.

    ``context.abort`` raises ``AbortError`` inside the ``except`` that handles
    the handler's exception, so the ``AbortError``'s ``__context__`` is that
    exception. The OpenTelemetry gRPC server interceptor records the
    ``AbortError`` on its span with a stack trace that renders the context, and
    so the handler's exception text with it. Suppressing the context keeps that
    text out of the trace; the client's status and details come from the abort
    arguments and do not change. Any exception ``context.abort`` raises is
    re-raised.
    """
    try:
        await context.abort(code, details)
    except Exception as abort:
        abort.__suppress_context__ = True
        raise
