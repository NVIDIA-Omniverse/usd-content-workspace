# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import json
from types import SimpleNamespace
from unittest.mock import MagicMock
import aio_pika
import grpc

import opentelemetry.exporter.otlp.proto.grpc.metric_exporter as metrics_exporter
import opentelemetry.exporter.otlp.proto.grpc.trace_exporter as trace_exporter
import opentelemetry.sdk.metrics as otel_sdk_metrics
import opentelemetry.sdk.metrics.export as otel_sdk_metrics_export
import opentelemetry.sdk.trace as otel_sdk_trace
import opentelemetry.sdk.trace.export as otel_sdk_trace_export
import pytest
from opentelemetry import baggage, metrics, propagate, trace
from opentelemetry import context as otel_context
from opentelemetry.baggage.propagation import W3CBaggagePropagator
from opentelemetry.instrumentation import aio_pika as aio_pika_instrumentor
from opentelemetry.instrumentation import logging as logging_instrumentor
from opentelemetry.instrumentation.aio_pika.publish_decorator import (
    PublishDecorator,
)
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.sdk.resources import Resource
from opentelemetry.trace.propagation.tracecontext import (
    TraceContextTextMapPropagator,
)

from notification_common.config import metadata, observability_config
from notification_common.config.common_settings import common_settings


@pytest.fixture(autouse=True)
def mock_opentelemetry(mocker):
    """
    Mocking functions that result in otel setup not desired for unit testing
    """
    mocker.patch.object(observability_config, "_setup_tracing")
    mocker.patch.object(observability_config, "_setup_metrics")
    mocker.patch.object(observability_config, "_instrument_dependencies")

    mocker.patch.object(trace, "set_tracer_provider")
    mocker.patch.object(metrics, "set_meter_provider")


@pytest.fixture
def mock_resource(mocker):
    mock_resource = MagicMock()
    mocker.patch.object(Resource, "create", return_value=mock_resource)
    return mock_resource


@pytest.fixture
def mock_span_export(mocker):
    """Stub the span exporter and processor so that tracing setup exports
    nothing."""
    mocker.patch.object(trace_exporter, "OTLPSpanExporter")
    mocker.patch.object(otel_sdk_trace_export, "BatchSpanProcessor")


#: A made-up propagator name that appears nowhere but in the configured value,
#: so finding it in a log shows that the value, or any name parsed from it,
#: leaked.
CANARY_PROPAGATOR = "canary-propagator-7f3a"

#: An ``OTEL_PROPAGATORS`` value that nc's TraceContext-only propagator
#: overrides. It is set after OTel's import-time parse, so the canary name is
#: never resolved.
OVERRIDDEN_PROPAGATORS = f"tracecontext,{CANARY_PROPAGATOR}"


@pytest.fixture
def propagator_warnings(logger_warnings):
    """
    Return a callable that lists the WARNING messages observability_config
    logged that name ``OTEL_PROPAGATORS``.
    """

    def _messages():
        return [
            message
            for message in logger_warnings(observability_config.__name__)
            if "OTEL_PROPAGATORS" in message
        ]

    return _messages


