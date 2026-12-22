# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from opentelemetry import metrics
from opentelemetry.instrumentation import grpc as otel_grpc_instrumentation

from notification_common import header_forwarding
from notification_common.access_log.hooks import (
    AccessLogHooks,
    resolve_access_log_hooks,
)
from notification_common.config.auth_settings import auth_settings
from notification_common.config.common_settings import common_settings
from notification_common.config.metadata import project_name
from notification_common.config import observability_config
from notification_common.interceptors import (
    access_log_interceptor,
    auth_interceptor,
    exception_interceptor,
    header_forwarding_interceptor,
)
from notification_common.interceptors.metrics import server_metrics_interceptor


async def get_interceptors(access_log_hooks: AccessLogHooks | None = None):
    """
    Return the gRPC server's interceptors, outermost first.

    The list is ``[AccessLogInterceptor?, HeaderForwardingInterceptor?, otel
    tracing?, ServerMetricsInterceptor?, ExceptionInterceptor,
    AuthInterceptor?, AccessLogHandlerInterceptor?]``. The two access-log
    interceptors are present only when ``common_settings.access_log_enabled``
    is on, and always as a pair: the first sees the status the client
    receives, and the last sees whether the handler was entered (see
    ``interceptors.access_log_interceptor``). ``HeaderForwardingInterceptor``
    is present only when ``OMNI_EVENTS_FORWARD_HEADERS`` lists a header that
    may be forwarded; it sits before ``AuthInterceptor``, so the user-info call
    made during authentication carries the captured headers.

    :param access_log_hooks: The service's access-log hooks, as returned by
        ``access_log_hooks()``; None means the library defaults
    :return: The interceptors
    :raises TypeError: If ``access_log_hooks`` is neither None nor an
        ``AccessLogHooks``
    """
    hooks = resolve_access_log_hooks(access_log_hooks)
    access_logging = common_settings.access_log_enabled
    interceptors = []

    if access_logging:
        interceptors.append(access_log_interceptor.AccessLogInterceptor(hooks))

    if header_forwarding.forward_header_names():
        interceptors.append(header_forwarding_interceptor.HeaderForwardingInterceptor())

    if common_settings.tracing_enabled:
        interceptors.append(
            otel_grpc_instrumentation.aio_server_interceptor(
                filter_=observability_config.create_instrumentation_exclude_filter()
            )
        )

    if common_settings.metrics_enabled:
        meter = metrics.get_meter_provider().get_meter(project_name())
        interceptors.append(server_metrics_interceptor.ServerMetricsInterceptor(meter))

    interceptors.append(exception_interceptor.ExceptionInterceptor())

    # Only add auth interceptor if authentication is enabled
    if auth_settings.authentication_enabled():
        interceptors.append(auth_interceptor.AuthInterceptor())

    if access_logging:
        interceptors.append(access_log_interceptor.AccessLogHandlerInterceptor())

    return interceptors
