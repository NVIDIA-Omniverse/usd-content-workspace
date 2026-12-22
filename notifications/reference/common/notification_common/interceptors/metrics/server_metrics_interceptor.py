# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import time
import grpc
from typing import Any, AsyncIterator, Dict, Final

from grpc.aio import ServerInterceptor, ServicerContext

from opentelemetry.metrics import Counter, Histogram, UpDownCounter
from grpc import StatusCode

from notification_common.config.observability_config import EXCLUDE_METHODS
from notification_common.interceptors.metrics.labels import (
    ATTR_RPC_GRPC_SERVER_ERROR,
    create_labels,
    create_status_labels,
    SERVER_ERROR_CODES,
)
from notification_common.interceptors.metrics.message_size import get_message_size
from notification_common.interceptors.status import status_after_exception
from notification_common.observability.stream_duration import (
    create_stream_duration_histogram,
)
from opentelemetry.semconv._incubating.metrics.rpc_metrics import (
    create_rpc_server_request_size,
    create_rpc_server_requests_per_rpc,
    create_rpc_server_response_size,
    create_rpc_server_responses_per_rpc,
    create_rpc_server_duration,
)

RPC_SERVER_ACTIVE_REQUESTS = "rpc.server.active_requests"
RPC_SERVER_CALLS = "rpc.server.calls"
RPC_SERVER_ACTIVE_METHODS = "rpc.server.active_methods"
RPC_SERVER_ACTIVE_RESPONSES = "rpc.server.active_responses"
RPC_SERVER_STREAM_DURATION: Final = "rpc.server.stream.duration"

# Terminal recording. Every call that enters one of the four wrappers below
# records exactly one rpc.server.calls increment and exactly one duration
# sample, on every exit path:
#   - a normal return, or exhaustion of the response stream;
#   - an AioRpcError, labeled with its own code (CANCELLED is success-style);
#   - any other Exception, AbortError included, labeled with the status the
#     call ended with: context.code() when abort() set one other than OK,
#     otherwise UNKNOWN;
#   - asyncio.CancelledError, a BaseException that `except Exception` does not
#     catch, raised when the client cancels the call;
#   - GeneratorExit, a BaseException raised at a response stream's `yield` by
#     an early aclose() or by the async-generator finalizer.
# The try and except branches record and set `metrics_recorded`; the finally
# block records, labeled CANCELLED with server_error="false", whenever nothing
# was recorded, which covers both BaseException paths.
#
# A unary-unary or unary-stream request that fails to decode never enters those
# wrappers: the runtime decodes it with the handler's request_deserializer
# first and answers UNKNOWN. _wrap_deserializer records that call instead,
# exactly once, as UNKNOWN, which is what the client receives, with
# rpc.grpc.server_error="false", because the fault is the client's. A stream
# request is decoded inside its request iterator, so its decode failure reaches
# the wrappers as an Exception and keeps its status-derived label.
# An oversized request message (RESOURCE_EXHAUSTED) on a unary-unary or
# server-streaming call is not counted: the gRPC core rejects it before it
# reaches the request deserializer or the handler. On a client- or
# bidirectional-streaming call the handler is already running, so the wrappers
# still record the call. A unary-unary or server-streaming call the client
# cancels before its request message arrives runs neither the deserializer nor
# the handler, so it is not counted either.
#
# A unary-unary call records its duration in rpc.server.duration (ms). The
# three streaming kinds record theirs only in rpc.server.stream.duration (s),
# whose buckets are lifetime-scale; streams never enter rpc.server.duration,
# so it keeps measuring request latency only.