class TestConfigureObservability:
    @pytest.fixture(autouse=True)
    def mock_settings(self):
        initial = (common_settings.metrics_enabled, common_settings.tracing_enabled)
        common_settings.metrics_enabled = True
        common_settings.tracing_enabled = True

        yield

        common_settings.metrics_enabled, common_settings.tracing_enabled = initial

    def test_does_nothing_if_no_signal_enabled(self, mocker):
        spies = [
            mocker.spy(observability_config, "_setup_tracing"),
            mocker.spy(observability_config, "_setup_metrics"),
            mocker.spy(observability_config, "_instrument_dependencies"),
        ]

        common_settings.metrics_enabled = False
        common_settings.tracing_enabled = False
        observability_config.configure_observability()

        for spy in spies:
            assert spy.call_count == 0

    def test_metrics_only_skips_tracing_and_instrumentation(self, mocker):
        common_settings.metrics_enabled = True
        common_settings.tracing_enabled = False
        setup_tracing = mocker.patch.object(observability_config, "_setup_tracing")
        setup_metrics = mocker.patch.object(observability_config, "_setup_metrics")
        instrument = mocker.patch.object(
            observability_config, "_instrument_dependencies"
        )

        observability_config.configure_observability()

        setup_metrics.assert_called_once()
        setup_tracing.assert_not_called()
        instrument.assert_not_called()

    def test_tracing_only_skips_metrics(self, mocker):
        common_settings.metrics_enabled = False
        common_settings.tracing_enabled = True
        setup_tracing = mocker.patch.object(observability_config, "_setup_tracing")
        setup_metrics = mocker.patch.object(observability_config, "_setup_metrics")
        instrument = mocker.patch.object(
            observability_config, "_instrument_dependencies"
        )

        observability_config.configure_observability()

        setup_tracing.assert_called_once()
        instrument.assert_called_once()
        setup_metrics.assert_not_called()

    def test_resource_instantiation(self, mocker):
        spy = mocker.patch.object(Resource, "create")
        observability_config.configure_observability()

        spy.assert_called_once_with({"service.name": "notification-common"})

    def test_resource_reports_the_telemetry_service_name(self, mocker):
        mocker.patch.object(metadata, "telemetry_service_name", return_value="svc-x")
        spy = mocker.patch.object(Resource, "create")

        observability_config.configure_observability()

        spy.assert_called_once_with({"service.name": "svc-x"})

    def test_resource_reports_the_service_name_override(self, mocker):
        mocker.patch.object(metadata.common_settings, "service_name", "svc-override")
        spy = mocker.patch.object(Resource, "create")

        observability_config.configure_observability()

        spy.assert_called_once_with({"service.name": "svc-override"})

    @pytest.mark.parametrize("method", ["_setup_tracing", "_setup_metrics"])
    def test_setup_methods_called_with_correct_args(
        self, mocker, mock_resource, method
    ):
        mocker.patch.object(
            common_settings, "otlp_tracing_endpoint", "tracing.endpoint"
        )
        mocker.patch.object(
            common_settings, "otlp_metrics_endpoint", "metrics.endpoint"
        )

        mock_method = mocker.patch.object(observability_config, method)

        observability_config.configure_observability()

        mock_method.assert_called_once_with(mock_resource)

    def test_calls_instrument_dependencies(self, mocker):
        mock_instrumentors = mocker.patch.object(
            observability_config, "_instrument_dependencies"
        )

        observability_config.configure_observability()

        mock_instrumentors.assert_called_once_with()

    def test_attaches_no_log_handler_to_the_root_logger(self, mocker, real_get_logger):
        # Runs the real _instrument_dependencies and LoggingInstrumentor with
        # tracing and metrics on. Logs go to stdout only, through the one
        # handler that logging_config installs, so configuring observability
        # must leave the root logger's handlers as they were: no OTLP log
        # export handler, and no handler from the instrumentor's log
        # auto-instrumentation.
        mocker.stop(observability_config._instrument_dependencies)
        mocker.patch.object(aio_pika_instrumentor, "AioPikaInstrumentor")
        root = real_get_logger()
        handlers_before = list(root.handlers)
        try:
            observability_config.configure_observability()
            # Read before uninstrumenting, which removes the instrumentor's
            # own handler again.
            handlers_after = list(root.handlers)
        finally:
            logging_instrumentor.LoggingInstrumentor().uninstrument()

        assert handlers_after == handlers_before

    def test_tracing_off_logs_no_propagator_warning(
        self, mocker, mock_span_export, propagator_warnings, monkeypatch
    ):
        # The real _setup_tracing is in place, so the warning would be logged
        # if it ran; with tracing off it must not run at all.
        mocker.stop(observability_config._setup_tracing)
        common_settings.tracing_enabled = False
        monkeypatch.setenv("OTEL_PROPAGATORS", OVERRIDDEN_PROPAGATORS)

        observability_config.configure_observability()

        assert propagator_warnings() == []


