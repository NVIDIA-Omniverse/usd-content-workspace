// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Shared `tracing` subscriber init for `server` and `task-worker`.
//!
//! Both binaries call [`init_tracing`] so log format and level cannot drift
//! between processes. Logging is handled by [`otel_tools`]'s `LoggingLayer`,
//! which writes structured JSON to stdout and embeds `trace_id`/`span_id` from
//! the active OTel span — enabling log-to-trace correlation in Grafana without
//! any OTLP log export or secondary delivery path.
//!
//! Expected config: `OTEL_LOGS_EXPORTER=console` (or unset, which defaults to
//! console). This keeps logs on stdout where the filelog DaemonSet collects
//! them; `OTEL_LOGS_EXPORTER=otlp` would push logs via OTLP instead and is
//! not the intended deployment mode for this service.
//!
//! OTLP span and metric export is opt-in via the standard `OTEL_*` environment
//! variables. `OTEL_TRACES_EXPORTER=none` / `OTEL_METRICS_EXPORTER=none`
//! disables OTLP for those signals without touching console logging.
//! `OTEL_SDK_DISABLED=true` is a full kill switch that also suppresses stdout
//! output — avoid it when disabling only OTLP.

use otel_tools::{
    exporters::{
        logs::{LogsConfig, LogsGuard},
        metrics::MetricsConfig,
        traces::{TracesConfig, TracesGuard},
    },
    resource::ResourceBuilder,
    tracing::{TracingConfig, TracingSubscriberBuilder},
};
use tracing_subscriber::EnvFilter;

/// `info` as a *fallback* rather than an added directive. A bare `info` passed
/// to `add_directive` sets the global default, which is the same slot
/// `RUST_LOG=debug` populates, so adding it would discard the operator's level.
pub fn env_log_filter() -> EnvFilter {
    EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"))
}

/// Keeps the OTLP exporters alive for the lifetime of the process.
///
/// The guards flush and shut down their exporters on drop, so this value
/// must be bound to a variable that lives until the end of `main`.
#[must_use = "OTel guards must be held until process exit to flush telemetry"]
pub struct OtelGuards {
    _traces: otel_tools::exporters::traces::TracesGuard,
    _metrics: otel_tools::exporters::metrics::MetricsGuard,
    _logs: otel_tools::exporters::logs::LogsGuard,
}

/// Keep the production subscriber configuration shared with its capture tests.
fn subscriber_builder<'a>(
    config: &'a TracingConfig,
    resource: &'a opentelemetry_sdk::Resource,
    traces: &'a TracesGuard,
    logs: &'a LogsGuard,
) -> TracingSubscriberBuilder<'a> {
    config
        .subscriber()
        .with_default_env_filter("info")
        .with_json_fields(["access"])
        .with_resource(resource)
        .with_traces(traces)
        .with_logs(logs)
}

