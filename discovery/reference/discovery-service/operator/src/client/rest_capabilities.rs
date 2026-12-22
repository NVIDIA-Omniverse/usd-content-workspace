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

//! Client for the Capabilities REST API v1beta (`GET /v1beta/services`).

use crate::proto;
use crate::state::CapabilityEntry;
use http::Uri;
use http_body_util::{BodyExt, Empty, Limited};
use hyper::body::Bytes;
use serde::de::{Deserializer, Error as _, SeqAccess, Visitor};
use serde::Deserialize;
use std::fmt;
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncWrite};
use tokio::net::TcpStream;

type BoxError = Box<dyn std::error::Error + Send + Sync>;

const LIST_SERVICES_PATH: &str = "/v1beta/services";
const CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
const REQUEST_TIMEOUT: Duration = Duration::from_secs(10);
/// Upper bound on the response body, guarding against a misbehaving target.
const MAX_RESPONSE_BYTES: usize = 4 * 1024 * 1024;
/// Upper bound on the number of services in one response, enforced while
/// deserializing so an oversized list is rejected before it is built.
const MAX_SERVICES: usize = 10_000;

#[derive(Deserialize, Default)]
#[serde(default)]
struct ListServicesResponse {
    #[serde(deserialize_with = "bounded_services")]
    services: Vec<ServiceEntry>,
}

