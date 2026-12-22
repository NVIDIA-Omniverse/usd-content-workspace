# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REST access records, as one pure-ASGI layer, and the functions that add to them.

``record_rejection`` is public; ``record_error_message`` is the library's own
hook for the error-handling middleware and the ``HTTPException`` handler.
"""

import logging
from collections.abc import Callable
from typing import Any, Final

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from notification_common.access_log import handler_api
from notification_common.access_log import headers as access_headers
from notification_common.access_log import operation_filter
from notification_common.access_log import records
from notification_common.access_log.hooks import (
    AccessLogHooks,
    resolve_access_log_hooks,
)
from notification_common.config.common_settings import common_settings
from notification_common.config.observability_config import (
    ACCESS_LOG_EXCLUDED_PATHS,
)
from notification_common.rest.event_stream import is_event_stream
from notification_common.rest.middleware.access_log_call import _RestCall

logger = logging.getLogger(__name__)

# The scope key that carries a request's access-log state. Every layer inside
# AccessLogMiddleware, BaseHTTPMiddleware layers and exception handlers
# included, receives the same scope dict, so record_rejection finds the state
# here; a shallow copy of the scope still refers to the same state object.
_STATE_KEY: Final = "notification_common.access_log"

# The _STATE_KEY value of a request the operation filter drops, so that
# record_rejection and record_error_message write and keep nothing for it.
_DROPPED: Final = object()

# The status of a request whose response never started: 499 (the de facto
# "client closed request") when the request was cancelled before any response
# started, and 500 (what uvicorn answers) when an Exception escaped. A failed
# send is neither: send_wrapper records the status before it forwards the
# response start, so such a request is recorded with the status the
# application was sending.
_STATUS_CLIENT_CLOSED: Final = 499
_STATUS_SERVER_ERROR: Final = 500


def _excluded_paths(hooks: AccessLogHooks) -> frozenset[str]:
    """Return the exact paths that produce no record: defaults plus the hooks'."""
    return frozenset(ACCESS_LOG_EXCLUDED_PATHS) | frozenset(hooks.excluded_paths)


