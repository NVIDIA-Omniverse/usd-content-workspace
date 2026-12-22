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

use super::{validate_origin, BudgetService, MAX_OUTBOUND_METADATA_BYTES, TRANSPORT_RESERVE_BYTES};
use crate::forward::{apply, scope, ForwardedHeaders};
use std::{
    future::{ready, Ready},
    sync::{Arc, Mutex},
    task::{Context, Poll},
};
use tonic::{
    body::Body,
    codegen::{http, Service},
};

#[derive(Clone, Default)]
struct Recorder(Arc<Mutex<Vec<http::HeaderMap>>>);

impl<B> Service<http::Request<B>> for Recorder {
    type Response = http::Response<Body>;
    type Error = tonic::transport::Error;
    type Future = Ready<Result<Self::Response, Self::Error>>;

    fn poll_ready(&mut self, _: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        Poll::Ready(Ok(()))
    }

    fn call(&mut self, request: http::Request<B>) -> Self::Future {
        self.0.lock().unwrap().push(request.headers().clone());
        ready(Ok(http::Response::new(Body::empty())))
    }
}

fn headers(entries: &[(&str, &str)]) -> http::HeaderMap {
    let mut headers = http::HeaderMap::new();
    for (name, value) in entries {
        headers.append(
            http::HeaderName::from_bytes(name.as_bytes()).unwrap(),
            value.parse().unwrap(),
        );
    }
    headers
}

// Use the public tonic parts conversion rather than forging the private
// provenance extension. The real apply() must mark exactly what it added.
async fn request(forwarded: http::HeaderMap, owned: http::HeaderMap) -> http::Request<Body> {
    scope(ForwardedHeaders(forwarded), async {
        let mut request = tonic::Request::new(Body::empty());
        *request.metadata_mut() = tonic::metadata::MetadataMap::from_headers(owned);
        apply(&mut request);
        let (metadata, extensions, body) = request.into_parts();
        let mut request = http::Request::builder()
            .method(http::Method::POST)
            .uri("/test.Service/Call?source=budget-test")
            .version(http::Version::HTTP_2)
            .body(body)
            .unwrap();
        *request.headers_mut() = metadata.into_headers();
        request
            .headers_mut()
            .insert("content-type", "application/grpc".parse().unwrap());
        request
            .headers_mut()
            .insert("te", "trailers".parse().unwrap());
        *request.extensions_mut() = extensions;
        request
    })
    .await
}

// Independent HTTP/2 header-list arithmetic: include repeated fields and the
// encoded wire bytes, along with the explicitly reserved later transport work.
fn budget_bytes(request: &http::Request<Body>) -> usize {
    TRANSPORT_RESERVE_BYTES
        + 32
        + ":method".len()
        + request.method().as_str().len()
        + 32
        + ":path".len()
        + request.uri().path_and_query().unwrap().as_str().len()
        + request
            .headers()
            .iter()
            .map(|(name, value)| 32 + name.as_str().len() + value.as_bytes().len())
            .sum::<usize>()
}

async fn recorded(request: http::Request<Body>) -> http::HeaderMap {
    let recorder = Recorder::default();
    BudgetService::new(recorder.clone())
        .call(request)
        .await
        .unwrap();
    let mut calls = recorder.0.lock().unwrap();
    assert_eq!(calls.len(), 1);
    calls.pop().unwrap()
}

async fn padding_leaving(bytes: usize) -> String {
    let empty = request(http::HeaderMap::new(), headers(&[("x-owned", "")])).await;
    "p".repeat(MAX_OUTBOUND_METADATA_BYTES - budget_bytes(&empty) - bytes)
}

#[test]
fn validated_origins_bound_the_transport_reservation() {
    for origin in [
        "http://storage",
        "https://storage:443",
        "http://[::1]:50051",
    ] {
        assert!(validate_origin(&origin.parse().unwrap()).is_ok());
    }
    let accepted: http::Uri = format!("https://{}", "a".repeat(512)).parse().unwrap();
    let rejected: http::Uri = format!("https://{}", "a".repeat(513)).parse().unwrap();
    assert!(validate_origin(&accepted).is_ok());
    assert!(validate_origin(&rejected).is_err());
    for origin in ["ftp://storage", "storage:50051", "/only/a/path"] {
        assert!(validate_origin(&origin.parse().unwrap()).is_err());
    }
}