class TestPropagatorsOverridden:
    @pytest.mark.parametrize(
        "configured",
        ["", "  ", "tracecontext", " TraceContext ", "tracecontext,tracecontext"],
        ids=["empty", "whitespace", "tracecontext", "padded_mixed_case", "repeated"],
    )
    def test_blank_or_tracecontext_alone_is_not_overridden(self, configured):
        assert observability_config._propagators_overridden(configured) is False

    @pytest.mark.parametrize(
        "configured", ["tracecontext,baggage", "none", "baggage", "sentry"]
    )
    def test_any_other_value_is_overridden(self, configured):
        assert observability_config._propagators_overridden(configured) is True


class TestSetupTracing:
    @pytest.fixture(autouse=True)
    def unmock_setup_tracing(self, mocker):
        mocker.stop(observability_config._setup_tracing)

    @pytest.fixture
    def mock_tracer_provider(self, mocker):
        mock_tracer_provider = MagicMock()
        mocker.patch.object(
            otel_sdk_trace, "TracerProvider", return_value=mock_tracer_provider
        )
        return mock_tracer_provider

    def setup_tracing(self, mock_resource):
        observability_config._setup_tracing(mock_resource)

    def test_creates_trace_provider_with_the_service_resource(
        self, mocker, mock_resource
    ):
        spy = mocker.patch.object(otel_sdk_trace, "TracerProvider")
        self.setup_tracing(mock_resource)
        spy.assert_called_once_with(resource=mock_resource)

    def test_sampling_ratio_builds_a_parent_based_ratio_sampler(
        self, mocker, mock_resource
    ):
        mocker.patch.object(
            observability_config.common_settings, "trace_sampling_ratio", 0.25
        )
        spy = mocker.patch.object(otel_sdk_trace, "TracerProvider")

        self.setup_tracing(mock_resource)

        sampler = spy.call_args.kwargs["sampler"]
        assert sampler.get_description().startswith(
            "ParentBased{root:TraceIdRatioBased{0.25}"
        )

    def test_creates_span_exporter(self, mocker, mock_resource):
        mocker.patch.object(
            common_settings, "otlp_tracing_endpoint", "tracing.endpoint"
        )
        spy = mocker.patch.object(trace_exporter, "OTLPSpanExporter")
        self.setup_tracing(mock_resource)
        spy.assert_called_once_with(
            endpoint="tracing.endpoint", insecure=True, timeout=2
        )

    def test_creates_batch_span_processor(self, mocker, mock_resource):
        mocker.patch.object(trace_exporter, "OTLPSpanExporter", return_value="exporter")
        spy = mocker.patch.object(otel_sdk_trace_export, "BatchSpanProcessor")
        self.setup_tracing(mock_resource)
        spy.assert_called_once_with("exporter")

    def test_adds_batch_span_processor_to_trace_provider(
        self, mock_tracer_provider, mocker, mock_resource
    ):
        mocker.patch.object(
            otel_sdk_trace_export, "BatchSpanProcessor", return_value="processor"
        )
        self.setup_tracing(mock_resource)
        mock_tracer_provider.add_span_processor.assert_called_once_with("processor")

    def test_sets_the_tracer_provider(
        self, mock_tracer_provider, mocker, mock_resource
    ):
        spy = mocker.patch.object(trace, "set_tracer_provider")
        self.setup_tracing(mock_resource)
        spy.assert_called_once_with(mock_tracer_provider)

    class TestGlobalPropagator:
        """
        The process-wide propagator that _setup_tracing installs: W3C trace
        context only. Each test starts from OTel's default, which also carries
        baggage, so it shows the change; the shared ``restore_global_textmap``
        fixture puts the original back afterwards.
        """

        @pytest.fixture(autouse=True)
        def set_up(self, mock_span_export, mock_tracer_provider, mock_resource):
            propagate.set_global_textmap(
                CompositePropagator(
                    [TraceContextTextMapPropagator(), W3CBaggagePropagator()]
                )
            )
            observability_config._setup_tracing(mock_resource)

        @pytest.fixture
        def exchange(self):
            """An exchange as the aio-pika instrumentation reads it."""
            url = SimpleNamespace(host="localhost", port=5672)
            return SimpleNamespace(
                name="events",
                channel=SimpleNamespace(_connection=SimpleNamespace(url=url)),
            )

        @pytest.mark.asyncio
        async def test_a_published_message_carries_trace_context_but_no_baggage(
            self, sdk_tracer, exchange, mocker
        ):
            # The aio-pika instrumentation's own publish wrapper, which injects
            # through the global propagator.
            publish = PublishDecorator(sdk_tracer, exchange).decorate(
                mocker.AsyncMock()
            )
            message = aio_pika.Message(b"event", headers={})
            token = otel_context.attach(baggage.set_baggage("tenant", "acme"))
            try:
                with sdk_tracer.start_as_current_span("serving"):
                    await publish(message, "routing.key")
            finally:
                otel_context.detach(token)

            headers = message.properties.headers
            assert ("traceparent" in headers, "baggage" in headers) == (True, False)

        def test_inbound_baggage_is_not_extracted(self):
            extracted = propagate.extract({"baggage": "tenant=acme"})

            assert baggage.get_all(extracted) == {}

    @pytest.mark.usefixtures("mock_span_export", "mock_tracer_provider")
    class TestPropagatorsWarning:
        """
        The WARNING _setup_tracing logs when OTEL_PROPAGATORS is set to
        something its TraceContext-only propagator overrides.
        """

        def test_an_overridden_value_logs_one_warning_naming_the_variable_not_value(
            self, mock_resource, propagator_warnings, monkeypatch
        ):
            # propagator_warnings holds only the warnings that name the
            # variable, so a single False also proves exactly one was logged.
            monkeypatch.setenv("OTEL_PROPAGATORS", OVERRIDDEN_PROPAGATORS)

            observability_config._setup_tracing(mock_resource)

            assert [
                CANARY_PROPAGATOR in message for message in propagator_warnings()
            ] == [False]

        @pytest.mark.parametrize("configured", [None, "tracecontext"])
        def test_unset_or_tracecontext_alone_logs_no_warning(
            self, mock_resource, propagator_warnings, monkeypatch, configured
        ):
            if configured is None:
                monkeypatch.delenv("OTEL_PROPAGATORS", raising=False)
            else:
                monkeypatch.setenv("OTEL_PROPAGATORS", configured)

            observability_config._setup_tracing(mock_resource)

            assert propagator_warnings() == []