class AccessLogMiddleware:
    """
    Write the access records of every REST request, around the whole stack.

    **Placement.** ``NotificationRestServer.build_middleware_stack`` installs
    this layer just inside ``TracingMiddleware`` and outside
    ``ServerErrorMiddleware``, so it sees every request that any inner layer
    answers: CORS, authentication, error handling, any middleware a service
    adds with ``add_middleware``, and the route. It is always installed;
    ``common_settings.access_log_enabled`` is read on every request, and with
    it off, for a non-HTTP scope (lifespan and websocket), and for an excluded
    path (``ACCESS_LOG_EXCLUDED_PATHS`` plus the hooks' ``excluded_paths``,
    matched exactly), the request passes straight through.

    **Operation filter.** Once the route is resolved, a request whose reported
    operation the filter drops (``access_log.operation_filter.keeps``) passes
    through too, with the server's own ``receive`` and ``send``, so it writes
    no record of any shape and no body is copied. Its scope is marked, so
    ``record_rejection`` writes nothing for it either, a 401, 413 or 422
    included. A request that matched no route has no operation and is always
    logged.

    **Handler-side functions.** For a logged request, the request's state is
    the current call of ``access_log.handler_api`` while the application runs
    (``None`` for a dropped request), and is reset when the request ends. That
    is how ``set_response_detail`` reaches the request from its handler.

    **Classification.** The route is resolved through ``route_matching`` when
    the request arrives, before the application runs. At the end of the
    request, on every exit path, exactly one of these applies:

    1. No route fully matched (a 404, a 405, a slash redirect, or a CORS
       preflight that ``CORSMiddleware`` answered): one call-level record with
       the raw ``{METHOD} {path}`` endpoint and no ``operation``.
    2. A route matched but its handler was not reached: Starlette never
       dispatched to it (``scope["endpoint"]`` is unset, because a layer in
       front of routing answered), or the request was marked rejected through
       ``record_rejection`` (which the wrapper that ``NotificationRestServer``
       installs over FastAPI's default request-validation handler does for a
       422, and the authentication middleware for a 401). One call-level
       record with ``operation``, and ``detail.message`` when a message was
       recorded through ``record_rejection`` or ``record_error_message`` (an
       exception the error-handling middleware converted before routing,
       for example).
    3. The handler was reached and the response did not start as
       ``text/event-stream``: one combined record with ``request.params``, or,
       when the operation's extractor returned a sequence, one combined
       record per item (``request.index`` from 0, each with the same
       ``response.status``), all in one write. Another streamed body writes
       its record(s) when it ends.
    4. The handler was reached and the response started as
       ``text/event-stream`` (the rule of
       ``notification_common.rest.event_stream.is_event_stream``, which the
       stream-duration histogram shares): the opening record
       (``request.index: 0`` and ``request.params``) is written when the
       response starts, before that message is forwarded, and the closing
       record (``response.final: true``) when the request ends, including on
       a client disconnect, cancellation and shutdown. This deliberately
       extends the specification's gRPC-only streaming shape to server-sent
       events.

    **Status.** ``response.status`` is the status the application started its
    response with, recorded before the start message is forwarded, so a request
    whose ``send`` then fails keeps the status the application was sending.
    When no response started, it is the status passed to ``record_rejection``
    for a rejected request, otherwise 500 when an Exception escaped, and
    otherwise 499: the request was cancelled before any response started. Under
    uvicorn, a client that leaves before the response starts does not cancel
    the request, so it is recorded with the status the application went on to
    send. A stream's closing record keeps the status the stream started with,
    200 after a client disconnect included.

    **Detail.** REST ``response.detail`` never comes from a response body. A
    call-level record carries ``{"message": ...}`` when a message was recorded
    through ``record_rejection`` or ``record_error_message``; for an unknown
    route, only a ``record_rejection`` message counts (the authentication
    middleware's 401, for example). A combined record with a status of 400 or
    more carries ``{"message": ...}`` when a message was recorded, through
    ``record_rejection`` or ``record_error_message`` (the error-handling
    middleware's telemetry copy of an exception's message, or a ``str``
    ``HTTPException`` detail); every item record of an unwound call repeats
    it. A combined record with a status below 400 carries what the handler set
    through ``set_response_detail``: one mapping on every record, or one
    element per item record. A stream's records never carry either, and an
    unknown route's record never carries service detail.

    **Params.** ``request.params`` holds the route's declared path and query
    parameters that the request carries, keyed by their wire names; the hooks'
    extractor for the operation then replaces them, and the hooks' redaction
    list removes keys, from every item of an unwound call. A query key the
    route does not declare is never copied. The extractor runs once per call:
    at response start for a stream's opening record, otherwise when the
    request ends.

    **Body capture.** While access logs are on, and only for a request that
    matched an operation with a params extractor, the application is handed a
    ``receive`` wrapper that keeps a copy of each request body chunk the
    application reads; the extractor receives the joined bytes as
    ``ParamsInput.body``. The copy is released once the extractor has taken
    it, and when the request ends, on every exit path, and the body itself is
    never written. A request answered before its handler ran never runs its
    extractor, so its copy is released, and copying stops, as soon as
    ``record_rejection`` marks it or a response starts while its handler has
    not been reached (the test that classification uses); that second release
    comes before the start is forwarded. Every other request gets the server's
    own ``receive``.

    Writing a record never fails the request: a failure is logged as a WARNING
    and the request proceeds.
    """

    def __init__(self, app: ASGIApp, hooks: AccessLogHooks | None = None) -> None:
        self.app = app
        self._hooks = resolve_access_log_hooks(hooks)
        self._excluded_paths = _excluded_paths(self._hooks)
        if common_settings.access_log_enabled:
            # Read the header map now, so its warnings appear at startup.
            access_headers.effective_header_map()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or not common_settings.access_log_enabled
            or scope["path"] in self._excluded_paths
        ):
            await self.app(scope, receive, send)
            return

        try:
            call = _RestCall(scope, self._hooks)
        except Exception as exc:
            logger.warning(
                "Could not start the access record of a request: %s",
                type(exc).__name__,
            )
            await self.app(scope, receive, send)
            return

        if not operation_filter.keeps(call.operation):
            scope[_STATE_KEY] = _DROPPED
            token = handler_api.set_current_call(None)
            try:
                await self.app(scope, receive, send)
            finally:
                handler_api.reset_current_call(token)
            return

        scope[_STATE_KEY] = call
        token = handler_api.set_current_call(call)
        try:
            await self._logged(call, scope, receive, send)
        finally:
            handler_api.reset_current_call(token)

    async def _logged(
        self, call: _RestCall, scope: Scope, receive: Receive, send: Send
    ) -> None:
        """Run the application for a logged request and write its records."""
        app_receive = receive
        if call.capturing:

            async def capturing_receive() -> Message:
                message = await receive()
                call.capture(message)
                return message

            app_receive = capturing_receive

        status: int | None = None
        opened = False
        escaped: BaseException | None = None

        async def send_wrapper(message: Message) -> None:
            nonlocal status, opened
            if message["type"] == "http.response.start":
                status = message["status"]
                if not call.handler_reached(scope):
                    # A response that starts before the handler was reached
                    # answers the request, so its extractor never runs: drop
                    # the copy and stop copying. This comes before the start
                    # is forwarded, so a send that blocks or raises does not
                    # keep the copy alive.
                    call.release_body()
                elif is_event_stream(message.get("headers", ())):
                    opened = True
                    _write(lambda: [call.opening_record(scope)])
            await send(message)

        try:
            await self.app(scope, app_receive, send_wrapper)
        except BaseException as exc:
            escaped = exc
            raise
        finally:
            _write(lambda: _final_records(call, scope, status, opened, escaped))
            call.release_body()