#[tokio::test]
async fn exact_limit_is_admitted_and_one_extra_byte_omits_the_whole_value() {
    let baseline = request(headers(&[("x-payload", "")]), http::HeaderMap::new()).await;
    let length = MAX_OUTBOUND_METADATA_BYTES - budget_bytes(&baseline);
    for (extra, retained) in [(0, true), (1, false)] {
        let value = "v".repeat(length + extra);
        let outbound = request(headers(&[("x-payload", &value)]), http::HeaderMap::new()).await;
        assert_eq!(budget_bytes(&outbound), MAX_OUTBOUND_METADATA_BYTES + extra);
        let actual = recorded(outbound).await;
        if retained {
            assert_eq!(actual["x-payload"].as_bytes(), value.as_bytes());
        } else {
            assert!(!actual.contains_key("x-payload"), "never truncate a value");
        }
        assert_eq!(actual["content-type"], "application/grpc");
        assert_eq!(actual["te"], "trailers");
    }
}

#[tokio::test]
async fn admission_sorts_names_and_preserves_repeated_whole_value_order() {
    let padding = padding_leaving(79).await;
    // x-a:first costs 40 bytes and x-a:last costs 39. Insertion order of names
    // must not let x-z use the space first, and a skipped large middle value
    // must not suppress the later small value of the same name.
    let forwarded = headers(&[
        ("x-z", "late"),
        ("x-a", "first"),
        ("x-a", &"large".repeat(400)),
        ("x-a", "last"),
    ]);
    let actual = recorded(request(forwarded, headers(&[("x-owned", &padding)])).await).await;
    assert_eq!(
        actual
            .get_all("x-a")
            .iter()
            .map(|value| value.to_str().unwrap())
            .collect::<Vec<_>>(),
        ["first", "last"]
    );
    assert!(!actual.contains_key("x-z"));
    assert_eq!(actual["x-owned"].as_bytes(), padding.as_bytes());
}

#[tokio::test]
async fn binary_metadata_is_charged_for_its_base64_wire_bytes() {
    let decoded = vec![0xab; 1500];
    let mut metadata = tonic::metadata::MetadataMap::new();
    metadata.insert_bin(
        "payload-bin",
        tonic::metadata::MetadataValue::from_bytes(&decoded),
    );
    let encoded = metadata.into_headers()["payload-bin"].clone();
    assert_eq!(encoded.as_bytes().len(), 2000);
    let mut forwarded = headers(&[("x-request-id", "safe-request")]);
    forwarded.insert("payload-bin", encoded.clone());
    // Decoded bytes would fit in this remainder; the actual wire value cannot.
    let padding = padding_leaving(1800).await;
    let actual =
        recorded(request(forwarded.clone(), headers(&[("x-owned", &padding)])).await).await;
    assert!(!actual.contains_key("payload-bin"));
    assert_eq!(actual["x-request-id"], "safe-request");

    let actual = recorded(request(forwarded, http::HeaderMap::new()).await).await;
    assert_eq!(actual["payload-bin"], encoded);
}

#[tokio::test]
async fn authentication_and_trace_replacements_with_identical_bytes_are_never_dropped() {
    use tracing::Instrument as _;

    let _probe = crate::test_fixtures::trace_probe::probe();
    let span = tracing::info_span!("owned_trace_budget");
    let parent = headers(&[
        (
            "traceparent",
            "00-12345678901234567890123456789012-1234567890123456-01",
        ),
        ("tracestate", &format!("vendor={}", "s".repeat(128))),
    ]);
    assert!(otel_tools::context::propagate::extract(&span, &parent));
    let mut injected = http::HeaderMap::new();
    otel_tools::context::propagate::inject(&span, &mut injected);
    assert_eq!(injected["traceparent"].as_bytes().len(), 55);
    assert!(injected.contains_key("tracestate"));

    let authorization = format!("Bearer {}", "a".repeat(6000));
    let mut forwarded = injected.clone();
    forwarded.insert("authorization", authorization.parse().unwrap());
    // This sorts before trace fields and would fit only if their owned cost
    // were omitted from the baseline. That must not evict the owned trace.
    forwarded.insert("a-optional", "optional".repeat(100).parse().unwrap());
    let mut outbound = request(forwarded, http::HeaderMap::new()).await;
    // Owners can write exactly the same bytes after apply(). Equality of
    // provenance alone must not classify these owner-controlled fields as safe
    // to evict, even when an optional caller header would otherwise fit.
    outbound
        .headers_mut()
        .insert("authorization", authorization.parse().unwrap());
    otel_tools::context::propagate::inject(&span, outbound.headers_mut());
    let actual = recorded(outbound).instrument(span).await;
    assert_eq!(actual["authorization"], authorization);
    assert_eq!(actual["traceparent"], injected["traceparent"]);
    assert_eq!(actual["tracestate"], injected["tracestate"]);
    assert!(!actual.contains_key("a-optional"));
}

