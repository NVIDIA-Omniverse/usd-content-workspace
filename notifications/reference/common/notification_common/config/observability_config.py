# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import logging
import os

import opentelemetry.exporter.otlp.proto.grpc.metric_exporter as metrics_exporter
import opentelemetry.exporter.otlp.proto.grpc.trace_exporter as trace_exporter
import opentelemetry.sdk.metrics as otel_sdk_metrics
import opentelemetry.sdk.metrics.export as otel_sdk_metrics_export
import opentelemetry.sdk.trace as otel_sdk_trace
import opentelemetry.sdk.trace.export as otel_sdk_trace_export
import opentelemetry.sdk.trace.sampling as otel_sdk_trace_sampling
from opentelemetry import metrics
from opentelemetry import propagate
from opentelemetry import trace
from opentelemetry.instrumentation import aio_pika as aio_pika_instrumentor
from opentelemetry.instrumentation import logging as logging_instrumentor
from opentelemetry.instrumentation.grpc.filters import (
    any_of,
    negate,
    health_check,
    service_name,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.trace.propagation.tracecontext import (
    TraceContextTextMapPropagator,
)

from nvidia.omniverse.discovery.capabilities.v2alpha import capabilities_service_pb2

from notification_common.config.common_settings import common_settings
from notification_common.config import metadata

logger = logging.getLogger(__name__)

# Full name of the Discovery CapabilitiesService, derived from the generated
# descriptor so this is the single source of truth for the service name across
# the auth/metrics exemptions, the tracing filter, and the reflection/health
# wiring in notification_server (which imports CAPABILITIES_SERVICE_NAME from
# here). Deriving it from the descriptor keeps those sites from drifting.
CAPABILITIES_SERVICE_NAME = capabilities_service_pb2.DESCRIPTOR.services_by_name[
    "CapabilitiesService"
].full_name
_CAPABILITIES_LIST_SERVICES_METHOD = f"/{CAPABILITIES_SERVICE_NAME}/ListServices"

# Methods that should be excluded from observability instrumentation.
#
# NOTE: this tuple has THREE consumers and doubles as an auth-exemption list,
# so edits here change auth behavior:
#   - AuthInterceptor (interceptors/auth_interceptor.py) skips authentication
#     for these methods, keeping them unauthenticated.
#   - ServerMetricsInterceptor (interceptors/metrics/server_metrics_interceptor.py)
#     skips metrics instrumentation for these methods.
#   - The tracing exclusion uses the separate service-name filter below
#     (create_instrumentation_exclude_filter), not this tuple.
#   - The access log is NOT a consumer: it has its own lists,
#     ACCESS_LOG_EXCLUDED_METHODS and ACCESS_LOG_EXCLUDED_METHOD_PREFIXES
#     below, so editing one never changes the other.
# The Discovery CapabilitiesService ListServices RPC is unauthenticated by
# design so the discovery scan can reach it without credentials.
EXCLUDE_METHODS = (
    "/grpc.health.v1.Health/Check",
    "/grpc.health.v1.Health/Watch",
    "/grpc.reflection.v1alpha.ServerReflection/ServerReflectionInfo",
    _CAPABILITIES_LIST_SERVICES_METHOD,
)

# The gRPC methods that never produce an access record, matched exactly. Health
# and reflection are infrastructure calls, which the access-log specification
# says are never logged, even when they fail. Capability discovery is excluded
# by package below, in ACCESS_LOG_EXCLUDED_METHOD_PREFIXES.
#
# This is a literal list of its own, deliberately not derived from
# EXCLUDE_METHODS: that tuple is also the auth exemption, so sharing it would
# let an access-log edit change which methods are authenticated, and the other
# way round. It also differs from EXCLUDE_METHODS on purpose. It holds methods
# this server does not serve (they are answered UNIMPLEMENTED) but that probes
# send, because such a probe is an infrastructure or discovery call too:
# grpc.health.v1.Health/List, which the upstream health protocol defines but
# grpcio-health-checking does not serve, and the grpc.reflection.v1 method,
# which reflection clients that support both versions probe before the served
# v1alpha.
#
# A service adds its own non-business methods through
# AccessLogHooks.excluded_methods, which extends this list (and the prefixes
# below) rather than replacing it, and is matched exactly too.
ACCESS_LOG_EXCLUDED_METHODS = (
    "/grpc.health.v1.Health/Check",
    "/grpc.health.v1.Health/List",
    "/grpc.health.v1.Health/Watch",
    "/grpc.reflection.v1alpha.ServerReflection/ServerReflectionInfo",
    "/grpc.reflection.v1.ServerReflection/ServerReflectionInfo",
)

# The gRPC method-path prefixes that never produce an access record: every
# method of the discovery capabilities package, in any version, served or not.
# Discovery clients probe more than the version this server serves: the
# platform's discovery scan asks for the v2beta CapabilitiesService/ListServices
# first and falls back to v2alpha when that is answered UNIMPLEMENTED, so each
# scan used to write an unknown-method record for the v2beta probe. Matching the whole
# package covers v2alpha, v2beta and any later version without a library
# release per version. The package holds discovery methods only, so no business
# method is ever matched. Like ACCESS_LOG_EXCLUDED_METHODS, this is a literal,
# never derived from CAPABILITIES_SERVICE_NAME or EXCLUDE_METHODS, and
# EXCLUDE_METHODS, the auth exemption, is unchanged by it.
ACCESS_LOG_EXCLUDED_METHOD_PREFIXES = ("/nvidia.omniverse.discovery.capabilities.",)

# The exact REST paths that never produce an access record: the health
# endpoints, the docs, OpenAPI and ReDoc pages, and the REST Capabilities API
# v1beta path, which are infrastructure and discovery endpoints. Matching is
# exact, never by prefix. The platform's discovery scan sends GET
# /v1beta/services only to a target with no gRPC port; it is listed so that a
# REST-only probe is never logged as an unknown route either.
#
# Like ACCESS_LOG_EXCLUDED_METHODS, this is a literal list of its own, never
# derived from the tracing defaults or the authentication exclusions, so
# editing one never changes the others. A service adds its own non-business
# paths through AccessLogHooks.excluded_paths, which extends this list rather
# than replacing it (unlike create_app's tracing_excluded_paths, which replaces
# its defaults), so a service cannot drop these by accident.
ACCESS_LOG_EXCLUDED_PATHS = (
    "/api/v1/health",
    "/api/v1beta/health",
    "/docs",
    "/docs/oauth2-redirect",
    "/openapi.json",
    "/redoc",
    "/v1beta/services",
)


def create_instrumentation_exclude_filter():
    """Create a filter that excludes health, reflection, and capabilities."""
    return negate(
        any_of(
            health_check(),
            service_name("grpc.reflection.v1alpha.ServerReflection"),
            service_name(CAPABILITIES_SERVICE_NAME),
        )
    )


def configure_observability():
    """
    Instruments otel tracing and metrics export over OTLP.

    Logs are not exported here: they go to stdout only, through
    logging_config.configure_logging. With tracing on, this also instruments
    logging so that each log record carries the active trace and span ids, and
    sets OTel's process-wide propagator to W3C trace context only
    (``traceparent``/``tracestate``, no ``baggage``, whatever
    ``OTEL_PROPAGATORS`` says), which governs inbound extraction and the
    trace context injected into published RabbitMQ messages. If
    ``OTEL_PROPAGATORS`` is also set to a non-blank value other than
    ``tracecontext`` alone (compared per comma-separated name, stripped and
    case-insensitively), it logs a WARNING that the variable is ignored,
    naming the variable but never its value.
    """
    if not (common_settings.tracing_enabled or common_settings.metrics_enabled):
        return

    resource = Resource.create({"service.name": metadata.telemetry_service_name()})

    if common_settings.tracing_enabled:
        _setup_tracing(resource)
    if common_settings.metrics_enabled:
        _setup_metrics(resource)

    if common_settings.tracing_enabled:
        # aio_pika spans and log/trace-id correlation are tracing concerns.
        _instrument_dependencies()


_OTLP_EXPORT_TIMEOUT_SECONDS = 2
"""
Per-export timeout for OTLP gRPC calls (default would be 10s).

Tightened so a wedged or rebounding otelcol agent cannot block our
event loop long enough for kubelet's 1s gRPC liveness probe to fail
3 times in a row. Telemetry export blocking the loop has caused
repeated pod-kills in dev when the local agent was unhealthy.

Tracing and metrics are best-effort by design — drop fast rather
than hold up request handling.
"""


_OTEL_PROPAGATORS_ENV_VAR = "OTEL_PROPAGATORS"
"""The OTel SDK variable that _setup_tracing overrides and warns about."""


def _propagators_overridden(configured: str) -> bool:
    """
    Report whether nc's TraceContext-only propagator overrides ``configured``.

    ``configured`` is the raw ``OTEL_PROPAGATORS`` value. A blank value counts
    as unset, and a value naming ``tracecontext`` alone (per comma-separated
    name, stripped and lowercased) asks for what nc sets anyway, so neither
    is overridden. The value is only compared, never logged.
    """
    if not configured.strip():
        return False
    names = {name.strip().lower() for name in configured.split(",")}
    return names != {"tracecontext"}


def _setup_tracing(service_resource: Resource) -> None:
    # With no sampling ratio configured, the provider is built without a
    # sampler argument, so the SDK default applies exactly as before:
    # ParentBased(ALWAYS_ON), or whatever OTEL_TRACES_SAMPLER selects. With a
    # ratio, new traces are head-sampled at that ratio, and a request that
    # carries a sampling decision from its caller follows that decision.
    ratio = common_settings.trace_sampling_ratio
    if ratio is None:
        trace_provider = otel_sdk_trace.TracerProvider(resource=service_resource)
    else:
        trace_provider = otel_sdk_trace.TracerProvider(
            resource=service_resource,
            sampler=otel_sdk_trace_sampling.ParentBased(
                otel_sdk_trace_sampling.TraceIdRatioBased(ratio)
            ),
        )
    trace_provider.add_span_processor(
        otel_sdk_trace_export.BatchSpanProcessor(
            trace_exporter.OTLPSpanExporter(
                endpoint=common_settings.otlp_tracing_endpoint,
                insecure=True,
                timeout=_OTLP_EXPORT_TIMEOUT_SECONDS,
            )
        )
    )

    trace.set_tracer_provider(trace_provider)

    # Propagate W3C trace context only, in and out, whatever OTEL_PROPAGATORS
    # says. OTel's default global propagator also carries baggage, and the
    # aio-pika instrumentation injects through the global propagator into
    # every published message, so a caller's baggage would reach RabbitMQ.
    # This also means inbound baggage is never extracted. Omniverse-bound HTTP
    # calls never use the global propagator (see header_forwarding).
    # Because this overrides OTEL_PROPAGATORS, a WARNING is logged once per
    # tracing setup when that variable is set, so an operator who set it
    # learns that it is ignored. An empty or whitespace-only value counts as
    # unset. A value whose comma-separated names, stripped and lowercased, are
    # exactly {"tracecontext"} does not warn either: the override then has the
    # same effect as the operator's setting, so nothing is overridden.
    # Only values that opentelemetry.propagate's import-time parse accepted
    # ever reach this check, since an unknown propagator name raises
    # ValueError at that import, before this code runs. So only names of
    # propagators installed in the service's environment, plus none, get this
    # far (nc does not ship a b3 propagator, for example, so b3 needs the
    # service to install one). The value is only compared, and the warning
    # names the variable and never its value: nothing read from the
    # environment goes into a log.
    if _propagators_overridden(os.environ.get(_OTEL_PROPAGATORS_ENV_VAR, "")):
        logger.warning(
            "%s is set but ignored: notification-common propagates W3C trace "
            "context only (traceparent and tracestate, no baggage).",
            _OTEL_PROPAGATORS_ENV_VAR,
        )
    propagate.set_global_textmap(TraceContextTextMapPropagator())


def _setup_metrics(service_resource: Resource) -> None:
    metric_readers = [
        otel_sdk_metrics_export.PeriodicExportingMetricReader(
            metrics_exporter.OTLPMetricExporter(
                endpoint=common_settings.otlp_metrics_endpoint,
                insecure=True,
                timeout=_OTLP_EXPORT_TIMEOUT_SECONDS,
            )
        )
    ]

    meter_provider = otel_sdk_metrics.MeterProvider(
        resource=service_resource, metric_readers=metric_readers
    )

    metrics.set_meter_provider(meter_provider)


def _instrument_dependencies() -> None:
    # Since opentelemetry-instrumentation-logging 0.66b1, instrument() also
    # attaches its own OTLP log handler to the root logger by default. Logs go
    # to stdout only, through the one handler that logging_config installs, so
    # enable_log_auto_instrumentation=False is what keeps any OTel log handler
    # off the root logger. Do not drop it.
    # Since 0.61b0, it sets otelTraceID/otelSpanID on each record only when
    # asked to. Both the text and the JSON formats that logging_config uses
    # with tracing on read those attributes, so ask for them.
    logging_instrumentor.LoggingInstrumentor().instrument(
        enable_log_auto_instrumentation=False, inject_trace_context=True
    )
    aio_pika_instrumentor.AioPikaInstrumentor().instrument()
