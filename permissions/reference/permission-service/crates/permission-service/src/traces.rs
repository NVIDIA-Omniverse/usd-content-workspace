// SPDX-FileCopyrightText: Copyright 2026 NVIDIA CORPORATION & AFFILIATES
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

use crate::access_log::ACCESS_TARGET;
use crate::config::ServiceConfig;
use clap::{ArgAction, Args};
use opentelemetry::trace::TracerProvider;
use opentelemetry_otlp::WithExportConfig;
use opentelemetry_sdk::propagation::TraceContextPropagator;
use opentelemetry_sdk::trace::{Sampler, SdkTracerProvider};
use std::io::{BufWriter, Write};
use tracing::field::{Field, Visit};
use tracing::{Event, Subscriber};
use tracing_appender::non_blocking::{NonBlocking, NonBlockingBuilder, WorkerGuard};
use tracing_log::AsLog;
use tracing_subscriber::filter::{filter_fn, FilterExt};
use tracing_subscriber::fmt::MakeWriter;
use tracing_subscriber::layer::Context;
use tracing_subscriber::{EnvFilter, Layer};

#[derive(Args, Clone, Debug)]
pub struct TracingArgs {
    /// Enables structured (JSON) logging of trace spans (disabled by default).
    #[arg(long,
        env = "STRUCTURED_LOGGING",
        action = ArgAction::Set,
        default_value_t = false,
        default_missing_value = "false",
        num_args = 0..=1,
        require_equals = false
    )]
    pub structured: bool,

    /// GRPC Exporter for trace spans.
    #[arg(long, env = "TRACES_ENDPOINT", default_value = "")]
    pub endpoint: String,

    /// Defines the sampling ratio for traces sent to the collector
    /// (the percentage of traces that would be sent).
    /// Must be between 0 and 1.
    #[arg(long, env = "TRACE_SAMPLING_RATIO", default_value = "1.0")]
    pub trace_sampling_ratio: f64,
}

pub fn configure_tracing(config: &ServiceConfig) -> Tracing {
    let (writer, guard) = log_writer(std::io::stdout());

    let mut layers = vec![];
    layers.push(Layer::boxed(EnvFilter::from_default_env()));

    let fmt_layer = tracing_subscriber::fmt::layer().with_writer(writer.clone());
    let formatter = if config.tracing.structured {
        // The JSON formatter would stringify the nested access envelope, so the
        // dedicated `AccessLogLayer` renders those events instead and the fmt
        // layer skips target `access` to avoid a second stringified line.
        fmt_layer
            .json()
            .with_filter(
                EnvFilter::from_default_env().and(filter_fn(|meta| meta.target() != ACCESS_TARGET)),
            )
            .boxed()
    } else {
        // Pretty mode renders access events through the fmt formatter like any
        // other `INFO` line (the emit helper writes them as a plain message), so
        // they share the same timestamp, coloring, and `at` location.
        fmt_layer
            .pretty()
            .with_filter(EnvFilter::from_default_env())
            .boxed()
    };
    layers.push(formatter);

    if config.tracing.structured && config.access_log.enabled {
        let access_layer = AccessLogLayer {
            make_writer: writer,
        }
        .with_filter(
            EnvFilter::from_default_env().and(filter_fn(|meta| meta.target() == ACCESS_TARGET)),
        )
        .boxed();
        layers.push(access_layer);
    }

    let mut tracer_provider: Option<SdkTracerProvider> = None;
    if !config.tracing.endpoint.is_empty() {
        let layer = {
            let exporter = opentelemetry_otlp::SpanExporter::builder()
                .with_tonic()
                .with_endpoint(&config.tracing.endpoint)
                .build()
                .unwrap();

            opentelemetry::global::set_text_map_propagator(TraceContextPropagator::new());
            let sampler = Sampler::TraceIdRatioBased(config.tracing.trace_sampling_ratio);

            let provider = SdkTracerProvider::builder()
                .with_resource(config.opentelemetry_resource())
                .with_sampler(sampler)
                .with_batch_exporter(exporter)
                .build();
            let tracer = provider.tracer_with_scope(config.opentelemetry_scope());

            tracer_provider = Some(provider);
            tracing_opentelemetry::layer()
                .with_tracer(tracer)
                .with_filter(filter_fn(|meta| meta.target() != ACCESS_TARGET))
                .boxed()
        };
        layers.push(layer);
    }

    use tracing_subscriber::layer::SubscriberExt as _;
    let subscriber = tracing_subscriber::Registry::default().with(layers);
    tracing::subscriber::set_global_default(subscriber).unwrap();

    let max_level = tracing_core::LevelFilter::current().as_log();
    tracing_log::LogTracer::builder()
        // Note that we must call this *after* setting the global default
        // subscriber, so that we get its max level hint.
        .with_max_level(max_level)
        .init()
        .expect("Failed to set global tracing logger.");

    Tracing {
        provider: tracer_provider,
        _guard: guard,
    }
}