#[tokio::test]
async fn caller_trace_fields_are_optional_when_no_trace_context_is_injected() {
    use tracing::instrument::WithSubscriber as _;

    async {
        let padding = padding_leaving(0).await;
        let outbound = request(
            headers(&[
                (
                    "traceparent",
                    "00-12345678901234567890123456789012-1234567890123456-01",
                ),
                ("tracestate", "vendor=caller"),
            ]),
            headers(&[("x-owned", &padding)]),
        )
        .await;
        let mut injected = http::HeaderMap::new();
        otel_tools::context::propagate::inject(&tracing::Span::current(), &mut injected);
        assert!(injected.is_empty());
        let actual = recorded(outbound).await;
        assert!(!actual.contains_key("traceparent"));
        assert!(!actual.contains_key("tracestate"));
        assert_eq!(actual["x-owned"].as_bytes(), padding.as_bytes());
    }
    .with_subscriber(tracing::subscriber::NoSubscriber::default())
    .await;
}

#[tokio::test]
async fn empty_owned_tracestate_does_not_protect_a_caller_tracestate() {
    use tracing::Instrument as _;

    let _probe = crate::test_fixtures::trace_probe::probe();
    let span = tracing::info_span!("empty_tracestate_budget");
    let mut injected = http::HeaderMap::new();
    otel_tools::context::propagate::inject(&span, &mut injected);
    assert!(injected.contains_key("traceparent"));
    assert!(!injected.contains_key("tracestate"));
    let padding =
        padding_leaving(32 + "traceparent".len() + injected["traceparent"].as_bytes().len()).await;
    let mut forwarded = injected.clone();
    forwarded.insert("tracestate", "vendor=caller".parse().unwrap());
    let mut outbound = request(forwarded, headers(&[("x-owned", &padding)])).await;
    otel_tools::context::propagate::inject(&span, outbound.headers_mut());
    // The real injector leaves an existing caller tracestate untouched when
    // the owned context has no state. Only traceparent is an owned replacement.
    assert_eq!(outbound.headers()["tracestate"], "vendor=caller");
    let actual = recorded(outbound).instrument(span).await;
    assert_eq!(actual["traceparent"], injected["traceparent"]);
    assert!(!actual.contains_key("tracestate"));
    assert_eq!(actual["x-owned"].as_bytes(), padding.as_bytes());
}

#[tokio::test]
async fn changed_values_and_appended_owner_values_are_retained() {
    for append in [false, true] {
        let owned = "o".repeat(6000);
        let mut outbound = request(
            headers(&[("x-replaced", "caller"), ("x-optional", &"v".repeat(2000))]),
            http::HeaderMap::new(),
        )
        .await;
        if append {
            outbound
                .headers_mut()
                .append("x-replaced", owned.parse().unwrap());
        } else {
            outbound
                .headers_mut()
                .insert("x-replaced", owned.parse().unwrap());
        }
        let actual = recorded(outbound).await;
        let values = actual
            .get_all("x-replaced")
            .iter()
            .map(|value| value.to_str().unwrap())
            .collect::<Vec<_>>();
        if append {
            assert_eq!(values, ["caller", owned.as_str()]);
        } else {
            assert_eq!(values, [owned.as_str()]);
        }
        assert!(!actual.contains_key("x-optional"));
    }
}