class ServerMetricsInterceptor(ServerInterceptor):
    def __init__(self, meter):
        self.meter = meter

        # Request metrics
        self.request_size: Histogram = create_rpc_server_request_size(meter)
        self.requests_per_rpc: Histogram = create_rpc_server_requests_per_rpc(meter)
        self.active_requests: UpDownCounter = meter.create_up_down_counter(
            RPC_SERVER_ACTIVE_REQUESTS,
            unit="{request}",
            description="In-flight requests",
        )

        # Response metrics
        self.response_size: Histogram = create_rpc_server_response_size(meter)
        self.responses_per_rpc: Histogram = create_rpc_server_responses_per_rpc(meter)
        self.calls: Counter = meter.create_counter(
            RPC_SERVER_CALLS, unit="{count}", description="Total gRPC calls"
        )
        self.active_methods: UpDownCounter = meter.create_up_down_counter(
            RPC_SERVER_ACTIVE_METHODS, unit="{method}", description="In-flight methods"
        )
        self.active_responses: UpDownCounter = meter.create_up_down_counter(
            RPC_SERVER_ACTIVE_RESPONSES,
            unit="{response}",
            description="In-flight responses",
        )
        self.duration: Histogram = create_rpc_server_duration(meter)
        self.stream_duration: Histogram = create_stream_duration_histogram(
            meter,
            RPC_SERVER_STREAM_DURATION,
            "Lifetime of client-, server- and bidirectional-streaming gRPC calls.",
        )

    async def intercept_service(self, continuation, call_details):
        method_name = call_details.method

        if method_name in EXCLUDE_METHODS:
            return await continuation(call_details)

        handler = await continuation(call_details)
        if handler is None:
            return None

        if handler.request_streaming and handler.response_streaming:
            return grpc.stream_stream_rpc_method_handler(
                self._wrap_stream_stream(handler.stream_stream, method_name),
                handler.request_deserializer,
                handler.response_serializer,
            )
        elif handler.request_streaming:
            return grpc.stream_unary_rpc_method_handler(
                self._wrap_stream_unary(handler.stream_unary, method_name),
                handler.request_deserializer,
                handler.response_serializer,
            )
        elif handler.response_streaming:
            return grpc.unary_stream_rpc_method_handler(
                self._wrap_unary_stream(handler.unary_stream, method_name),
                self._wrap_deserializer(
                    handler.request_deserializer, method_name, is_streaming=True
                ),
                handler.response_serializer,
            )
        else:
            return grpc.unary_unary_rpc_method_handler(
                self._wrap_unary_unary(handler.unary_unary, method_name),
                self._wrap_deserializer(
                    handler.request_deserializer, method_name, is_streaming=False
                ),
                handler.response_serializer,
            )

    def _wrap_deserializer(self, deserializer, method_name: str, *, is_streaming):
        """
        Wrap a unary request's deserializer to record a request that fails to decode.

        The runtime decodes a unary request before it runs any wrapped
        behavior and answers a decode failure with UNKNOWN, so the behavior
        wrappers never see that call. This wrapper records it as UNKNOWN, the
        status the client receives, with rpc.grpc.server_error="false",
        because the fault is the client's. It times the call from the start of
        decoding and re-raises. Each interceptor that wraps the deserializer
        records only its own observation, so this composes with the access-log
        interceptor's wrapper.

        :param deserializer: The handler's request deserializer, or None for
            raw bytes, which cannot fail and is returned unwrapped
        :param method_name: The full method path
        :param is_streaming: True for a unary-stream call, whose duration is
            recorded in rpc.server.stream.duration
        :return: The deserializer to hand the runtime
        """
        if deserializer is None:
            return None

        def deserialize(serialized: bytes):
            start = time.time()
            try:
                return deserializer(serialized)
            except Exception:
                # The client sent bytes that do not decode as the method's request.
                self._record_error(
                    method_name,
                    StatusCode.UNKNOWN,
                    start,
                    is_streaming=is_streaming,
                    server_error=False,
                )
                raise

        return deserialize

    def _wrap_unary_unary(self, handler, method_name: str):
        async def wrapper(request, context: ServicerContext):
            labels = create_labels(method_name)
            start = time.time()
            self.active_methods.add(1, labels)
            self.active_requests.add(1, labels)

            metrics_recorded = False

            try:
                self._record_request_size(request, labels)
                response = await handler(request, context)
                self._record_response_size(response, labels)
                self.responses_per_rpc.record(1, labels)
                self._record_success(
                    method_name, context.code(), start, is_streaming=False
                )
                metrics_recorded = True
                return response
            except grpc.aio.AioRpcError as e:
                self._handle_rpc_error(e, method_name, start, is_streaming=False)
                metrics_recorded = True
                raise
            except Exception:
                self._record_error(
                    method_name,
                    self._status_after_exception(context),
                    start,
                    is_streaming=False,
                )
                metrics_recorded = True
                raise
            finally:
                if not metrics_recorded:
                    # Reached when the call is cancelled.
                    self._record_success(
                        method_name, StatusCode.CANCELLED, start, is_streaming=False
                    )

                self.active_methods.add(-1, labels)
                self.active_requests.add(-1, labels)

        return wrapper

    def _wrap_unary_stream(self, handler, method_name: str):
        async def wrapper(request, context: ServicerContext):
            labels = create_labels(method_name)
            start = time.time()
            self.active_methods.add(1, labels)
            self.active_requests.add(1, labels)
            self.active_responses.add(1, labels)

            response_count = 0
            metrics_recorded = False

            try:
                self._record_request_size(request, labels)
                async for response in handler(request, context):
                    response_count += 1
                    self._record_response_size(response, labels)
                    yield response

                self.responses_per_rpc.record(response_count, labels)
                self._record_success(
                    method_name, context.code(), start, is_streaming=True
                )
                metrics_recorded = True
            except grpc.aio.AioRpcError as e:
                self._handle_rpc_error(
                    e,
                    method_name,
                    start,
                    is_streaming=True,
                    response_count=response_count,
                )
                metrics_recorded = True
                raise
            except Exception:
                self._record_error(
                    method_name,
                    self._status_after_exception(context),
                    start,
                    is_streaming=True,
                )
                metrics_recorded = True
                raise
            finally:
                if not metrics_recorded:
                    # Reached when the call is cancelled or the response
                    # stream is closed early.
                    self._record_success(
                        method_name, StatusCode.CANCELLED, start, is_streaming=True
                    )

                self.active_methods.add(-1, labels)
                self.active_requests.add(-1, labels)
                self.active_responses.add(-1, labels)

        return wrapper

    def _wrap_stream_unary(self, handler, method_name: str):
        async def wrapper(request_iterator: AsyncIterator, context: ServicerContext):
            labels = create_labels(method_name)
            start = time.time()
            self.active_methods.add(1, labels)

            request_count = 0
            metrics_recorded = False

            try:

                async def instrumented_iterator():
                    nonlocal request_count
                    async for request in request_iterator:
                        request_count += 1
                        self._record_request_size(request, labels)
                        self.active_requests.add(1, labels)
                        yield request
                        self.active_requests.add(-1, labels)

                response = await handler(instrumented_iterator(), context)
                self._record_response_size(response, labels)

                self.responses_per_rpc.record(1, labels)
                self.requests_per_rpc.record(request_count, labels)
                self._record_success(
                    method_name, context.code(), start, is_streaming=True
                )
                metrics_recorded = True
                return response
            except grpc.aio.AioRpcError as e:
                self._handle_rpc_error(
                    e,
                    method_name,
                    start,
                    is_streaming=True,
                    request_count=request_count,
                )
                metrics_recorded = True
                raise
            except Exception:
                self._record_error(
                    method_name,
                    self._status_after_exception(context),
                    start,
                    is_streaming=True,
                )
                metrics_recorded = True
                raise
            finally:
                if not metrics_recorded:
                    # Reached when the call is cancelled.
                    self._record_success(
                        method_name, StatusCode.CANCELLED, start, is_streaming=True
                    )

                self.active_methods.add(-1, labels)

        return wrapper

    def _wrap_stream_stream(self, handler, method_name: str):
        async def wrapper(request_iterator: AsyncIterator, context: ServicerContext):
            labels = create_labels(method_name)
            start = time.time()
            self.active_methods.add(1, labels)
            self.active_responses.add(1, labels)

            request_count = 0
            response_count = 0
            metrics_recorded = False

            try:

                async def instrumented_requests():
                    nonlocal request_count
                    async for request in request_iterator:
                        request_count += 1
                        self._record_request_size(request, labels)
                        self.active_requests.add(1, labels)
                        yield request
                        self.active_requests.add(-1, labels)

                async for response in handler(instrumented_requests(), context):
                    response_count += 1
                    self._record_response_size(response, labels)
                    yield response

                self.requests_per_rpc.record(request_count, labels)
                self.responses_per_rpc.record(response_count, labels)
                self._record_success(
                    method_name, context.code(), start, is_streaming=True
                )
                metrics_recorded = True
            except grpc.aio.AioRpcError as e:
                self._handle_rpc_error(
                    e,
                    method_name,
                    start,
                    is_streaming=True,
                    request_count=request_count,
                    response_count=response_count,
                )
                metrics_recorded = True
                raise
            except Exception:
                self._record_error(
                    method_name,
                    self._status_after_exception(context),
                    start,
                    is_streaming=True,
                )
                metrics_recorded = True
                raise
            finally:
                if not metrics_recorded:
                    # Reached when the call is cancelled or the response
                    # stream is closed early. The message counts keep their
                    # rule of being recorded only once a request has arrived.
                    if request_count > 0:
                        self.requests_per_rpc.record(request_count, labels)
                        self.responses_per_rpc.record(response_count, labels)
                    self._record_success(
                        method_name, StatusCode.CANCELLED, start, is_streaming=True
                    )

                self.active_methods.add(-1, labels)
                self.active_responses.add(-1, labels)

        return wrapper

    @staticmethod
    def _status_after_exception(context: ServicerContext) -> StatusCode:
        """
        Return the status a call that raised an Exception ended with.

        This delegates to ``notification_common.interceptors.status``, the
        single home of the rule, which the access-log interceptor shares.
        """
        return status_after_exception(context)

    def _handle_rpc_error(
        self,
        error: grpc.aio.AioRpcError,
        method_name: str,
        start_time: float,
        is_streaming: bool = False,
        request_count: int = 0,
        response_count: int = 0,
    ):
        status_code = error.code()

        # Record counters for streaming RPCs if applicable
        labels = create_labels(method_name)
        if is_streaming and request_count > 0:
            self.requests_per_rpc.record(request_count, labels)

        if is_streaming and response_count > 0:
            self.responses_per_rpc.record(response_count, labels)

        if status_code == StatusCode.CANCELLED:
            self._record_success(method_name, status_code, start_time, is_streaming)
        else:
            self._record_error(method_name, status_code, start_time, is_streaming)

    def _record_request_size(self, request: Any, labels: Dict[str, str]):
        size = get_message_size(request)
        self.request_size.record(size, labels)

    def _record_response_size(self, response: Any, labels: Dict[str, str]):
        size = get_message_size(response)
        self.response_size.record(size, labels)

    # In _record_success and _record_error, is_streaming selects the duration
    # instrument rather than skipping the record: True records the call's
    # lifetime in rpc.server.stream.duration (s), and False records its
    # duration in rpc.server.duration (ms).

    def _record_success(
        self,
        method_name: str,
        code: StatusCode,
        start_time: float,
        is_streaming: bool = False,
    ):
        if code is None:
            code = StatusCode.OK

        labels = create_status_labels(method_name, code)
        self.calls.add(1, labels)
        self._record_duration(labels, start_time, is_streaming)

    def _record_error(
        self,
        method_name: str,
        status_code: StatusCode,
        start_time: float,
        is_streaming: bool = False,
        *,
        server_error: bool | None = None,
    ):
        """
        Record a call that ended in an error.

        By default, rpc.grpc.server_error is derived from the status code:
        "true" for UNKNOWN or a SERVER_ERROR_CODES member, "false" otherwise.

        :param method_name: The full method path
        :param status_code: The status the call ended with; None records UNKNOWN
        :param start_time: The time the call started, from time.time()
        :param is_streaming: Selects the duration instrument
        :param server_error: An explicit rpc.grpc.server_error value that
            overrides the status-derived one. It exists for a request that fails
            to decode, which ends in UNKNOWN, the status the client receives,
            but is the client's fault, so the decode-failure path passes False.
            None, the default, derives the value from the status code.
        """
        if status_code is None:
            status_code = StatusCode.UNKNOWN

        if server_error is None:
            server_error = (
                status_code in SERVER_ERROR_CODES or status_code == StatusCode.UNKNOWN
            )

        labels = create_status_labels(method_name, status_code)
        labels[ATTR_RPC_GRPC_SERVER_ERROR] = "true" if server_error else "false"

        self.calls.add(1, labels)
        self._record_duration(labels, start_time, is_streaming)

    def _record_duration(
        self, labels: Dict[str, str], start_time: float, is_streaming: bool
    ):
        elapsed = time.time() - start_time
        if is_streaming:
            self.stream_duration.record(elapsed, labels)
        else:
            self.duration.record(elapsed * 1000, labels)
