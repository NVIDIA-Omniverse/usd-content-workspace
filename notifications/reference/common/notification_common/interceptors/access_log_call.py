# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The access-log state of one gRPC call, and the records it writes.

``interceptors.access_log_interceptor`` creates one ``_GrpcCall`` per logged
call and drives it from its wrappers; this module builds and writes the call's
records. A ``_GrpcCall`` is also the current call that the handler-side
functions in ``access_log.handler_api`` reach (``set_response_detail`` and
``record_request_message``).
"""

import logging
from typing import Any, Final

import grpc
from grpc import StatusCode
from grpc.aio import ServicerContext

from notification_common.access_log import handler_api
from notification_common.access_log import headers as access_headers
from notification_common.access_log import records
from notification_common.access_log.hooks import (
    AccessLogHooks,
    CallParams,
    combined_params,
    grpc_default_operation_name,
    reported_operation_name,
    request_params,
)
from notification_common.interceptors.status import telemetry_message

logger = logging.getLogger(__name__)

_TRANSPORT: Final = "gRPC"


class _GrpcCall:
    """The access-log state of one gRPC call."""

    def __init__(self, details: grpc.HandlerCallDetails, hooks: AccessLogHooks):
        self.hooks = hooks
        self.endpoint: str = details.method
        self.operation = reported_operation_name(
            grpc_default_operation_name(details.method), hooks
        )
        self.header_fields = access_headers.grpc_header_fields(
            details.invocation_metadata
        )
        # The handler's kind, set by set_kind once the handler is resolved and
        # before it runs, so the handler-side functions can tell a stream.
        self.request_streaming = False
        self.response_streaming = False
        self.handler_entered = False
        # The params of a unary-unary call's combined record or item records.
        self.params = CallParams(({},), indexed=False)
        # What set_response_detail stored: a dict, a tuple of dicts, or None.
        self.response_detail: Any = None
        self.opened = False
        # The request messages the handler pulled from the request iterator,
        # and the stream position of the last one record_request_message wrote.
        self.messages_received = 0
        self.last_message_recorded: int | None = None
        self.recorded = False

    def set_kind(self, handler: grpc.RpcMethodHandler) -> None:
        """Note whether the handler streams its requests and its responses."""
        self.request_streaming = bool(handler.request_streaming)
        self.response_streaming = bool(handler.response_streaming)

    def enter(self, message: Any | None) -> None:
        """
        Mark the handler as entered, with the params of its unary request.

        A unary-unary call passes its request, whose params may unwind into one
        record per item (see ``combined_params``); the other kinds pass None.
        """
        self.handler_entered = True
        if message is not None:
            self.params = combined_params(
                self.hooks, _TRANSPORT, self.operation, {}, message
            )

    def open(self, message: Any) -> None:
        """Write the opening record once, from the first request message."""
        if self.opened:
            return
        self.opened = True
        params = request_params(self.hooks, _TRANSPORT, self.operation, {}, message)
        _write(lambda: [self._record(request=records.opening_request(params))])

    def store_response_detail(self, detail: Any) -> None:
        """
        Keep the detail ``set_response_detail`` got, for the terminal records.

        Only a unary-unary call whose records are not written yet keeps it;
        every other call ignores it silently.
        """
        if self.recorded or self.request_streaming or self.response_streaming:
            return
        copied = handler_api.copied_detail(self.operation, detail)
        if copied is not None:
            self.response_detail = copied

    def write_request_message(self, params: Any) -> None:
        """
        Write the message record ``record_request_message`` asked for, at once.

        Its ``request.index`` is the stream position of the message the handler
        last pulled from the request iterator (see ``handler_api``).
        """
        if not self.request_streaming:
            logger.warning(
                "record_request_message for operation %r was called in a call "
                "that is not a client- or bidirectional-streaming gRPC call; "
                "writing no record",
                self.operation,
            )
            return
        index = self.messages_received - 1
        if self.recorded or index < 1:
            # After the closing record, before any message, or for message 0,
            # which the opening record describes.
            return
        if index == self.last_message_recorded:
            logger.warning(
                "record_request_message for operation %r was called again for "
                "request message %d; writing no further record",
                self.operation,
                index,
            )
            return
        params = handler_api.copied_params(self.operation, params)
        if params is None:
            return
        self.last_message_recorded = index
        redacted = {
            key: value
            for key, value in params.items()
            if key not in self.hooks.redacted_params
        }
        _write(lambda: [self._record(request=records.indexed_request(index, redacted))])

    def write_unknown_method(self) -> None:
        """Write the call-level record of a method the server does not serve."""
        status = StatusCode.UNIMPLEMENTED
        _write(
            lambda: [
                records.access_record(
                    _TRANSPORT,
                    self.endpoint,
                    header_fields=self.header_fields,
                    response=records.response_object(
                        status.value[0], {"code": status.name}
                    ),
                )
            ]
        )

    def write_undecodable(self, exception_name: str) -> None:
        """
        Write the call-level record of a unary request that failed to decode.

        The runtime answers such a call with UNKNOWN before any wrapped
        behavior runs, so this is the call's only record. The message holds the
        exception's class name only, never the payload or the decode detail.

        :param exception_name: The class name of the deserializer's exception
        """
        if self.recorded:
            return
        self.recorded = True
        status = StatusCode.UNKNOWN
        detail = {
            "code": status.name,
            "message": f"Could not deserialize the request: {exception_name}",
        }
        _write(
            lambda: [
                self._record(response=records.response_object(status.value[0], detail))
            ]
        )

    def finish(
        self, status: StatusCode, context: ServicerContext, *, streaming: bool
    ) -> None:
        """
        Write the call's terminal records, exactly once, in one write.

        A call whose handler was not entered gets a call-level record; a
        unary-unary call a combined record, or one per item when its params
        unwound, each with the same ``response.status``; a streaming call its
        closing record. On OK, the detail the handler set through
        ``set_response_detail`` is added to the combined records.
        """
        if self.recorded:
            return
        self.recorded = True
        _write(lambda: self._terminal_records(status, context, streaming))

    def _terminal_records(
        self, status: StatusCode, context: ServicerContext, streaming: bool
    ) -> list[dict[str, Any]]:
        detail = {"code": status.name}
        if status is not StatusCode.OK:
            message = telemetry_message() or _details(context)
            if message:
                detail["message"] = message
        code = status.value[0]
        if not self.handler_entered:
            return [self._record(response=records.response_object(code, detail))]
        if streaming:
            return [
                self._record(response=records.response_object(code, detail, final=True))
            ]
        requests = records.combined_requests(
            self.params.items, indexed=self.params.indexed
        )
        if status is StatusCode.OK:
            extras = handler_api.details_per_record(
                self.operation,
                self.response_detail,
                len(requests),
                indexed=self.params.indexed,
            )
        else:
            extras = [{}] * len(requests)
        return [
            self._record(
                request=request,
                response=records.response_object(
                    code, handler_api.merged_detail(detail, extra)
                ),
            )
            for request, extra in zip(requests, extras)
        ]

    def _record(self, **parts: Any) -> dict[str, Any]:
        return records.access_record(
            _TRANSPORT,
            self.endpoint,
            header_fields=self.header_fields,
            operation=self.operation,
            **parts,
        )


def _details(context: ServicerContext) -> str | None:
    """Return the call's status message, or None when it cannot be read."""
    try:
        details = context.details()
    except Exception:
        return None
    if isinstance(details, bytes):
        details = details.decode("utf-8", "replace")
    return details if isinstance(details, str) else None


def _write(build) -> None:
    """Build a call's records and write them, logging a failure instead."""
    try:
        accesses = build()
    except Exception as exc:
        logger.warning("Could not build an access record: %s", type(exc).__name__)
        return
    records.write_records(accesses)