#[tokio::test]
async fn existing_owned_metadata_overflow_fails_before_the_inner_service() {
    let credential = format!("Bearer {}", "secret".repeat(1400));
    let outbound = request(
        headers(&[
            ("authorization", "caller"),
            ("x-request-id", "safe-request"),
        ]),
        headers(&[("authorization", &credential)]),
    )
    .await;
    let recorder = Recorder::default();
    let response = BudgetService::new(recorder.clone())
        .call(outbound)
        .await
        .unwrap();
    let status = tonic::Status::from_header_map(response.headers()).unwrap();
    assert_eq!(status.code(), tonic::Code::ResourceExhausted);
    assert!(status.message().contains("service-owned"));
    assert!(!status.message().contains("secret"));
    assert!(recorder.0.lock().unwrap().is_empty());
}

#[tokio::test]
async fn unmarked_headers_cannot_be_removed_to_make_a_request_fit() {
    let mut outbound = request(http::HeaderMap::new(), http::HeaderMap::new()).await;
    outbound
        .headers_mut()
        .insert("x-unmarked", "u".repeat(8192).parse().unwrap());
    let recorder = Recorder::default();
    let response = BudgetService::new(recorder.clone())
        .call(outbound)
        .await
        .unwrap();
    assert_eq!(
        tonic::Status::from_header_map(response.headers())
            .unwrap()
            .code(),
        tonic::Code::ResourceExhausted
    );
    assert!(recorder.0.lock().unwrap().is_empty());
}

#[tokio::test]
async fn generated_client_decodes_local_overflow_without_a_transport_call() {
    use storage_proto::nvidia::omniverse::storage::metadata::v1alpha::{
        metadata_service_client::MetadataServiceClient, GetMetadataRequest,
    };

    let recorder = Recorder::default();
    let mut client = MetadataServiceClient::new(BudgetService::new(recorder.clone()));
    let mut request = tonic::Request::new(GetMetadataRequest::default());
    request.metadata_mut().insert(
        "authorization",
        format!("Bearer {}", "s".repeat(8192)).parse().unwrap(),
    );
    let status = client.get_metadata(request).await.unwrap_err();
    assert_eq!(status.code(), tonic::Code::ResourceExhausted);
    assert!(status.message().contains("service-owned"));
    assert!(recorder.0.lock().unwrap().is_empty());
}

#[tokio::test]
async fn each_attempt_budgets_after_the_auth_and_trace_layers() {
    let _probe = crate::test_fixtures::trace_probe::probe();
    let recorder = Recorder::default();
    let credential = Arc::new(Mutex::new("Bearer small-service-token".to_string()));
    let interceptor_credential = Arc::clone(&credential);
    let interceptor = move |mut request: tonic::Request<()>| {
        request.metadata_mut().insert(
            "authorization",
            interceptor_credential.lock().unwrap().parse().unwrap(),
        );
        Ok(request)
    };
    // This is the production trace -> auth -> budget order with only Channel
    // replaced by a recorder. The real tonic interceptor must preserve the
    // provenance extension during HTTP -> tonic -> HTTP conversion.
    let mut stack =
        crate::outbound::trace_layer(tonic::service::interceptor::InterceptedService::new(
            BudgetService::new(recorder.clone()),
            interceptor,
        ));
    let caller = headers(&[
        ("authorization", "Bearer caller-must-not-win"),
        ("x-request-id", "retry-request"),
        ("x-optional", &"v".repeat(2000)),
    ]);
    drop(
        stack
            .call(request(caller.clone(), http::HeaderMap::new()).await)
            .await
            .unwrap(),
    );
    let refreshed = format!("Bearer {}", "r".repeat(6500));
    *credential.lock().unwrap() = refreshed.clone();
    drop(
        stack
            .call(request(caller, http::HeaderMap::new()).await)
            .await
            .unwrap(),
    );

    let calls = recorder.0.lock().unwrap();
    assert_eq!(calls.len(), 2);
    assert_eq!(calls[0]["authorization"], "Bearer small-service-token");
    assert_eq!(calls[1]["authorization"], refreshed);
    assert!(calls[0].contains_key("x-optional"));
    assert!(!calls[1].contains_key("x-optional"));
    for call in calls.iter() {
        assert_eq!(call["x-request-id"], "retry-request");
        let traceparent = call["traceparent"].to_str().unwrap();
        assert_eq!(traceparent.len(), 55);
        assert_ne!(&traceparent[3..35], "00000000000000000000000000000000");
    }
}