/// Install the process-global tracing subscriber and initialize OTLP export.
///
/// Call once near process start, after dotenv (if any) so chart-injected and
/// local `.env` knobs are visible. Bind the returned [`OtelGuards`] to a
/// variable that lives until the end of `main` — dropping it early flushes
/// and shuts down the exporters.
///
/// Log format: always JSON via [`otel_tools`]'s `LoggingLayer`. Each log line
/// includes `trace_id` and `span_id` when an OTel span is active, enabling
/// log-to-trace correlation in Grafana (Loki derived field → Tempo).
///
/// OTLP export is controlled by the standard `OTEL_*` env vars:
/// - `OTEL_EXPORTER_OTLP_ENDPOINT` — enables OTLP for spans and metrics
/// - `OTEL_LOGS_EXPORTER=console` (or unset) — logs stay on stdout
/// - `RUST_LOG` — level filter; defaults to `info`
pub fn init_tracing(service_name: &'static str) -> OtelGuards {
    let resource = ResourceBuilder::new(service_name)
        .with_service_namespace("omniverse")
        .with_service_version(env!("CARGO_PKG_VERSION"))
        .build();

    let traces_guard = TracesConfig::from_env()
        .guard()
        .with_resource(&resource)
        .build();

    let logs_guard = LogsConfig::from_env()
        .guard()
        .with_resource(&resource)
        .build();

    let metrics_guard = MetricsConfig::from_env()
        .guard()
        .with_resource(&resource)
        .build();

    // Expose the SDK meter provider globally so any crate can call
    // `opentelemetry::global::meter("name")` to obtain instruments.
    if let Some(provider) = metrics_guard.provider() {
        opentelemetry::global::set_meter_provider(provider.clone());
    }

    // Register the W3C TraceContext propagator so incoming `traceparent`
    // headers are honoured by all propagation helpers (gRPC, HTTP).
    opentelemetry::global::set_text_map_propagator(
        opentelemetry_sdk::propagation::TraceContextPropagator::new(),
    );

    // `TracingConfig` reads `RUST_LOG` for the console filter and
    // `OTEL_LOGS_EXPORTER` to decide whether to enable console (stdout)
    // logging. With `OTEL_LOGS_EXPORTER=console` (or unset), the
    // `LoggingLayer` writes JSON to stdout; the `OpenTelemetryTracingBridge`
    // (OTLP log export) is NOT activated — avoiding duplication with the
    // filelog DaemonSet. `trace_id`/`span_id` are embedded by `LoggingLayer`
    // reading the OTel span context set by the traces layer.
    subscriber_builder(
        &TracingConfig::from_env(),
        &resource,
        &traces_guard,
        &logs_guard,
    )
    .build(service_name);

    OtelGuards {
        _traces: traces_guard,
        _metrics: metrics_guard,
        _logs: logs_guard,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use opentelemetry::trace::TraceContextExt as _;
    use otel_tools::context::OpenTelemetrySpanExt as _;
    use std::ffi::OsString;

    /// Restores environment settings when the test ends, including on panic.
    struct ScopedEnv {
        previous: Vec<(&'static str, Option<OsString>)>,
    }

    impl ScopedEnv {
        fn set(values: &[(&'static str, Option<&str>)]) -> Self {
            let previous = values
                .iter()
                .map(|&(name, value)| {
                    let previous = std::env::var_os(name);
                    match value {
                        Some(value) => std::env::set_var(name, value),
                        None => std::env::remove_var(name),
                    }
                    (name, previous)
                })
                .collect();
            Self { previous }
        }
    }

    impl Drop for ScopedEnv {
        fn drop(&mut self) {
            for (name, value) in &self.previous {
                match value {
                    Some(value) => std::env::set_var(name, value),
                    None => std::env::remove_var(name),
                }
            }
        }
    }

    #[test]
    #[serial_test::serial]
    fn invalid_rust_log_falls_back_to_info_without_aborting() {
        let _restore = ScopedEnv::set(&[("RUST_LOG", Some("=$%not a filter"))]);
        let directives = env_log_filter().to_string();
        assert!(
            directives == "info" || directives.contains("info"),
            "invalid RUST_LOG must fall back to info; got {directives}"
        );
    }

    #[test]
    #[serial_test::serial]
    fn env_filter_honors_rust_log_debug_directive() {
        let _restore = ScopedEnv::set(&[("RUST_LOG", Some("debug"))]);
        let directives = env_log_filter().to_string();
        assert!(
            directives.contains("debug"),
            "filter should reflect RUST_LOG=debug; got directives: {directives}"
        );
    }
    #[derive(Clone, Default)]
    struct JsonCapture(std::sync::Arc<std::sync::Mutex<Vec<u8>>>);
    impl std::io::Write for JsonCapture {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().extend_from_slice(bytes);
            Ok(bytes.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for JsonCapture {
        type Writer = Self;
        fn make_writer(&'a self) -> Self {
            self.clone()
        }
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    #[serial_test::serial]
    async fn subscriber_builder_embeds_access_json_and_preserves_trace_context_under_quiet_filter()
    {
        let _restore = ScopedEnv::set(&[
            ("RUST_LOG", Some("error,server=info,access=info")),
            ("OTEL_SDK_DISABLED", Some("false")),
            ("OTEL_LOGS_EXPORTER", Some("console")),
            ("OTEL_TRACES_EXPORTER", Some("otlp")),
            ("OTEL_RUST_OTLP_TRACES_FILTER", None),
            ("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", Some("grpc")),
            (
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
                Some("http://127.0.0.1:4317"),
            ),
            ("OTEL_TRACES_SAMPLER", Some("parentbased_always_on")),
        ]);
        let writer = JsonCapture::default();
        let resource = ResourceBuilder::new("access-format-test")
            .with_service_namespace("omniverse")
            .build();
        let traces_guard = TracesConfig::from_env()
            .guard()
            .with_resource(&resource)
            .build();
        let logs_guard = LogsConfig::from_env()
            .guard()
            .with_resource(&resource)
            .build();
        let config = TracingConfig::from_env();
        let subscriber = subscriber_builder(&config, &resource, &traces_guard, &logs_guard)
            .with_make_writer(writer.clone())
            .build_subscriber("access-format-test");
        let dispatch = crate::test_fixtures::tracing_capture::dispatch(subscriber);
        let span_context = tracing::dispatcher::with_default(&dispatch, || {
            let span = tracing::info_span!(target: "server", "request");
            // Keep tracing enabled with real span IDs, but suppress export for
            // this request only. Other tests can still sample their own spans.
            let parent = otel_tools::context::TraceParent::from_header(
                b"00-1234567890abcdef1234567890abcdef-1234567890abcdef-00",
            )
            .unwrap();
            assert!(otel_tools::context::set_span_context(
                &span,
                parent.remote_span_context(Default::default()),
            ));
            let _entered = span.enter();
            tracing::info!(target: "server", "operational");
            tracing::info!(target:"access", r#type="access", access=%serde_json::json!({"transport":"REST", "endpoint":"GET /v1alpha/thumbnails"}));
            tracing::info!(target: "quiet_filter_test", "suppressed operational line");
            span.context().span().span_context().clone()
        });
        assert!(
            span_context.is_valid(),
            "the request span must have OTel IDs"
        );
        assert!(!span_context.is_sampled());
        let output = String::from_utf8(writer.0.lock().unwrap().clone()).unwrap();
        let lines: Vec<serde_json::Value> = output
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        assert_eq!(lines.len(), 2);
        assert_eq!(lines[0]["target"], "server");
        assert_eq!(lines[1]["target"], "access");
        assert!(lines[1]["access"].is_object());
        for key in [
            "message",
            "level",
            "timestamp",
            "target",
            "line",
            "file",
            "service.name",
            "service.namespace",
        ] {
            assert!(
                lines[0].get(key).is_some(),
                "operational line missing {key}"
            );
            assert!(lines[1].get(key).is_some(), "access line missing {key}");
        }
        assert_eq!(lines[0]["service.name"], lines[1]["service.name"]);
        for line in &lines {
            assert_eq!(line["trace_id"], span_context.trace_id().to_string());
            assert_eq!(line["span_id"], span_context.span_id().to_string());
        }
    }
}
