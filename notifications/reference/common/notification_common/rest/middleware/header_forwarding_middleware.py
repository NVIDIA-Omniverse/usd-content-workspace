# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""REST capture of the headers that ``header_forwarding`` forwards."""

from starlette.types import ASGIApp, Receive, Scope, Send

from notification_common import header_forwarding


class HeaderForwardingMiddleware:
    """
    Capture each REST request's forwarded headers before authentication runs.

    **Placement.** ``NotificationRestServer.build_middleware_stack`` installs
    this pure-ASGI layer only when ``OMNI_EVENTS_FORWARD_HEADERS`` lists a
    header that may be forwarded, just inside ``AccessLogMiddleware`` and
    outside ``ServerErrorMiddleware``, so it runs before the authentication
    middleware and the user-info call made during authentication carries the
    captured headers.

    **Lifetime.** For an ``http`` scope it captures the listed headers into
    the current context, runs the application, and restores the previous value
    when the application returns or raises, which is after a streamed or SSE
    body ends. The handler, an SSE body and the tasks they create inherit the
    value; so does the child task that each ``BaseHTTPMiddleware`` layer runs
    the rest of the stack in, because that task copies the context. Every
    other scope (lifespan and websocket) passes straight through.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        # Read the list now, so its warnings appear at startup.
        header_forwarding.forward_header_names()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        token = header_forwarding.set_captured_headers(
            header_forwarding.capture_rest_headers(scope["headers"])
        )
        try:
            await self.app(scope, receive, send)
        finally:
            header_forwarding.reset_captured_headers(token)
