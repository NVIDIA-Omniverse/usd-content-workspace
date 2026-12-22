# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""gRPC capture of the headers that ``header_forwarding`` forwards."""

import logging

import grpc

from notification_common import header_forwarding

logger = logging.getLogger(__name__)


class HeaderForwardingInterceptor(grpc.aio.ServerInterceptor):
    """
    Capture each call's forwarded headers before authentication runs.

    ``get_interceptors`` installs it only when ``OMNI_EVENTS_FORWARD_HEADERS``
    lists a header that may be forwarded, directly after
    ``AccessLogInterceptor`` (first when access logs are off), so it runs
    before ``AuthInterceptor`` and the user-info call made during
    authentication carries the headers.

    **Capture without a reset.** ``intercept_service`` captures the listed
    headers from ``invocation_metadata`` into the current context and returns
    ``await continuation(details)`` unchanged: the identical handler object,
    or ``None`` for an unknown method. The handler is never rewrapped, so its
    ``request_deserializer`` and the access-log and metrics wrappers around it
    are untouched. The variable is never reset, because the value has to
    outlive ``intercept_service`` and stay set while the handler runs. That
    relies on grpc running each RPC in its own task, resolving the
    interceptor chain and then running the handler in that same coroutine
    (verified in grpc v1.78.0 ``server.pyx.pxi``: the per-RPC task at
    ``:776-780``; the chain awaited inline at ``:354-362`` and ``:370-386``;
    the handler at ``:795-848``, ``:406-411`` and ``:460-501``). The value
    therefore lives exactly as long as the RPC task's context, on every exit
    path: a normal return, an abort, and a cancel (``:769``). The
    authentication context relies on the same lifetime
    (``auth_interceptor.AuthInterceptor``). A grpc that ran the handler in
    another task would break both.

    A capture failure logs a WARNING naming the exception class only, and the
    call proceeds with nothing captured.
    """

    def __init__(self) -> None:
        # Read the list now, so its warnings appear at startup.
        header_forwarding.forward_header_names()

    async def intercept_service(self, continuation, handler_call_details):
        try:
            captured = header_forwarding.capture_grpc_metadata(
                handler_call_details.invocation_metadata
            )
        except Exception as exc:
            logger.warning(
                "Could not capture the forwarded headers of a call: %s",
                type(exc).__name__,
            )
        else:
            header_forwarding.set_captured_headers(captured)
        return await continuation(handler_call_details)
