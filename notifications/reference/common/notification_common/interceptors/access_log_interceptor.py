# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
gRPC access records, from a pair of interceptors.

``get_interceptors`` places ``AccessLogInterceptor`` first (outermost) and
``AccessLogHandlerInterceptor`` last (innermost) when access logs are on.

**Why a pair.** The shape of a call's record depends on whether the servicer
method was entered, which only a layer inside ``AuthInterceptor`` can see. The
status the client receives is settled only outside ``ExceptionInterceptor``.
The record's message is described under **Message** below: for a call
converted through ``ErrorDetails`` it is a telemetry copy that can differ from
the message the client received. The outer interceptor therefore owns the
call's state and writes the terminal records, and the inner one marks the
handler as entered and writes a stream's opening record.

**Message.** A record's message is the status message the client receives,
except for a call that ``ExceptionInterceptor`` converted through
``ErrorDetails`` (any exception other than a ``GrpcException`` or the
handler's own ``context.abort``): there it is the telemetry copy the
interceptor recorded (``interceptors.status.telemetry_message``), which, for a
domain error, is its client message, and which never quotes a non-domain
exception's text. A ``GrpcException`` records no telemetry copy, so its record
carries the exception's details.

**Unwinding.** A unary-unary call whose extractor returns a sequence of
mappings writes one combined record per item instead of one (see
``access_log.hooks.combined_params``), each with ``request.index`` and the
same ``response.status``, on every exit path. On OK, each item record's
``response.detail`` also carries what the handler set for it through
``access_log.set_response_detail``; on any other status every item record
repeats the same error ``response``. Streams never unwind.

**Operation filter.** The outer interceptor applies
``access_log.operation_filter.keeps`` once, when the call starts, to the
call's reported operation. A dropped call is handled like an excluded one:
no state and no wrappers, so it writes no record of any shape on any exit
path. The one exception is an unknown method, which has no operation and is
therefore always logged.

**State handoff.** For each call that is logged, the outer interceptor
creates the call's state (``access_log_call._GrpcCall``) and sets a module
``ContextVar`` to it around ``await continuation(details)``, resetting it in
the same frame, on every exit. The inner interceptor's ``intercept_service``
runs inside that ``continuation`` call, reads the variable, and captures the
state object in its wrapper closures. Nothing reads that variable while the
call runs, so an async generator finalized in another context can never trip
the reset.

**Handler-side functions.** Separately, the outer interceptor makes the call's
state the current call of ``access_log.handler_api`` (``None`` for an
excluded or dropped call) before it resolves the handler, and never resets
it: the value lives as long as the call's task context (see ``handler_api``).
That is how ``set_response_detail`` and ``record_request_message`` reach the
call from inside the handler.
"""

import logging
from contextvars import ContextVar
from typing import AsyncIterator

import grpc
from grpc import StatusCode
from grpc.aio import ServerInterceptor, ServicerContext

from notification_common.access_log import handler_api
from notification_common.access_log import headers as access_headers
from notification_common.access_log import operation_filter
from notification_common.access_log.hooks import (
    AccessLogHooks,
    grpc_default_operation_name,
    reported_operation_name,
    resolve_access_log_hooks,
)
from notification_common.config.observability_config import (
    ACCESS_LOG_EXCLUDED_METHOD_PREFIXES,
    ACCESS_LOG_EXCLUDED_METHODS,
)
from notification_common.interceptors.access_log_call import _GrpcCall
from notification_common.interceptors.status import status_after_exception

logger = logging.getLogger(__name__)

# The call whose handler chain is being resolved. Set by AccessLogInterceptor
# only around `await continuation(details)`, and read only by
# AccessLogHandlerInterceptor.intercept_service, inside that continuation.
_resolving_call: ContextVar[_GrpcCall | None] = ContextVar(
    "notification_common_access_log_call", default=None
)


class AccessLogInterceptor(ServerInterceptor):
    """
    The outer half of the gRPC access log: owns each call and its last record.

    Placed first in the interceptor list, so its wrappers run outside the
    tracing, metrics, exception and authentication interceptors and see the
    status and message the client receives.

    **Exclusions.** A method in ``ACCESS_LOG_EXCLUDED_METHODS`` or the hooks'
    ``excluded_methods`` (matched exactly), or one that starts with a prefix in
    ``ACCESS_LOG_EXCLUDED_METHOD_PREFIXES`` (every version of the discovery
    capabilities package), passes straight through, with no state and no
    record, whether or not the server serves it.

    **Operation filter.** A call whose reported operation the filter drops
    (``access_log.operation_filter.keeps``) passes through the same way: no
    state and no wrappers, so none of its records is written, including a
    call-level record for an authentication refusal or an undecodable
    request, the item records of an unwound call, and a stream's opening,
    message and closing records. When no handler serves the method, the
    unknown-method record below is still written, because an unknown method
    has no operation.

    **Unknown method.** When no handler serves the method, ``continuation``
    returns ``None``. One call-level record is written, with the requested
    method path as ``endpoint``, no ``operation``, and
    ``{"status": 12, "detail": {"code": "UNIMPLEMENTED"}}``, and ``None`` is
    returned, so the runtime answers UNIMPLEMENTED.

    **Undecodable unary request.** The runtime decodes a unary-unary or
    unary-stream request before it runs any wrapped behavior and answers a
    decode failure with UNKNOWN. This interceptor wraps those handlers'
    ``request_deserializer``, so such a call writes one call-level record, with
    ``operation`` and ``{"status": 2, "detail": {"code": "UNKNOWN", "message":
    ...}}``, whose message names the exception class only. A stream request is
    decoded in its request iterator, so its decode failure ends the call like
    any other exception, with a closing record.

    **Unrecorded unary calls.** An oversized request message
    (RESOURCE_EXHAUSTED) on a unary-unary or server-streaming call writes no
    record: the gRPC core rejects it before it reaches the request deserializer
    or the handler. On a client- or bidirectional-streaming call the handler is
    already running, so the call still ends with its closing record. A
    unary-unary or server-streaming call the client cancels before its request
    message arrives runs neither the deserializer nor the handler, so it writes
    no record either.

    **Terminal records.** Every call whose behavior runs writes its terminal
    records exactly once, in one write, on every exit path, mirroring the
    server metrics interceptor's terminal recording:

    - a normal return, or exhaustion of the response stream, records the
      status on the context (a status set with ``set_code``), or OK;
    - an ``Exception``, ``AbortError`` included, records the status the call
      ended with: the aborted status, otherwise UNKNOWN (see
      ``interceptors.status``);
    - when neither recorded, the ``finally`` block records CANCELLED, which
      covers ``asyncio.CancelledError`` (a client cancel, or ``server.stop``
      after its grace) and ``GeneratorExit`` (a response stream closed early).

    The record is call-level when the handler was never entered (for example
    an authentication refusal), combined for a unary-unary call whose handler
    was entered (or one combined record per item, all in one write, when the
    operation's extractor unwound the request; a whole-call failure repeats
    the same error ``response`` on every item record), and the closing record
    (``response.final: true``) for a streaming call whose handler was entered.
    ``response.detail.code`` is the status name, and a status other than OK
    adds ``detail.message`` from ``context.details()``, which holds the
    server-side string, so it is never percent-encoded. On OK, a combined
    record's ``detail`` also carries the keys the handler set through
    ``set_response_detail``, after ``code``, which wins on a clash.

    A client- or bidirectional-streaming call also writes a request-message
    record each time its handler calls ``record_request_message``, at once,
    so before the closing record.

    Writing a record never fails the call: a failure is logged as a WARNING.
    """

    def __init__(self, hooks: AccessLogHooks | None = None) -> None:
        self._hooks = resolve_access_log_hooks(hooks)
        self._excluded_methods = frozenset(ACCESS_LOG_EXCLUDED_METHODS) | frozenset(
            self._hooks.excluded_methods
        )
        # Read the header map now, so its warnings appear at startup.
        access_headers.effective_header_map()

    async def intercept_service(self, continuation, handler_call_details):
        method = handler_call_details.method
        if method in self._excluded_methods or method.startswith(
            ACCESS_LOG_EXCLUDED_METHOD_PREFIXES
        ):
            handler_api.set_current_call(None)
            return await continuation(handler_call_details)

        operation = reported_operation_name(
            grpc_default_operation_name(method), self._hooks
        )
        if not operation_filter.keeps(operation):
            handler_api.set_current_call(None)
            handler = await continuation(handler_call_details)
            if handler is None:
                # An unknown method has no operation, so it is always logged.
                _guarded(
                    lambda: _GrpcCall(
                        handler_call_details, self._hooks
                    ).write_unknown_method()
                )
            return handler

        try:
            call = _GrpcCall(handler_call_details, self._hooks)
        except Exception as exc:
            logger.warning(
                "Could not start the access record of a call: %s",
                type(exc).__name__,
            )
            handler_api.set_current_call(None)
            return await continuation(handler_call_details)

        # Never reset: the value lives as long as the call's task context.
        handler_api.set_current_call(call)
        token = _resolving_call.set(call)
        try:
            handler = await continuation(handler_call_details)
        finally:
            _resolving_call.reset(token)

        if handler is None:
            call.write_unknown_method()
            return None

        call.set_kind(handler)

        if handler.request_streaming and handler.response_streaming:
            return grpc.stream_stream_rpc_method_handler(
                _terminal_stream_response(handler.stream_stream, call),
                handler.request_deserializer,
                handler.response_serializer,
            )
        if handler.request_streaming:
            return grpc.stream_unary_rpc_method_handler(
                _terminal_unary_response(handler.stream_unary, call, streaming=True),
                handler.request_deserializer,
                handler.response_serializer,
            )
        if handler.response_streaming:
            return grpc.unary_stream_rpc_method_handler(
                _terminal_stream_response(handler.unary_stream, call),
                _recording_deserializer(handler.request_deserializer, call),
                handler.response_serializer,
            )
        return grpc.unary_unary_rpc_method_handler(
            _terminal_unary_response(handler.unary_unary, call, streaming=False),
            _recording_deserializer(handler.request_deserializer, call),
            handler.response_serializer,
        )


class AccessLogHandlerInterceptor(ServerInterceptor):
    """
    The inner half of the gRPC access log: marks the handler as entered.

    Placed last in the interceptor list, inside ``AuthInterceptor``, so its
    wrappers run only once every other interceptor let the call through. It
    takes the call's state from ``AccessLogInterceptor`` (see the module
    docstring) and returns the handler unwrapped when there is none, for an
    excluded method or a call the operation filter drops.

    - **Unary request:** marks the handler as entered and computes
      ``request.params`` from the request (the empty default, then the hooks'
      extractor, then redaction). For a unary-unary call, an extractor that
      returns a sequence unwinds the call into one record per item. A
      unary-stream call instead writes its opening record
      (``request.index: 0``) there, before the first response, from a mapping
      only.
    - **Stream request:** marks the handler as entered and hands the handler a
      wrapper of the request iterator. The first message the handler pulls
      computes ``request.params`` and writes the opening record, exactly once.
      The wrapper counts every message it passes, which gives the
      ``request.index`` of the message records the handler writes through
      ``record_request_message``. A handler that reads with ``context.read()``
      instead gets only the closing record, and its ``record_request_message``
      calls write nothing.
    """

    async def intercept_service(self, continuation, handler_call_details):
        call = _resolving_call.get()
        handler = await continuation(handler_call_details)
        if call is None or handler is None:
            return handler

        if handler.request_streaming and handler.response_streaming:
            return grpc.stream_stream_rpc_method_handler(
                _entry_stream_stream(handler.stream_stream, call),
                handler.request_deserializer,
                handler.response_serializer,
            )
        if handler.request_streaming:
            return grpc.stream_unary_rpc_method_handler(
                _entry_stream_unary(handler.stream_unary, call),
                handler.request_deserializer,
                handler.response_serializer,
            )
        if handler.response_streaming:
            return grpc.unary_stream_rpc_method_handler(
                _entry_unary_stream(handler.unary_stream, call),
                handler.request_deserializer,
                handler.response_serializer,
            )
        return grpc.unary_unary_rpc_method_handler(
            _entry_unary_unary(handler.unary_unary, call),
            handler.request_deserializer,
            handler.response_serializer,
        )


def _recording_deserializer(deserializer, call: _GrpcCall):
    """
    Wrap a unary request's deserializer to record a request that fails to decode.

    The runtime decodes a unary request with the outermost handler's
    ``request_deserializer`` before it runs any wrapped behavior, so neither
    the terminal nor the entry wrapper sees a decode failure. This wrapper
    writes the call's one record (see ``_GrpcCall.write_undecodable``) and
    re-raises, so the client still receives what the runtime sends. A stream
    request is decoded inside its request iterator instead, where the decode
    failure reaches the behavior wrappers like any other exception.

    :param deserializer: The handler's request deserializer, or None for raw
        bytes, which cannot fail and is returned unwrapped
    :param call: The call's access-log state
    :return: The deserializer to hand the runtime
    """
    if deserializer is None:
        return None

    def deserialize(serialized: bytes):
        try:
            return deserializer(serialized)
        except Exception as exc:
            exception_name = type(exc).__name__
            _guarded(lambda: call.write_undecodable(exception_name))
            raise

    return deserialize


# Terminal wrappers (AccessLogInterceptor). A unary response covers the
# unary-unary and stream-unary kinds, and a stream response the unary-stream and
# stream-stream kinds.


def _terminal_unary_response(behavior, call: _GrpcCall, *, streaming: bool):
    async def wrapper(request_or_iterator, context: ServicerContext):
        try:
            response = await behavior(request_or_iterator, context)
        except Exception:
            call.finish(status_after_exception(context), context, streaming=streaming)
            raise
        else:
            call.finish(_status_on_return(context), context, streaming=streaming)
            return response
        finally:
            # Reached unrecorded only when the call is cancelled.
            call.finish(StatusCode.CANCELLED, context, streaming=streaming)

    return wrapper


def _terminal_stream_response(behavior, call: _GrpcCall):
    async def wrapper(request_or_iterator, context: ServicerContext):
        try:
            async for response in behavior(request_or_iterator, context):
                yield response
        except Exception:
            call.finish(status_after_exception(context), context, streaming=True)
            raise
        else:
            call.finish(_status_on_return(context), context, streaming=True)
        finally:
            # Reached unrecorded only when the call is cancelled or the
            # response stream is closed early.
            call.finish(StatusCode.CANCELLED, context, streaming=True)

    return wrapper


# Handler-entry wrappers (AccessLogHandlerInterceptor).


def _entry_unary_unary(behavior, call: _GrpcCall):
    async def wrapper(request, context: ServicerContext):
        _guarded(lambda: call.enter(request))
        return await behavior(request, context)

    return wrapper


def _entry_unary_stream(behavior, call: _GrpcCall):
    async def wrapper(request, context: ServicerContext):
        _guarded(lambda: call.enter(None))
        _guarded(lambda: call.open(request))
        async for response in behavior(request, context):
            yield response

    return wrapper


def _entry_stream_unary(behavior, call: _GrpcCall):
    async def wrapper(request_iterator: AsyncIterator, context: ServicerContext):
        _guarded(lambda: call.enter(None))
        return await behavior(_opening_requests(request_iterator, call), context)

    return wrapper


def _entry_stream_stream(behavior, call: _GrpcCall):
    async def wrapper(request_iterator: AsyncIterator, context: ServicerContext):
        _guarded(lambda: call.enter(None))
        async for response in behavior(
            _opening_requests(request_iterator, call), context
        ):
            yield response

    return wrapper


async def _opening_requests(request_iterator: AsyncIterator, call: _GrpcCall):
    """
    Pass the request stream through, opening the call on its first message.

    Every message is counted before it is handed on, so the count tells
    ``record_request_message`` the stream position of the message the handler
    last received.
    """
    async for request in request_iterator:
        call.messages_received += 1
        if not call.opened:
            _guarded(lambda: call.open(request))
        yield request


def _status_on_return(context: ServicerContext) -> StatusCode:
    """Return the status of a call that returned: the one set on it, or OK."""
    try:
        code = context.code()
    except Exception:
        return StatusCode.OK
    return code if isinstance(code, StatusCode) else StatusCode.OK


def _guarded(action) -> None:
    """Run a record-keeping action, logging any failure instead of raising."""
    try:
        action()
    except Exception as exc:
        logger.warning("Access-log bookkeeping failed: %s", type(exc).__name__)