def _final_records(
    call: _RestCall,
    scope: Scope,
    started: int | None,
    opened: bool,
    escaped: BaseException | None,
) -> list[dict[str, Any]]:
    """Return the records written when a request ends (see AccessLogMiddleware)."""
    call.finished = True
    status = started
    if status is None and call.rejected:
        status = call.status
    if status is None:
        # No response started, so send never ran: send_wrapper records the
        # status before forwarding the start. That leaves 500 when an
        # Exception escaped, otherwise 499: the request was cancelled before
        # any response started.
        server_error = isinstance(escaped, Exception)
        status = _STATUS_SERVER_ERROR if server_error else _STATUS_CLIENT_CLOSED

    if opened:
        return [call.closing_record(status)]
    if not call.handler_reached(scope):
        return [call.call_level_record(status)]
    return call.combined_records(scope, status)


def _write(build: Callable[[], list[dict[str, Any]]]) -> None:
    """Build a request's records and write them, logging a failure instead."""
    try:
        accesses = build()
    except Exception as exc:
        logger.warning("Could not build an access record: %s", type(exc).__name__)
        return
    records.write_records(accesses)


def record_rejection(scope: Scope, status: int, *, message: str | None = None) -> None:
    """
    Record that a REST request was answered before its handler ran.

    Call it from a service's own REST middleware once that middleware has
    decided to answer a request itself, before it answers and before it reads
    any more of the request body, for example before a 413 for an oversized
    body: from then on the access-log layer keeps no copy of that body. The
    request then yields **exactly one** call-level access record, carrying
    the route's ``operation`` when the request matched a route, and
    ``response.detail.message`` when ``message`` is given. Call it only when
    answering the request yourself: a request that is passed on to the next
    layer afterwards is still recorded as rejected.

    - **Inside the library's stack** (a layer added with ``add_middleware`` or
      ``app.middleware("http")``, which run inside the access-log layer): the
      request is marked as rejected and ``message`` is stored, the body copy
      kept for the params extractor is dropped and copying stops (the
      extractor never runs for a rejected request), and the access-log layer
      writes the record when the request ends, with the status the response
      actually started with (``status`` when none started). Such layers are
      recorded as call-level automatically, without this call, whenever they
      answer before routing; the call adds the message and covers a layer
      that answers after routing.
    - **Outside the library's layers** (a subclass whose
      ``build_middleware_stack`` wraps ``super().build_middleware_stack()``):
      the record is built from ``scope`` and the application's
      ``access_log_hooks()``, and written immediately, with ``status``.

    It does nothing when access logs are off, for a non-HTTP scope, for a
    path excluded from the access log, and for a request whose operation the
    operation filter drops, inside the stack or outside it. It never raises: a
    failure is logged as a WARNING.

    :param scope: The ASGI scope of the request being answered
    :param status: The HTTP status code of the answer
    :param message: An optional message for ``response.detail.message``
    """
    try:
        if scope.get("type") != "http" or not common_settings.access_log_enabled:
            return
        call = scope.get(_STATE_KEY)
        if call is _DROPPED:
            return
        if isinstance(call, _RestCall):
            call.reject(status, message)
            return

        app = scope.get("app")
        provider = getattr(type(app), "access_log_hooks", None)
        hooks = resolve_access_log_hooks(provider() if provider else None)
        if scope["path"] in _excluded_paths(hooks):
            return
        call = _RestCall(scope, hooks)
        if not operation_filter.keeps(call.operation):
            return
        call.reject(status, message)
        access = call.call_level_record(status)
    except Exception as exc:
        logger.warning(
            "Could not record the rejection of a request: %s", type(exc).__name__
        )
        return
    records.write_record(access)


def record_error_message(scope: Scope, message: str | None) -> None:
    """
    Record the error message of a REST request that failed.

    The library calls it, never a service: the error-handling middleware with
    ``ErrorDetails(e).telemetry_message``, the same text a gRPC record of the
    same exception carries, and the wrapper ``NotificationRestServer``
    installs over FastAPI's default ``HTTPException`` handler with a non-empty
    ``str`` ``detail``. The request's combined record, when its status is 400
    or more, or its call-level record carries it as
    ``response.detail.message``.

    The message is kept only for a request that matched a route and has no
    message yet, so a message given to ``record_rejection`` wins. It does
    nothing for a request with no access-log state (access logs off, an
    excluded path, a non-HTTP scope), for one the operation filter dropped,
    and for an empty message, and it records nothing for an unknown route, as
    a gRPC unknown-method record carries no message. It never raises: a
    failure is logged as a WARNING.

    :param scope: The ASGI scope of the request
    :param message: The message to record
    """
    try:
        call = scope.get(_STATE_KEY)
        if (
            isinstance(call, _RestCall)
            and call.match is not None
            and call.message is None
            and message
        ):
            call.message = message
    except Exception as exc:
        logger.warning(
            "Could not record the error message of a request: %s",
            type(exc).__name__,
        )