/// Starts the background thread that writes log events to `out` and returns the
/// writer loggers hand their events to, with the guard that flushes it on drop.
/// Queued events are coalesced into writes of up to [`LOG_WRITE_BUFFER_BYTES`]; a
/// full queue makes loggers wait instead of dropping events.
fn log_writer<W: Write + Send + 'static>(out: W) -> (NonBlocking, WorkerGuard) {
    NonBlockingBuilder::default()
        .buffered_lines_limit(LOG_WRITER_QUEUE_CAPACITY)
        .lossy(false)
        .thread_name("log-writer")
        .finish(BufWriter::with_capacity(LOG_WRITE_BUFFER_BYTES, out))
}

/// Number of events the log writer queues before loggers wait for it. An
/// access-log event holds at most [`crate::access_log::MAX_ACCESS_EVENT_BYTES`]
/// plus one record, so queued access records take about 64 MiB when records are
/// small; a record is never split, so one large record per event can exceed it.
const LOG_WRITER_QUEUE_CAPACITY: usize = 2048;

const LOG_WRITE_BUFFER_BYTES: usize = 64 * 1024;

/// Renders access-log events as nested `{ "type": "access", "access": { ... } }`
/// envelopes, one line per access record, and hands all lines of one event to the
/// shared non-blocking log writer in a single write. Installed only when
/// structured logging and access logs are both enabled; in pretty mode the fmt
/// layer records these events, which the emit helper writes as a plain message so
/// it renders like any other `INFO` line.
struct AccessLogLayer<W> {
    make_writer: W,
}

impl<S, W> Layer<S> for AccessLogLayer<W>
where
    S: Subscriber,
    W: for<'writer> MakeWriter<'writer> + 'static,
{
    fn on_event(&self, event: &Event<'_>, _ctx: Context<'_, S>) {
        if event.metadata().target() != ACCESS_TARGET {
            return;
        }

        let timestamp = time::OffsetDateTime::now_utc()
            .format(&time::format_description::well_known::Rfc3339)
            .unwrap_or_default();
        let level = event.metadata().level().as_str();

        let mut visitor = AccessFieldVisitor {
            envelope: format!(
                r#"{{"timestamp":"{timestamp}","level":"{level}","type":"access","access":"#
            ),
            lines: Vec::new(),
        };
        event.record(&mut visitor);
        if visitor.lines.is_empty() {
            return;
        }

        let _ = self.make_writer.make_writer().write_all(&visitor.lines);
    }
}

/// Wraps each `\n`-separated line of the single `access` field emitted by the
/// access-log helper in the envelope opened by `envelope`, appending the
/// newline-terminated results to `lines`.
struct AccessFieldVisitor {
    envelope: String,
    lines: Vec<u8>,
}

impl Visit for AccessFieldVisitor {
    fn record_str(&mut self, field: &Field, value: &str) {
        if field.name() == "access" && self.lines.is_empty() {
            append_envelope_lines(&mut self.lines, &self.envelope, value);
        }
    }

