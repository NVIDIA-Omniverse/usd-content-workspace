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

//! Request-scoped outbound header propagation. Queue serialization is explicitly bounded.
use clap::Args;
use std::{future::Future, str::FromStr, sync::OnceLock};
use tonic::codegen::http::{HeaderMap, HeaderName};

pub mod budget;

// Retain provenance through Tonic's request-to-HTTP conversion. The final
// outbound layer may remove only these values, never service-owned metadata.
#[derive(Clone, Default)]
struct ForwardedMetadata(HeaderMap);

pub fn validate_name(name: &str) -> Result<HeaderName, String> {
    let name = HeaderName::from_str(name).map_err(|_| "invalid HTTP header name".to_string())?;
    if [
        "connection",
        "keep-alive",
        "proxy-connection",
        "te",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
        "content-type",
    ]
    .contains(&name.as_str())
        || name.as_str().starts_with("grpc-")
    {
        return Err("header is owned by the transport".into());
    }
    Ok(name)
}

fn is_credential_header(name: &HeaderName) -> bool {
    matches!(
        name.as_str(),
        "authorization" | "proxy-authorization" | "cookie" | "set-cookie"
    )
}

#[derive(Clone, Debug, Default)]
pub struct HeaderNames(pub Vec<HeaderName>);
impl FromStr for HeaderNames {
    type Err = String;
    fn from_str(raw: &str) -> Result<Self, String> {
        let mut names = Vec::new();
        for name in raw
            .split(',')
            .map(str::trim)
            .filter(|name| !name.is_empty())
        {
            let name = validate_name(&name.to_ascii_lowercase())
                .map_err(|reason| format!("{name}: {reason}"))?;
            if !names.contains(&name) {
                names.push(name);
            }
        }
        Ok(Self(names))
    }
}
#[derive(Args, Clone, Debug, Default)]
pub struct ForwardArgs {
    #[arg(long, env = "FORWARD_HEADERS", default_value = "")]
    pub forward_headers: HeaderNames,
    #[arg(long, env = "FORWARD_HEADERS_TO_WORKER", default_value = "")]
    pub forward_headers_to_worker: HeaderNames,
}
impl ForwardArgs {
    pub fn validate(&self) -> Result<(), String> {
        for name in &self.forward_headers_to_worker.0 {
            if !self.forward_headers.0.contains(name) {
                return Err(format!(
                    "FORWARD_HEADERS_TO_WORKER contains {name}, absent from FORWARD_HEADERS"
                ));
            }
            if is_credential_header(name) {
                return Err(format!(
                    "FORWARD_HEADERS_TO_WORKER must not contain credential header {name}"
                ));
            }
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ForwardedHeaders(pub HeaderMap);
tokio::task_local! {
    static HEADERS: ForwardedHeaders;
    static WORKER_NAMES: HeaderNames;
    static WORKER_WIRE: OnceLock<Option<prost_types::Value>>;
}
impl ForwardedHeaders {
    pub fn select(headers: &HeaderMap, names: &HeaderNames) -> Self {
        let mut selected = HeaderMap::new();
        for name in &names.0 {
            for value in headers.get_all(name) {
                selected.append(name.clone(), value.clone());
            }
        }
        Self(selected)
    }
}
pub fn current() -> ForwardedHeaders {
    HEADERS.try_with(Clone::clone).unwrap_or_default()
}
pub async fn scope<F: Future>(headers: ForwardedHeaders, future: F) -> F::Output {
    HEADERS.scope(headers, future).await
}
pub fn apply<T>(request: &mut tonic::Request<T>) {
    let forwarded = current();
    let mut provenance = request
        .extensions_mut()
        .remove::<ForwardedMetadata>()
        .unwrap_or_default();
    let mut headers = std::mem::take(request.metadata_mut()).into_headers();
    for name in forwarded.0.keys() {
        if !headers.contains_key(name) {
            for value in forwarded.0.get_all(name) {
                headers.append(name.clone(), value.clone());
                provenance.0.append(name.clone(), value.clone());
            }
        }
    }
    *request.metadata_mut() = tonic::metadata::MetadataMap::from_headers(headers);
    request.extensions_mut().insert(provenance);
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn config_names_and_subset() {
        assert!("".parse::<HeaderNames>().unwrap().0.is_empty());
        let names: HeaderNames = " X-Request-ID,authorization,x-request-id,cookie "
            .parse()
            .unwrap();
        assert_eq!(names.0.len(), 3);
        for invalid in [
            "bad name",
            "connection",
            "host",
            "grpc-timeout",
            "grpc-message",
        ] {
            assert!(invalid.parse::<HeaderNames>().is_err());
        }
        let mut config = ForwardArgs {
            forward_headers: names,
            forward_headers_to_worker: "x-request-id".parse().unwrap(),
        };
        config.validate().unwrap();
        config.forward_headers_to_worker = "x-other".parse().unwrap();
        let error = config.validate().unwrap_err();
        assert!(error.contains("FORWARD_HEADERS_TO_WORKER") && error.contains("FORWARD_HEADERS"));
    }

    #[test]
    fn credentials_are_valid_only_in_the_immediate_hop_allowlist() {
        for name in [
            "Authorization",
            "Proxy-Authorization",
            "Cookie",
            "Set-Cookie",
        ] {
            let mut config = ForwardArgs {
                forward_headers: format!("x-request-id,{name}").parse().unwrap(),
                forward_headers_to_worker: "x-request-id".parse().unwrap(),
            };
            config.validate().unwrap();
            config.forward_headers_to_worker = config.forward_headers.clone();
            let error = config.validate().unwrap_err();
            assert!(error.contains("FORWARD_HEADERS_TO_WORKER"), "{error}");
            assert!(error.contains(&name.to_ascii_lowercase()), "{error}");
        }
    }
    #[tokio::test]
    async fn selection_preserves_bytes_order_and_existing_values() {
        let mut source = HeaderMap::new();
        source.append("x-id", "one".parse().unwrap());
        source.append("x-id", "two".parse().unwrap());
        source.insert("payload-bin", "AQI=".parse().unwrap());
        source.insert(
            "x-opaque",
            tonic::codegen::http::HeaderValue::from_bytes(&[0x80, 0xff]).unwrap(),
        );
        source.insert("cookie", "session=abc".parse().unwrap());
        let selected = ForwardedHeaders::select(
            &source,
            &"x-id,payload-bin,x-opaque,cookie".parse().unwrap(),
        );
        let mut outside = tonic::Request::new(());
        apply(&mut outside);
        assert!(outside.metadata().is_empty());
        scope(selected.clone(), async {
            let mut request = tonic::Request::new(());
            apply(&mut request);
            assert_eq!(request.metadata().clone().into_headers(), selected.0);
            request
                .metadata_mut()
                .insert("x-id", "owned".parse().unwrap());
            apply(&mut request);
            assert_eq!(request.metadata().get_all("x-id").iter().count(), 1);
            assert_eq!(request.metadata().get("x-id").unwrap(), "owned");
        })
        .await;
    }
}

/// Bound the forwarded subset stored in durable generate events.
/// Diagnostics contain names and byte counts only, including for credentials.
/// Each outbound RPC separately budgets these values together with service-owned
/// and transport metadata, so a call may retain fewer values.
pub const MAX_FORWARDED_HEADER_BYTES: usize = 8 * 1024;

// HTTP/2 SETTINGS_MAX_HEADER_LIST_SIZE counts uncompressed name/value bytes and
// 32 bytes per entry, including repeated values of the same name.
fn header_list_bytes(name: &HeaderName, value: &[u8]) -> usize {
    name.as_str().len() + value.len() + 32
}

#[derive(Default)]
struct Omissions {
    total: usize,
    reasons: Vec<String>,
}

impl Omissions {
    fn record(&mut self, name: &str, reason: &str, bytes: Option<usize>) {
        self.total += 1;
        // Bound both the number of examples and their names. Even a malformed
        // queue message must not turn one warning into an unbounded log entry.
        if self.reasons.len() == 8 {
            return;
        }
        let name = HeaderName::from_str(name)
            .map(|name| {
                let name = name.as_str();
                if name.len() > 64 {
                    format!("{}...", &name[..64])
                } else {
                    name.to_string()
                }
            })
            .unwrap_or_else(|_| "invalid-name".into());
        let size = bytes.map_or_else(|| "size unavailable".into(), |size| format!("{size} bytes"));
        self.reasons.push(format!("{name}: {reason} ({size})"));
    }

    fn warn(&self) {
        if self.total > 0 {
            tracing::warn!(omitted_count = self.total, omitted = ?self.reasons,
                "Omitting forwarded headers from generate event");
        }
    }
}

pub fn to_wire(headers: &ForwardedHeaders) -> Option<prost_types::Value> {
    use prost_types::{value::Kind, ListValue, Struct, Value};
    let mut entries = Vec::new();
    let mut omitted = Omissions::default();
    let mut total_bytes = 0;
    for name in headers.0.keys() {
        for value in headers.0.get_all(name) {
            let bytes = value.as_bytes();
            let reason = if is_credential_header(name) {
                Some("credential header")
            } else if entries.len() >= 16 {
                Some("more than 16 values")
            } else if bytes.len() > 1024 {
                Some("more than 1024 bytes")
            } else if std::str::from_utf8(bytes).is_err() {
                Some("not UTF-8")
            } else if total_bytes + header_list_bytes(name, bytes) > MAX_FORWARDED_HEADER_BYTES {
                Some("more than 8192 header-list bytes")
            } else {
                None
            };
            if let Some(reason) = reason {
                omitted.record(name.as_str(), reason, Some(bytes.len()));
                continue;
            }
            total_bytes += header_list_bytes(name, bytes);
            let fields = [
                (
                    "name".to_string(),
                    Value {
                        kind: Some(Kind::StringValue(name.to_string())),
                    },
                ),
                (
                    "value".to_string(),
                    Value {
                        kind: Some(Kind::StringValue(
                            std::str::from_utf8(bytes)
                                .expect("validated UTF-8")
                                .to_string(),
                        )),
                    },
                ),
            ]
            .into();
            entries.push(Value {
                kind: Some(Kind::StructValue(Struct { fields })),
            });
        }
    }
    omitted.warn();
    (!entries.is_empty()).then_some(Value {
        kind: Some(Kind::ListValue(ListValue { values: entries })),
    })
}
pub fn from_wire(value: Option<&prost_types::Value>) -> ForwardedHeaders {
    use prost_types::value::Kind;
    use tonic::codegen::http::HeaderValue;
    let mut headers = HeaderMap::new();
    let mut omitted = Omissions::default();
    let mut total_bytes = 0;
    let Some(value) = value else {
        return ForwardedHeaders(headers);
    };
    let Some(Kind::ListValue(list)) = &value.kind else {
        omitted.record("forwarded_headers", "expected list", None);
        omitted.warn();
        return ForwardedHeaders(headers);
    };
    for value in &list.values {
        let Some(Kind::StructValue(entry)) = &value.kind else {
            omitted.record("unnamed", "expected object", None);
            continue;
        };
        let string = |key: &str| {
            entry.fields.get(key).and_then(|v| match &v.kind {
                Some(Kind::StringValue(s)) => Some(s.as_str()),
                _ => None,
            })
        };
        let (Some(name), Some(value)) = (string("name"), string("value")) else {
            omitted.record(
                "unnamed",
                "expected name and value strings",
                string("value").map(str::len),
            );
            continue;
        };
        // Invalid names may themselves contain arbitrary data. Only log a name
        // when it is syntactically a header name; never echo an invalid token.
        let result = validate_name(&name.to_ascii_lowercase()).and_then(|name| {
            if is_credential_header(&name) {
                return Err("credential header".into());
            }
            if headers.len() >= 16 {
                return Err("more than 16 values".into());
            }
            if value.len() > 1024 {
                return Err("more than 1024 bytes".into());
            }
            if total_bytes + header_list_bytes(&name, value.as_bytes()) > MAX_FORWARDED_HEADER_BYTES
            {
                return Err("more than 8192 header-list bytes".into());
            }
            HeaderValue::from_bytes(value.as_bytes())
                .map(|value| (name, value))
                .map_err(|_| "invalid HTTP header value".into())
        });
        match result {
            Ok((name, value)) => {
                total_bytes += header_list_bytes(&name, value.as_bytes());
                headers.append(name, value);
            }
            Err(reason) => omitted.record(name, &reason, Some(value.len())),
        }
    }
    omitted.warn();
    ForwardedHeaders(headers)
}

#[cfg(test)]
mod wire_tests {
    use super::*;
    use std::sync::{Arc, Mutex};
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

    #[test]
    fn wire_omits_short_credentials_on_publish_and_when_reading_existing_events() {
        let mut headers = HeaderMap::new();
        let mut entries = Vec::new();
        for name in [
            "authorization",
            "proxy-authorization",
            "cookie",
            "set-cookie",
        ] {
            headers.insert(name, "secret".parse().unwrap());
            entries.push(serde_json::json!({"name": name, "value": "secret"}));
        }
        // Encoding and decoding have independent callers. Check the actual
        // event body first, then feed a legacy event directly to the reader.
        assert!(to_wire(&ForwardedHeaders(headers)).is_none());
        entries.push(serde_json::json!({"name": "x-request-id", "value": "ok"}));
        let legacy = crate::utils::json_to_prost_value(&serde_json::Value::Array(entries)).unwrap();
        let retained = from_wire(Some(&legacy));
        assert_eq!(retained.0.len(), 1);
        assert_eq!(retained.0["x-request-id"], "ok");
    }

    #[test]
    fn wire_budget_counts_names_and_overhead_and_accepts_the_exact_boundary() {
        let mut headers = HeaderMap::new();
        let mut entries = Vec::new();
        // Seven full values plus a 760-byte value exactly consume 8192 bytes
        // after including the one-byte name and 32 bytes of overhead per entry.
        for size in [1024, 1024, 1024, 1024, 1024, 1024, 1024, 760] {
            let value = "v".repeat(size);
            headers.append("x", value.parse().unwrap());
            entries.push(serde_json::json!({"name": "x", "value": value}));
        }
        let expected = ForwardedHeaders(headers.clone());
        assert_eq!(from_wire(to_wire(&expected).as_ref()), expected);

        // Even a zero-byte value has a name and per-entry overhead. Exercise
        // untrusted wire input separately from the already-bounded publisher.
        headers.append("x", "".parse().unwrap());
        entries.push(serde_json::json!({"name": "x", "value": ""}));
        let wire = crate::utils::json_to_prost_value(&serde_json::json!(entries)).unwrap();
        assert_eq!(from_wire(Some(&wire)), expected);
        assert_eq!(
            from_wire(to_wire(&ForwardedHeaders(headers)).as_ref()),
            expected
        );

        // A name alone can exhaust the budget, even with one empty value.
        let name = "x".repeat(MAX_FORWARDED_HEADER_BYTES);
        let mut headers = HeaderMap::new();
        headers.insert(HeaderName::from_str(&name).unwrap(), "".parse().unwrap());
        assert!(to_wire(&ForwardedHeaders(headers)).is_none());
        let wire =
            crate::utils::json_to_prost_value(&serde_json::json!([{"name": name, "value": ""}]))
                .unwrap();
        assert!(from_wire(Some(&wire)).0.is_empty());
    }

    #[test]
    fn malformed_diagnostics_bound_examples_and_report_known_value_sizes() {
        let writer = Writer::default();
        let subscriber = tracing_subscriber::fmt()
            .without_time()
            .with_ansi(false)
            .with_writer(writer.clone())
            .finish();
        let secret = "never-log-this-value";
        let mut entries = vec![serde_json::json!({"name": 42, "value": secret})];
        entries.push(serde_json::json!(false));
        let long_name = "x".repeat(200);
        for _ in 0..1000 {
            entries.push(serde_json::json!({"name": long_name, "value": "v".repeat(1025)}));
        }
        let wire = crate::utils::json_to_prost_value(&serde_json::json!(entries)).unwrap();
        let dispatch = crate::test_fixtures::tracing_capture::dispatch(subscriber);
        tracing::dispatcher::with_default(&dispatch, || {
            assert!(from_wire(Some(&wire)).0.is_empty());
        });
        let logs = String::from_utf8(writer.0.lock().unwrap().clone()).unwrap();
        assert_eq!(logs.lines().count(), 1);
        assert!(logs.contains("omitted_count=1002"), "{logs}");
        assert!(logs.contains(&format!("{} bytes", secret.len())), "{logs}");
        assert!(logs.contains("size unavailable"));
        assert_eq!(logs.matches("more than 1024 bytes").count(), 6);
        assert!(!logs.contains(secret));
        assert!(!logs.contains(&long_name));
        assert!(logs.len() < 1500, "diagnostics were {} bytes", logs.len());
    }

    #[tokio::test]
    async fn an_entirely_omitted_set_is_cached_only_within_its_request() {
        use tracing::instrument::WithSubscriber as _;
        let writer = Writer::default();
        let subscriber = tracing_subscriber::fmt()
            .without_time()
            .with_ansi(false)
            .with_writer(writer.clone())
            .finish();
        async {
            for _ in 0..2 {
                let mut headers = HeaderMap::new();
                headers.insert("authorization", "s".repeat(1500).parse().unwrap());
                scope_request(
                    ForwardedHeaders(headers),
                    "authorization".parse().unwrap(),
                    async {
                        for _ in 0..3 {
                            assert!(worker_wire_headers().is_none());
                        }
                    },
                )
                .await;
            }
            let mut headers = HeaderMap::new();
            headers.insert("x-id", "next-request".parse().unwrap());
            scope_request(ForwardedHeaders(headers), "x-id".parse().unwrap(), async {
                assert_eq!(
                    from_wire(worker_wire_headers().as_ref()).0["x-id"],
                    "next-request"
                );
            })
            .await;
            assert!(worker_wire_headers().is_none());
        }
        .with_subscriber(crate::test_fixtures::tracing_capture::dispatch(subscriber))
        .await;
        let logs = String::from_utf8(writer.0.lock().unwrap().clone()).unwrap();
        assert_eq!(logs.lines().count(), 2, "one warning per request: {logs}");
    }

    #[test]
    fn wire_bounds_round_trip_and_secret_safe_diagnostics() {
        let writer = Writer::default();
        let subscriber = tracing_subscriber::fmt()
            .without_time()
            .with_ansi(false)
            .with_writer(writer.clone())
            .finish();
        let dispatch = crate::test_fixtures::tracing_capture::dispatch(subscriber);
        tracing::dispatcher::with_default(&dispatch, || {
            let mut headers = HeaderMap::new();
            for value in ["first", "second"] {
                headers.append("x-id", value.parse().unwrap());
            }
            let expected = ForwardedHeaders(headers.clone());
            assert_eq!(from_wire(to_wire(&expected).as_ref()), expected);
            assert!(to_wire(&ForwardedHeaders::default()).is_none());
            let secret =
                "sensitive-publish-".to_string() + &"s".repeat(1500 - "sensitive-publish-".len());
            headers.insert("authorization", secret.parse().unwrap());
            headers.insert(
                "x-opaque",
                tonic::codegen::http::HeaderValue::from_bytes(&[0xff]).unwrap(),
            );
            let bounded = to_wire(&ForwardedHeaders(headers)).unwrap();
            assert_eq!(from_wire(Some(&bounded)), expected);
            let raw = serde_json::json!({"forwarded_headers":[{"name":"authorization","value":"sensitive-parse-".to_string() + &"s".repeat(2000 - "sensitive-parse-".len())}, {"name":"connection","value":"never-echo-this"}, {"name":"x-id","value":"ok"}]});
            let prost_types::value::Kind::StructValue(wire) =
                crate::utils::json_to_prost_value(&raw)
                    .unwrap()
                    .kind
                    .unwrap()
            else {
                panic!("object");
            };
            let parsed = from_wire(wire.fields.get("forwarded_headers"));
            assert_eq!(parsed.0.get("x-id").unwrap(), "ok");
            assert_eq!(parsed.0.len(), 1);
            let malformed = prost_types::Value {
                kind: Some(prost_types::value::Kind::StringValue("ignore-me".into())),
            };
            assert!(from_wire(Some(&malformed)).0.is_empty());
            let mut many = HeaderMap::new();
            for _ in 0..17 {
                many.append("x-id", "value".parse().unwrap());
            }
            assert_eq!(
                from_wire(to_wire(&ForwardedHeaders(many)).as_ref()).0.len(),
                16
            );
        });
        let logs = String::from_utf8(writer.0.lock().unwrap().clone()).unwrap();
        assert!(
            logs.contains("authorization") && logs.contains("bytes") && logs.contains("connection")
        );
        assert_eq!(logs.lines().count(), 4);
        assert!(logs.contains("1500 bytes") && logs.contains("2000 bytes"));
        for secret in [
            "sensitive-publish-",
            "sensitive-parse-",
            "never-echo-this",
            "ignore-me",
        ] {
            assert!(!logs.contains(secret), "{logs}");
        }
    }
}

pub async fn scope_request<F: Future>(
    headers: ForwardedHeaders,
    worker_names: HeaderNames,
    future: F,
) -> F::Output {
    WORKER_NAMES
        .scope(
            worker_names,
            WORKER_WIRE.scope(OnceLock::new(), scope(headers, future)),
        )
        .await
}

/// Encode only when generation is published, once for the whole request's
/// fan-out. Cache an empty result as well, so entirely omitted sets warn once.
pub(crate) fn worker_wire_headers() -> Option<prost_types::Value> {
    WORKER_WIRE
        .try_with(|wire| {
            wire.get_or_init(|| {
                let names = WORKER_NAMES.try_with(Clone::clone).unwrap_or_default();
                to_wire(&ForwardedHeaders::select(&current().0, &names))
            })
            .clone()
        })
        .unwrap_or_default()
}