#[tokio::test]
async fn rpc_trimming_does_not_mutate_request_context_or_the_cached_worker_subset() {
    use crate::forward::{current, from_wire, scope_request, worker_wire_headers, HeaderNames};

    let mut forwarded = headers(&[("x-request-id", "unchanged")]);
    let mut names = "x-request-id".parse::<HeaderNames>().unwrap();
    for index in 0..8 {
        let name = http::HeaderName::from_bytes(format!("x-bulk-{index}").as_bytes()).unwrap();
        forwarded.insert(name.clone(), "v".repeat(900).parse().unwrap());
        names.0.push(name);
    }
    let original = ForwardedHeaders(forwarded);
    scope_request(original.clone(), names, async {
        let cached = worker_wire_headers().expect("the durable subset fits its separate budget");
        assert_eq!(from_wire(Some(&cached)), original);
        let big_auth = format!("Bearer {}", "a".repeat(5000));
        let constrained =
            recorded(request(current().0, headers(&[("authorization", &big_auth)])).await).await;
        assert!(constrained.len() < original.0.len());
        assert_eq!(current(), original);
        assert_eq!(worker_wire_headers(), Some(cached.clone()));

        // A different downstream call gets a fresh allowance. Trimming the
        // authenticated call must not poison either task-local source.
        let unconstrained = recorded(request(current().0, http::HeaderMap::new()).await).await;
        let retained_bulk = |metadata: &http::HeaderMap| {
            metadata
                .keys()
                .filter(|name| name.as_str().starts_with("x-bulk-"))
                .count()
        };
        assert!(retained_bulk(&unconstrained) > retained_bulk(&constrained));
        assert_eq!(current(), original);
        assert_eq!(worker_wire_headers(), Some(cached));
    })
    .await;
}

#[tokio::test]
async fn omission_warning_bounds_names_and_examples_without_logging_values() {
    use tracing::instrument::WithSubscriber as _;

    #[derive(Clone, Default)]
    struct Writer(Arc<Mutex<Vec<u8>>>);
    impl std::io::Write for Writer {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().extend_from_slice(bytes);
            Ok(bytes.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for Writer {
        type Writer = Self;
        fn make_writer(&'a self) -> Self {
            self.clone()
        }
    }

    let writer = Writer::default();
    let subscriber = tracing_subscriber::fmt()
        .without_time()
        .with_ansi(false)
        .with_writer(writer.clone())
        .finish();
    let secret = format!("never-log-this-value-{}", "s".repeat(900));
    let long_name = "n".repeat(200);
    let mut forwarded = http::HeaderMap::new();
    for index in 0..100 {
        forwarded.insert(
            http::HeaderName::from_bytes(format!("x-{index:03}-{long_name}").as_bytes()).unwrap(),
            secret.parse().unwrap(),
        );
    }
    async {
        let credential = format!("Bearer {}", "a".repeat(6500));
        let actual =
            recorded(request(forwarded, headers(&[("authorization", &credential)])).await).await;
        assert_eq!(
            actual.len(),
            3,
            "only auth and the two gRPC transport headers remain"
        );
        assert_eq!(actual["authorization"], credential);
    }
    .with_subscriber(crate::test_fixtures::tracing_capture::dispatch(subscriber))
    .await;
    let logs = String::from_utf8(writer.0.lock().unwrap().clone()).unwrap();
    assert_eq!(logs.lines().count(), 1, "{logs}");
    assert!(
        logs.contains("WARN") && logs.contains("omitted_count=100"),
        "{logs}"
    );
    assert_eq!(
        logs.matches("outbound RPC metadata budget").count(),
        8,
        "{logs}"
    );
    assert!(logs.contains(&format!("{} bytes", secret.len())), "{logs}");
    assert!(!logs.contains("never-log-this-value"));
    assert!(!logs.contains(&long_name));
    assert!(logs.len() < 1600, "diagnostics were {} bytes", logs.len());
}
