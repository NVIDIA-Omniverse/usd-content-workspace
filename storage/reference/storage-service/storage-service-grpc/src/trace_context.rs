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

//! W3C trace context propagation for outbound gRPC requests.

use opentelemetry::propagation::{Injector, TextMapPropagator};
use opentelemetry_sdk::propagation::TraceContextPropagator;
use tonic::metadata::{MetadataKey, MetadataMap, MetadataValue};
use tracing::Span;
use tracing_opentelemetry::OpenTelemetrySpanExt;

/// Write the trace context of `span` into the metadata of an outbound gRPC request, so the callee
/// continues the trace with `span` as the parent. Writes nothing when traces are not exported.
pub fn inject_trace_context(span: &Span, metadata: &mut MetadataMap) {
    TraceContextPropagator::new().inject_context(&span.context(), &mut MetadataMapInjector(metadata));
}

struct MetadataMapInjector<'a>(&'a mut MetadataMap);

impl Injector for MetadataMapInjector<'_> {
    fn set(&mut self, key: &str, value: String) {
        if let (Ok(key), Ok(value)) = (MetadataKey::from_bytes(key.as_bytes()), MetadataValue::try_from(&value)) {
            self.0.insert(key, value);
        }
    }
}

#[cfg(test)]
mod tests {
    use opentelemetry::trace::{TraceContextExt, TracerProvider};
    use opentelemetry_sdk::trace::SdkTracerProvider;
    use tracing::info_span;
    use tracing_subscriber::layer::SubscriberExt;

    use super::*;

    const TRACEPARENT: &str = "traceparent";
    const TRACESTATE: &str = "tracestate";

    #[test]
    fn test_inject_trace_context_writes_span_as_parent() {
        let provider = SdkTracerProvider::builder().build();
        let subscriber =
            tracing_subscriber::registry().with(tracing_opentelemetry::layer().with_tracer(provider.tracer("test")));

        tracing::subscriber::with_default(subscriber, || {
            let span = info_span!("client_call");
            let mut metadata = MetadataMap::new();

            inject_trace_context(&span, &mut metadata);

            let context = span.context();
            let span_context = context.span().span_context().clone();
            let expected = format!("00-{}-{}-01", span_context.trace_id(), span_context.span_id());
            assert_eq!(metadata.get(TRACEPARENT).unwrap(), expected.as_str());
            assert_eq!(metadata.get(TRACESTATE).unwrap(), "");
            assert_eq!(metadata.len(), 2);
        });
    }

    #[test]
    fn test_inject_trace_context_without_trace_export_writes_nothing() {
        tracing::subscriber::with_default(tracing_subscriber::registry(), || {
            let span = info_span!("client_call");
            let mut metadata = MetadataMap::new();

            inject_trace_context(&span, &mut metadata);

            assert!(metadata.is_empty());
        });
    }
}