class TestSetupMetrics:
    @pytest.fixture(autouse=True)
    def unmock_setup_metrics(self, mocker):
        mocker.stop(observability_config._setup_metrics)

    def setup_metrics(self, mock_resource):
        observability_config._setup_metrics(mock_resource)

    def test_creates_metrics_exporter(self, mocker, mock_resource):
        mocker.patch.object(
            common_settings, "otlp_metrics_endpoint", "metrics.endpoint"
        )
        spy = mocker.patch.object(metrics_exporter, "OTLPMetricExporter")
        self.setup_metrics(mock_resource)
        spy.assert_called_once_with(
            endpoint="metrics.endpoint", insecure=True, timeout=2
        )

    def test_creates_exporting_metric_reader(self, mocker, mock_resource):
        mocker.patch.object(
            metrics_exporter, "OTLPMetricExporter", return_value="exporter"
        )
        spy = mocker.patch.object(
            otel_sdk_metrics_export, "PeriodicExportingMetricReader"
        )
        self.setup_metrics(mock_resource)
        spy.assert_called_once_with("exporter")

    def test_creates_meter_provider_with_the_service_resource_and_metric_reader(
        self, mocker, mock_resource
    ):
        spy = mocker.patch.object(otel_sdk_metrics, "MeterProvider")
        mocker.patch.object(
            otel_sdk_metrics_export,
            "PeriodicExportingMetricReader",
            return_value="metric_reader",
        )
        self.setup_metrics(mock_resource)
        spy.assert_called_once_with(
            resource=mock_resource, metric_readers=["metric_reader"]
        )

    def test_sets_the_meter_provider(self, mocker, mock_resource):
        spy = mocker.patch.object(metrics, "set_meter_provider")
        mock_meter_provider = MagicMock()
        mocker.patch.object(
            otel_sdk_metrics, "MeterProvider", return_value=mock_meter_provider
        )

        self.setup_metrics(mock_resource)
        spy.assert_called_once_with(mock_meter_provider)


