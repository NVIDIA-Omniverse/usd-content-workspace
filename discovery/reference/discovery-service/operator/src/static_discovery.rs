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

use crate::client::{capabilities, rest_capabilities};
use crate::state::{CapabilitySource, ServiceInfo, SharedState};
use std::collections::HashMap;
use std::time::Duration;

pub struct StaticEndpoint {
    pub name: String,
    pub grpc_url: Option<String>,
    pub rest_url: Option<String>,
}

impl StaticEndpoint {
    /// Parse `NAME=GRPC_URL`, `NAME=GRPC_URL#REST_URL`, or `NAME=#REST_URL`.
    pub fn parse(s: &str) -> Result<Self, String> {
        let (name, value) = s.split_once('=').ok_or_else(|| {
            format!("expected NAME=GRPC_URL, NAME=GRPC_URL#REST_URL or NAME=#REST_URL, got: {s}")
        })?;
        let (grpc_url, rest_url) = value.split_once('#').unwrap_or((value, ""));
        let non_empty = |url: &str| (!url.is_empty()).then(|| url.to_string());
        let (grpc_url, rest_url) = (non_empty(grpc_url), non_empty(rest_url));
        if grpc_url.is_none() && rest_url.is_none() {
            return Err(format!(
                "a gRPC or REST URL is required in static endpoint: {s}"
            ));
        }
        // A REST-only endpoint is queried directly, and the REST client speaks plain http only.
        if let (None, Some(rest_url)) = (&grpc_url, &rest_url) {
            if !is_usable_rest_url(rest_url) {
                return Err(format!(
                    "a REST-only static endpoint must use an http://HOST[:PORT] URL: {s}"
                ));
            }
        }
        Ok(Self {
            name: name.to_string(),
            grpc_url,
            rest_url,
        })
    }
}

/// Whether `url` is one the REST client can connect to: an `http` URL with a
/// host and, if a port is given, a valid one.
fn is_usable_rest_url(url: &str) -> bool {
    url.parse::<http::Uri>().is_ok_and(|uri| {
        uri.scheme_str() == Some("http")
            && uri.authority().is_some_and(|authority| {
                // A port that is not a valid u16 parses without error, so a
                // port is accepted only when it converts; otherwise the
                // authority must end at the host.
                !authority.host().is_empty()
                    && (authority.port_u16().is_some()
                        || authority.as_str().ends_with(authority.host()))
            })
    })
}

pub async fn run_static_discovery(
    endpoints: Vec<StaticEndpoint>,
    interval_secs: u64,
    internal_state: SharedState,
    external_state: SharedState,
) {
    reconcile(&endpoints, &internal_state, &external_state).await;

    let mut interval = tokio::time::interval(Duration::from_secs(interval_secs));
    loop {
        interval.tick().await;
        reconcile(&endpoints, &internal_state, &external_state).await;
    }
}

async fn reconcile(
    endpoints: &[StaticEndpoint],
    internal_state: &SharedState,
    external_state: &SharedState,
) {
    let mut new_state: HashMap<String, ServiceInfo> = HashMap::new();

    for ep in endpoints {
        // Prefer the gRPC Capabilities API; REST-only endpoints use the REST one.
        let (source, url, result) = match (&ep.grpc_url, &ep.rest_url) {
            (Some(grpc_url), _) => (
                CapabilitySource::Grpc,
                grpc_url,
                capabilities::query_capabilities(grpc_url).await,
            ),
            (None, Some(rest_url)) => (
                CapabilitySource::OpenApi,
                rest_url,
                rest_capabilities::query_rest_capabilities(rest_url).await,
            ),
            (None, None) => continue,
        };
        match result {
            Ok(caps) => {
                let info = ServiceInfo::from_capabilities(
                    ep.name.clone(),
                    ep.rest_url.clone(),
                    ep.grpc_url.clone(),
                    caps,
                )
                .with_capability_source(source);
                new_state.insert(ep.name.clone(), info);
            }
            Err(e) => {
                tracing::warn!(endpoint = %url, error = %e, "failed to query static endpoint");
                let prev = internal_state.read().await;
                if let Some(existing) = prev.get(&ep.name) {
                    new_state.insert(ep.name.clone(), existing.clone());
                }
            }
        }
    }

    let mut state = internal_state.write().await;
    *state = new_state.clone();
    drop(state);

    let mut state = external_state.write().await;
    *state = new_state;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_grpc_url_only() {
        let ep = StaticEndpoint::parse("mock=http://localhost:4770").expect("parse");
        assert_eq!(ep.name, "mock");
        assert_eq!(ep.grpc_url.as_deref(), Some("http://localhost:4770"));
        assert_eq!(ep.rest_url, None);
    }

    #[test]
    fn parse_grpc_and_rest_urls() {
        let ep = StaticEndpoint::parse("mock=http://localhost:4770#http://localhost:8080")
            .expect("parse");
        assert_eq!(ep.name, "mock");
        assert_eq!(ep.grpc_url.as_deref(), Some("http://localhost:4770"));
        assert_eq!(ep.rest_url.as_deref(), Some("http://localhost:8080"));
    }

    #[test]
    fn parse_rest_url_only() {
        let ep = StaticEndpoint::parse("mock=#http://localhost:8080").expect("parse");
        assert_eq!(ep.grpc_url, None);
        assert_eq!(ep.rest_url.as_deref(), Some("http://localhost:8080"));
    }

    #[test]
    fn parse_rejects_missing_urls() {
        assert!(StaticEndpoint::parse("mock=").is_err());
        assert!(StaticEndpoint::parse("mock=#").is_err());
    }

    #[test]
    fn parse_rejects_https_rest_only_url() {
        assert!(StaticEndpoint::parse("svc=#https://rest.example").is_err());
        assert!(StaticEndpoint::parse("svc=#HTTP://rest.example:8080").is_ok());
        assert!(StaticEndpoint::parse("svc=#http://[::1]:8080/prefix").is_ok());
        assert!(StaticEndpoint::parse("svc=#http://").is_err());
        assert!(StaticEndpoint::parse("svc=#http:// rest").is_err());
        assert!(StaticEndpoint::parse("svc=#http://rest.example:99999").is_err());
        assert!(StaticEndpoint::parse("svc=http://grpc:50051#https://rest.example").is_ok());
    }
}