    fn record_debug(&mut self, _field: &Field, _value: &dyn std::fmt::Debug) {}
}

/// Appends one newline-terminated envelope line to `lines` for each
/// `\n`-separated compact `access` object in `access`.
fn append_envelope_lines(lines: &mut Vec<u8>, envelope: &str, access: &str) {
    let count = access.split('\n').count();
    lines.reserve(access.len() + count * (envelope.len() + 2));
    for line in access.split('\n') {
        lines.extend_from_slice(envelope.as_bytes());
        lines.extend_from_slice(line.as_bytes());
        lines.extend_from_slice(b"}\n");
    }
}

pub struct Tracing {
    provider: Option<SdkTracerProvider>,
    _guard: WorkerGuard,
}

impl Drop for Tracing {
    fn drop(&mut self) {
        if let Some(provider) = &self.provider {
            if let Err(err) = provider.shutdown() {
                tracing::warn!("Failed to shut down the tracer provider: {}", err);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::access_log::{
        emit_access, AccessLogConfig, AccessRecord, AccessTarget, MAX_ACCESS_EVENT_BYTES,
    };
    use serde_json::{json, Value};
    use std::sync::{Arc, Condvar, Mutex};
    use std::time::Duration;
    use tracing_subscriber::layer::SubscriberExt as _;

    #[test]
    fn access_layer_writes_all_records_of_a_call_in_one_write() {
        let records: Vec<AccessRecord> = (0..3)
            .map(|n| AccessRecord::new(json!({ "n": n })))
            .collect();

        let writes = emit_captured(&records);

        assert_eq!(writes.len(), 1);
        let envelopes = parse_envelopes(&writes[0]);
        assert_eq!(envelopes.len(), 3);
        for (index, envelope) in envelopes.iter().enumerate() {
            assert_eq!(envelope["type"], json!("access"));
            assert_eq!(envelope["level"], json!("INFO"));
            assert_eq!(envelope["timestamp"], envelopes[0]["timestamp"]);
            assert_eq!(envelope["access"]["request"]["index"], json!(index));
            assert_eq!(
                envelope["access"]["request"]["params"],
                json!({ "n": index })
            );
        }
    }

    fn emit_captured(records: &[AccessRecord]) -> Vec<Vec<u8>> {
        let writes = CapturedWrites::default();
        let subscriber = tracing_subscriber::registry().with(AccessLogLayer {
            make_writer: writes.clone(),
        });
        let mut config = AccessLogConfig::new(true, Vec::new());
        config.structured = true;
        let target = AccessTarget {
            operation: None,
            endpoint: "POST /batch".to_string(),
        };
        tracing::subscriber::with_default(subscriber, || {
            emit_access(&config, "REST", &target, &[], records, 200, None);
        });
        writes.take()
    }

    #[derive(Clone, Default)]
    struct CapturedWrites(Arc<Mutex<Vec<Vec<u8>>>>);

    impl CapturedWrites {
        fn take(&self) -> Vec<Vec<u8>> {
            std::mem::take(&mut self.0.lock().unwrap())
        }
    }

    impl<'writer> MakeWriter<'writer> for CapturedWrites {
        type Writer = CapturedWrites;

        fn make_writer(&'writer self) -> Self::Writer {
            self.clone()
        }
    }

    impl Write for CapturedWrites {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().push(buf.to_vec());
            Ok(buf.len())
        }

        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    fn parse_envelopes(write: &[u8]) -> Vec<Value> {
        let text = std::str::from_utf8(write).unwrap();
        assert!(text.ends_with('\n'));
        text.lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect()
    }

    #[test]
    fn access_layer_splits_a_large_call_into_bounded_writes() {
        let records: Vec<AccessRecord> = (0..40)
            .map(|n| AccessRecord::new(json!({ "n": n, "id": "x".repeat(2000) })))
            .collect();

        let writes = emit_captured(&records);

        assert!(writes.len() > 1);
        let mut indexes = Vec::new();
        for (position, write) in writes.iter().enumerate() {
            let accesses: Vec<String> = parse_envelopes(write)
                .iter()
                .map(|envelope| {
                    indexes.push(envelope["access"]["request"]["index"].clone());
                    serde_json::to_string(&envelope["access"]).unwrap()
                })
                .collect();
            let event_bytes = accesses.join("\n").len();
            let last_line = accesses.last().unwrap().len();
            assert!(event_bytes - last_line - 1 < MAX_ACCESS_EVENT_BYTES);
            if position + 1 < writes.len() {
                assert!(event_bytes >= MAX_ACCESS_EVENT_BYTES);
            }
        }
        assert_eq!(indexes, (0..40).map(|n| json!(n)).collect::<Vec<_>>());
    }

    #[test]
    fn log_writer_flushes_queued_events_on_drop() {
        let output = SharedOutput::default();
        let (writer, guard) = log_writer(output.clone());

        for n in 0..3 {
            writer
                .make_writer()
                .write_all(format!("event {n}\n").as_bytes())
                .unwrap();
        }
        drop(guard);

        assert_eq!(output.text(), "event 0\nevent 1\nevent 2\n");
    }

    #[derive(Clone, Default)]
    struct SharedOutput {
        written: Arc<Mutex<Vec<u8>>>,
        gate: Option<Arc<(Mutex<bool>, Condvar)>>,
    }

    impl SharedOutput {
        fn gated() -> Self {
            Self {
                written: Arc::default(),
                gate: Some(Arc::new((Mutex::new(false), Condvar::new()))),
            }
        }

        fn open(&self) {
            if let Some(gate) = &self.gate {
                *gate.0.lock().unwrap() = true;
                gate.1.notify_all();
            }
        }

        fn text(&self) -> String {
            String::from_utf8(self.written.lock().unwrap().clone()).unwrap()
        }
    }

    impl Write for SharedOutput {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            if let Some(gate) = &self.gate {
                let open = gate.0.lock().unwrap();
                drop(gate.1.wait_while(open, |open| !*open).unwrap());
            }
            self.written.lock().unwrap().extend_from_slice(buf);
            Ok(buf.len())
        }

        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn log_writer_waits_instead_of_dropping_when_the_queue_is_full() {
        let output = SharedOutput::gated();
        let (writer, guard) = log_writer(output.clone());
        let events = 4 * LOG_WRITER_QUEUE_CAPACITY;
        let event = |n: usize| format!("{n:0>99}\n");

        let producer = std::thread::spawn(move || {
            for n in 0..events {
                writer.make_writer().write_all(event(n).as_bytes()).unwrap();
            }
        });
        std::thread::sleep(Duration::from_millis(500));
        assert!(!producer.is_finished());

        output.open();
        producer.join().unwrap();
        drop(guard);

        let expected: String = (0..events).map(event).collect();
        assert_eq!(output.text(), expected);
    }

    #[test]
    fn envelope_lines_wrap_each_access_object() {
        let envelope =
            r#"{"timestamp":"2026-01-01T00:00:00Z","level":"INFO","type":"access","access":"#;
        let mut lines = Vec::new();
        append_envelope_lines(
            &mut lines,
            envelope,
            "{\"request\":{\"index\":0}}\n{\"request\":{\"index\":1,\"note\":\"a\\nb\"}}",
        );

        let lines = String::from_utf8(lines).unwrap();
        assert!(lines.ends_with('\n'));
        let parsed: Vec<Value> = lines
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        assert_eq!(
            parsed,
            [
                json!({"timestamp": "2026-01-01T00:00:00Z", "level": "INFO", "type": "access",
                       "access": {"request": {"index": 0}}}),
                json!({"timestamp": "2026-01-01T00:00:00Z", "level": "INFO", "type": "access",
                       "access": {"request": {"index": 1, "note": "a\nb"}}}),
            ]
        );
    }
}