class TestInstrumentDependencies:
    @pytest.fixture(autouse=True)
    def unmock_instrument_dependencies(self, mocker):
        mocker.stop(observability_config._instrument_dependencies)

    @pytest.fixture
    def tracer(self, mocker):
        """Instrument logging for real and return a tracer from a real SDK
        TracerProvider, uninstrumenting logging afterwards."""
        mocker.patch.object(aio_pika_instrumentor, "AioPikaInstrumentor")
        try:
            observability_config._instrument_dependencies()
            yield otel_sdk_trace.TracerProvider().get_tracer(__name__)
        finally:
            logging_instrumentor.LoggingInstrumentor().uninstrument()

    def test_instruments_logging(self, mocker):
        mock_instrumentor = MagicMock()
        mocker.patch.object(
            logging_instrumentor,
            "LoggingInstrumentor",
            return_value=mock_instrumentor,
        )
        observability_config._instrument_dependencies()
        mock_instrumentor.instrument.assert_called_once_with(
            enable_log_auto_instrumentation=False, inject_trace_context=True
        )

    # The log line tests below run the real LoggingInstrumentor against the
    # formatter that configure_logging gives the stdout handler with tracing
    # on, so the two can't drift apart: both formats read otelTraceID and
    # otelSpanID, and the instrumentor must set them on each record.

    def test_console_log_lines_carry_the_current_trace_id(
        self, tracer, configured_formatter, make_record
    ):
        formatter = configured_formatter(tracing_enabled=True)
        with tracer.start_as_current_span("request") as span:
            record = make_record()
        trace_id = format(span.get_span_context().trace_id, "032x")

        assert formatter.format(record).startswith(f"[trace_id={trace_id} ")

    def test_json_log_lines_carry_the_current_trace_and_span_ids(
        self, tracer, configured_formatter, make_record
    ):
        formatter = configured_formatter(tracing_enabled=True, structured=True)
        with tracer.start_as_current_span("request") as span:
            record = make_record()
        context = span.get_span_context()
        line = json.loads(formatter.format(record))

        assert (line["trace_id"], line["span_id"]) == (
            format(context.trace_id, "032x"),
            format(context.span_id, "016x"),
        )

    def test_json_log_lines_outside_a_span_carry_no_trace_ids(
        self, tracer, configured_formatter, make_record
    ):
        formatter = configured_formatter(tracing_enabled=True, structured=True)
        line = json.loads(formatter.format(make_record()))

        assert {"trace_id", "span_id"}.isdisjoint(line)

    def test_logging_instrumentation_adds_no_log_handler(self, mocker, real_get_logger):
        # Runs the real LoggingInstrumentor: logs go to stdout only, through
        # the one handler that logging_config installs, so instrumenting must
        # not attach an OTel log handler to the root logger as well.
        mocker.patch.object(aio_pika_instrumentor, "AioPikaInstrumentor")
        root = real_get_logger()
        handlers_before = list(root.handlers)
        try:
            observability_config._instrument_dependencies()
            assert root.handlers == handlers_before
        finally:
            logging_instrumentor.LoggingInstrumentor().uninstrument()

    def test_instruments_aio_pika(self, mocker):
        mock_instrumentor = MagicMock()
        mocker.patch.object(
            aio_pika_instrumentor,
            "AioPikaInstrumentor",
            return_value=mock_instrumentor,
        )

        observability_config._instrument_dependencies()

        mock_instrumentor.instrument.assert_called_once_with()


class DummyCallDetails(grpc.HandlerCallDetails):
    def __init__(self, method):
        self.method = method
        self.invocation_metadata = None


CAPABILITIES_LIST_SERVICES_METHOD = (
    "/nvidia.omniverse.discovery.capabilities.v2alpha.CapabilitiesService/ListServices"
)


