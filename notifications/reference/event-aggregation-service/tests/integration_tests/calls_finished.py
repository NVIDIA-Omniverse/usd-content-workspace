# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""A test-only gRPC server interceptor that tells a test when the server has
finished the calls it was handling.

A test that reads what the server writes at the end of a call, such as an
access record, reads it only after awaiting `CallsFinished.wait()`. The client
holding the call's status is not enough: on a refused call, `context.abort`
sends the status before it raises, so the interceptors outside the one that
aborted, notification-common's access-log interceptor among them, finish
after the client may already have the status. The client and the server share
the test's event loop, so under load the test can resume first and read
before the record is written.
"""

import asyncio

import grpc


class CallsFinished(grpc.aio.ServerInterceptor):
    """Counts the unary calls whose handler is running; `wait()` returns once
    none is.

    It must be the first interceptor in the server's list, which makes it the
    outermost: its wrapper's `finally` runs after every inner interceptor's
    wrapper has finished, the access-log interceptor's terminal record write
    included. Every way a handler exits reaches that `finally`: a return, an
    exception (the `AbortError` that `context.abort` raises among them) and a
    cancellation, from the client or from the server stopping.

    There is no timeout. The tests freeze the loop's clock, so a timeout would
    never fire, and none is needed: a wait can only be blocked by a handler
    that is still running. A call whose handler never runs, for example one
    the gRPC core refuses for its size, is never counted, so `wait()` does not
    wait for it.

    Request-streaming and response-streaming handlers pass through untracked;
    the service has only unary methods.
    """

    def __init__(self) -> None:
        self._running = 0
        self._idle = asyncio.Event()
        self._idle.set()

    async def intercept_service(self, continuation, handler_call_details):
        handler = await continuation(handler_call_details)
        if handler is None or handler.request_streaming or handler.response_streaming:
            return handler
        return grpc.unary_unary_rpc_method_handler(
            self._tracked(handler.unary_unary),
            request_deserializer=handler.request_deserializer,
            response_serializer=handler.response_serializer,
        )

    def _tracked(self, behavior):
        async def wrapper(request, context):
            self._running += 1
            self._idle.clear()
            try:
                return await behavior(request, context)
            finally:
                self._running -= 1
                if not self._running:
                    self._idle.set()

        return wrapper

    async def wait(self) -> None:
        """Return once no call's handler is running."""
        await self._idle.wait()