fn bounded_services<'de, D: Deserializer<'de>>(
    deserializer: D,
) -> Result<Vec<ServiceEntry>, D::Error> {
    struct Bounded;

    impl<'de> Visitor<'de> for Bounded {
        type Value = Vec<ServiceEntry>;

        fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
            write!(f, "a list of at most {MAX_SERVICES} services")
        }

        fn visit_seq<A: SeqAccess<'de>>(self, mut seq: A) -> Result<Self::Value, A::Error> {
            let mut services = Vec::new();
            while let Some(service) = seq.next_element()? {
                if services.len() == MAX_SERVICES {
                    return Err(A::Error::custom(format!(
                        "response lists more than the limit of {MAX_SERVICES} services"
                    )));
                }
                services.push(service);
            }
            Ok(services)
        }
    }

    deserializer.deserialize_seq(Bounded)
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct ServiceEntry {
    service_name: String,
    grpc: Vec<GrpcService>,
    rest: Vec<RestService>,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct GrpcService {
    endpoints: Vec<GrpcEndpoint>,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct GrpcEndpoint {
    service: String,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct RestService {
    endpoints: Vec<RestEndpoint>,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct RestEndpoint {
    name: String,
    versions: Vec<RestVersion>,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct RestVersion {
    version: String,
    detail: Option<RestVersionDetail>,
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct RestVersionDetail {
    path: String,
}

/// The REST and gRPC representations differ only in field names (see the
/// catalog spec's field mapping), so REST entries are converted to the proto
/// type and share `CapabilityEntry::from_proto` with the gRPC client.
impl From<ServiceEntry> for proto::ServiceEntry {
    fn from(entry: ServiceEntry) -> Self {
        Self {
            service_name: entry.service_name,
            grpc_services: entry
                .grpc
                .into_iter()
                .map(|block| proto::GrpcService {
                    endpoints: block
                        .endpoints
                        .into_iter()
                        .map(|endpoint| proto::GrpcEndpoint {
                            service_name: endpoint.service,
                        })
                        .collect(),
                })
                .collect(),
            rest_services: entry
                .rest
                .into_iter()
                .map(|block| proto::RestService {
                    endpoints: block
                        .endpoints
                        .into_iter()
                        .map(|endpoint| proto::RestEndpoint {
                            name: endpoint.name,
                            versions: endpoint
                                .versions
                                .into_iter()
                                .map(|version| proto::RestVersion {
                                    version: version.version,
                                    url_detail: version.detail.map(|detail| {
                                        proto::RestVersionDetail { path: detail.path }
                                    }),
                                })
                                .collect(),
                        })
                        .collect(),
                })
                .collect(),
        }
    }
}

fn parse_response(body: &[u8]) -> Result<Vec<CapabilityEntry>, BoxError> {
    // serde would also accept a JSON array for a struct; the contract requires an object.
    if body.trim_ascii_start().first() != Some(&b'{') {
        return Err("response body is not a JSON object".into());
    }
    let response: ListServicesResponse = serde_json::from_slice(body)?;
    let mut entries: Vec<CapabilityEntry> = response
        .services
        .into_iter()
        .map(|entry| CapabilityEntry::from_proto(entry.into()))
        .collect();
    entries.sort_by(|a, b| a.service_name.cmp(&b.service_name));
    Ok(entries)
}

/// Joins the list path onto any path prefix the base URL carries.
fn list_services_path(base: &Uri) -> String {
    format!("{}{LIST_SERVICES_PATH}", base.path().trim_end_matches('/'))
}

/// Sends one `GET` over an established connection and parses the response.
async fn get_from_stream(
    stream: impl AsyncRead + AsyncWrite + Send + Unpin + 'static,
    host: &str,
    path: &str,
    label: &str,
) -> Result<Vec<CapabilityEntry>, BoxError> {
    let io = hyper_util::rt::TokioIo::new(stream);
    let (mut sender, conn) = hyper::client::conn::http1::handshake(io)
        .await
        .map_err(|e| format!("HTTP handshake with {label}: {e}"))?;
    let conn = tokio::spawn(conn);

    let result = async {
        let request = http::Request::get(path)
            .header(http::header::HOST, host)
            .header(http::header::ACCEPT, "application/json")
            .body(Empty::<Bytes>::new())?;
        let response = sender
            .send_request(request)
            .await
            .map_err(|e| format!("GET {path} on {label}: {e}"))?;
        let status = response.status();
        if status != http::StatusCode::OK {
            return Err(
                format!("GET {path} on {label}: expected HTTP 200, received {status}").into(),
            );
        }
        let body = Limited::new(response.into_body(), MAX_RESPONSE_BYTES)
            .collect()
            .await
            .map_err(|e| format!("read GET {path} response from {label}: {e}"))?
            .to_bytes();
        parse_response(&body)
            .map_err(|e| format!("parse GET {path} response from {label}: {e}").into())
    };
    let result = tokio::time::timeout(REQUEST_TIMEOUT, result)
        .await
        .map_err(|_| format!("GET {path} on {label} timed out"))?;

    conn.abort();
    result
}

/// Queries `GET /v1beta/services` at `base_url`, an `http://` URL whose path,
/// if any, is a prefix for the list operation.
pub async fn query_rest_capabilities(base_url: &str) -> Result<Vec<CapabilityEntry>, BoxError> {
    let base: Uri = base_url.parse()?;
    if base.scheme_str() != Some("http") {
        return Err(format!("REST Capabilities URL {base_url} must use http").into());
    }
    let authority = base
        .authority()
        .ok_or_else(|| format!("REST Capabilities URL {base_url} has no host"))?;
    // An IPv6 literal keeps its brackets in the authority; the resolver needs it without them.
    let host = authority.host();
    let host = host
        .strip_prefix('[')
        .and_then(|h| h.strip_suffix(']'))
        .unwrap_or(host);
    let addr = (host, authority.port_u16().unwrap_or(80));

    let stream = tokio::time::timeout(CONNECT_TIMEOUT, TcpStream::connect(addr))
        .await
        .map_err(|_| format!("connect to {base_url} timed out"))?
        .map_err(|e| format!("connect to {base_url}: {e}"))?;

    get_from_stream(
        stream,
        authority.as_str(),
        &list_services_path(&base),
        base_url,
    )
    .await
}

/// Queries `GET /v1beta/services` over an established stream, such as a kubectl
/// port-forward.
pub async fn query_rest_capabilities_via_stream(
    stream: impl AsyncRead + AsyncWrite + Send + Unpin + 'static,
    label: &str,
) -> Result<Vec<CapabilityEntry>, BoxError> {
    get_from_stream(stream, "localhost", LIST_SERVICES_PATH, label).await
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::state::{GrpcEndpointEntry, RestEndpointEntry, RestVersionEntry};
    use axum::http::StatusCode;
    use axum::routing::get;
    use axum::Router;

    async fn serve(router: Router) -> String {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
        format!("http://{addr}")
    }

    const SAMPLE: &str = r#"{
        "services": [
            {
                "service_name": "fileobject",
                "grpc": [{"endpoints": [{"service": "nvidia.omniverse.storage.fileobject.v1.FileObjectService"}]}],
                "rest": [{"endpoints": [{
                    "name": "fileobject",
                    "versions": [
                        {"version": "v1", "detail": {"path": "/api/v1/fileobject"}},
                        {"version": "v1alpha"}
                    ]
                }]}]
            },
            {
                "service_name": "filefolder",
                "rest": [{"endpoints": [{"versions": [{"version": "v1"}, {"version": ""}]}]}]
            }
        ]
    }"#;

    #[test]
    fn parse_maps_rest_field_names() {
        let entries = parse_response(SAMPLE.as_bytes()).unwrap();

        assert_eq!(
            entries,
            vec![
                CapabilityEntry {
                    service_name: "filefolder".to_string(),
                    grpc: vec![],
                    rest: vec![RestEndpointEntry {
                        name: "filefolder".to_string(),
                        versions: vec![RestVersionEntry {
                            version: "v1".to_string(),
                            path: None,
                        }],
                    }],
                },
                CapabilityEntry {
                    service_name: "fileobject".to_string(),
                    grpc: vec![GrpcEndpointEntry {
                        service: "nvidia.omniverse.storage.fileobject.v1.FileObjectService"
                            .to_string(),
                    }],
                    rest: vec![RestEndpointEntry {
                        name: "fileobject".to_string(),
                        versions: vec![
                            RestVersionEntry {
                                version: "v1".to_string(),
                                path: Some("/api/v1/fileobject".to_string()),
                            },
                            RestVersionEntry {
                                version: "v1alpha".to_string(),
                                path: None,
                            },
                        ],
                    }],
                },
            ]
        );
    }

    #[test]
    fn parse_accepts_an_empty_object() {
        assert!(parse_response(b"{}").unwrap().is_empty());
    }

    #[test]
    fn parse_rejects_non_json() {
        assert!(parse_response(b"<html>").is_err());
    }

    #[test]
    fn list_path_keeps_base_path_prefix() {
        let with_prefix: Uri = "http://host:8080/storage/".parse().unwrap();
        let without: Uri = "http://host:8080".parse().unwrap();
        assert_eq!(list_services_path(&with_prefix), "/storage/v1beta/services");
        assert_eq!(list_services_path(&without), "/v1beta/services");
    }

    #[tokio::test]
    async fn queries_a_live_server() {
        let base = serve(Router::new().route("/v1beta/services", get(|| async { SAMPLE }))).await;

        let entries = query_rest_capabilities(&base).await.unwrap();

        assert_eq!(entries.len(), 2);
        assert_eq!(entries[1].service_name, "fileobject");
    }

    #[tokio::test]
    async fn non_200_fails_the_query() {
        let base = serve(Router::new().route(
            "/v1beta/services",
            get(|| async { (StatusCode::NOT_FOUND, "missing") }),
        ))
        .await;

        let error = query_rest_capabilities(&base).await.unwrap_err();

        assert!(error.to_string().contains("404"), "{error}");
    }

    #[tokio::test]
    async fn https_is_rejected() {
        let error = query_rest_capabilities("https://example.test")
            .await
            .unwrap_err();
        assert!(error.to_string().contains("must use http"), "{error}");
    }

    #[test]
    fn parse_rejects_a_top_level_array() {
        assert!(parse_response(b"[]").is_err());
    }

    #[test]
    fn parse_rejects_too_many_services() {
        let services = vec![r#"{"service_name":"s"}"#; MAX_SERVICES + 1].join(",");
        let body = format!(r#"{{"services":[{services}]}}"#);
        let error = parse_response(body.as_bytes()).unwrap_err();
        assert!(error.to_string().contains("more than the limit"), "{error}");
    }

    #[test]
    fn parse_accepts_exactly_the_service_limit() {
        let services = vec![r#"{"service_name":"s"}"#; MAX_SERVICES].join(",");
        let body = format!(r#"{{"services":[{services}]}}"#);
        assert_eq!(parse_response(body.as_bytes()).unwrap().len(), MAX_SERVICES);
    }

    #[test]
    fn parse_accepts_leading_whitespace() {
        assert!(parse_response(b" \n {}").unwrap().is_empty());
    }

    #[tokio::test]
    async fn oversized_body_fails_the_query() {
        let base = serve(Router::new().route(
            "/v1beta/services",
            get(|| async { " ".repeat(MAX_RESPONSE_BYTES + 1) }),
        ))
        .await;

        let error = query_rest_capabilities(&base).await.unwrap_err();

        assert!(error.to_string().contains("read GET"), "{error}");
    }

    #[tokio::test]
    async fn queries_an_ipv6_literal() {
        let listener = tokio::net::TcpListener::bind("[::1]:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let router = Router::new().route("/v1beta/services", get(|| async { SAMPLE }));
        tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });

        let entries = query_rest_capabilities(&format!("http://[::1]:{port}"))
            .await
            .unwrap();

        assert_eq!(entries.len(), 2);
    }

    #[tokio::test]
    async fn queries_over_an_established_stream() {
        let base = serve(Router::new().route("/v1beta/services", get(|| async { SAMPLE }))).await;
        let stream = TcpStream::connect(base.trim_start_matches("http://"))
            .await
            .unwrap();

        let entries = query_rest_capabilities_via_stream(stream, "port-forward")
            .await
            .unwrap();

        assert_eq!(entries.len(), 2);
    }

    #[tokio::test(start_paused = true)]
    async fn an_unresponsive_target_times_out() {
        // The peer end stays open but never answers.
        let (stream, _peer) = tokio::io::duplex(1024);

        // The outer timeout makes the test fail, not hang, if the request timeout is removed.
        let error = tokio::time::timeout(
            REQUEST_TIMEOUT * 2,
            query_rest_capabilities_via_stream(stream, "silent"),
        )
        .await
        .expect("the request timeout did not fire")
        .unwrap_err();

        assert!(error.to_string().contains("timed out"), "{error}");
    }
}