class TestExcludeMethods:
    def test_excludes_capabilities_list_services(self):
        assert CAPABILITIES_LIST_SERVICES_METHOD in observability_config.EXCLUDE_METHODS

    def test_is_unchanged_by_the_access_log_exclusions(self):
        # The auth exemption: health, reflection v1alpha and v2alpha discovery
        # only, never the access log's unserved probes.
        assert observability_config.EXCLUDE_METHODS == (
            "/grpc.health.v1.Health/Check",
            "/grpc.health.v1.Health/Watch",
            "/grpc.reflection.v1alpha.ServerReflection/ServerReflectionInfo",
            CAPABILITIES_LIST_SERVICES_METHOD,
        )


REFLECTION_V1_METHOD = "/grpc.reflection.v1.ServerReflection/ServerReflectionInfo"


CAPABILITIES_V2BETA_LIST_SERVICES_METHOD = (
    "/nvidia.omniverse.discovery.capabilities.v2beta.CapabilitiesService/ListServices"
)
HEALTH_LIST_METHOD = "/grpc.health.v1.Health/List"


class TestAccessLogExcludedMethods:
    def test_holds_health_and_reflection(self):
        assert observability_config.ACCESS_LOG_EXCLUDED_METHODS == (
            "/grpc.health.v1.Health/Check",
            HEALTH_LIST_METHOD,
            "/grpc.health.v1.Health/Watch",
            "/grpc.reflection.v1alpha.ServerReflection/ServerReflectionInfo",
            REFLECTION_V1_METHOD,
        )

    @pytest.mark.parametrize(
        "method",
        [REFLECTION_V1_METHOD, HEALTH_LIST_METHOD],
        ids=["reflection-v1", "health-list"],
    )
    def test_unserved_probe_is_not_an_auth_exemption(self, method):
        """The two lists are separate: an access-only entry stays authenticated."""
        assert method not in observability_config.EXCLUDE_METHODS


class TestAccessLogExcludedMethodPrefixes:
    def test_holds_the_discovery_capabilities_package(self):
        assert observability_config.ACCESS_LOG_EXCLUDED_METHOD_PREFIXES == (
            "/nvidia.omniverse.discovery.capabilities.",
        )

    @pytest.mark.parametrize(
        "method",
        [CAPABILITIES_LIST_SERVICES_METHOD, CAPABILITIES_V2BETA_LIST_SERVICES_METHOD],
        ids=["v2alpha", "v2beta"],
    )
    def test_matches_every_capabilities_version(self, method):
        assert method.startswith(
            observability_config.ACCESS_LOG_EXCLUDED_METHOD_PREFIXES
        )

    def test_v2beta_probe_is_not_an_auth_exemption(self):
        """The prefix is access-log only; EXCLUDE_METHODS still names v2alpha."""
        assert (
            CAPABILITIES_V2BETA_LIST_SERVICES_METHOD
            not in observability_config.EXCLUDE_METHODS
        )


class TestAccessLogExcludedPaths:
    def test_holds_health_docs_openapi_redoc_and_capabilities(self):
        assert observability_config.ACCESS_LOG_EXCLUDED_PATHS == (
            "/api/v1/health",
            "/api/v1beta/health",
            "/docs",
            "/docs/oauth2-redirect",
            "/openapi.json",
            "/redoc",
            "/v1beta/services",
        )


class TestCreateInstrumentationExcludeFilter:
    @pytest.mark.parametrize(
        "method_name,should_trace",
        [
            ("/grpc.health.v1.Health/Check", False),
            ("/grpc.health.v1.Health/Watch", False),
            ("/grpc.reflection.v1alpha.ServerReflection/ServerReflectionInfo", False),
            (CAPABILITIES_LIST_SERVICES_METHOD, False),
            ("/notification.NotificationService/SendNotification", True),
            ("/other.Service/Method", True),
        ],
        ids=[
            "health_check",
            "health_watch",
            "reflection",
            "capabilities_list_services",
            "notification_service",
            "other_service",
        ],
    )
    def test_excludes_health_reflection_and_capabilities(
        self, method_name, should_trace
    ):
        filter_func = observability_config.create_instrumentation_exclude_filter()
        call_details = DummyCallDetails(method_name)

        assert filter_func(call_details) == should_trace
