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

//! Bound outbound metadata after authentication and tracing have decorated it.
use super::{header_list_bytes, ForwardedMetadata, Omissions};
use std::task::{Context, Poll};
use tonic::codegen::{http, BoxFuture, Service};
use tonic::Status;

/// Notifications enforces an 8 KiB soft limit on the entire header list.
pub const MAX_OUTBOUND_METADATA_BYTES: usize = 8 * 1024;

// Channel adds the origin and its default user-agent after this layer; Hyper
// can also add content-length. Production builders validate the origin below
// and use no custom origin/user-agent. 1024 covers a 512-byte authority, scheme,
// default UA (including its appended separator), a u64 content-length and each
// field's 32-byte HTTP/2 overhead. Method/path and existing headers are counted
// separately, including already-base64-encoded binary metadata.
pub(super) const TRANSPORT_RESERVE_BYTES: usize = 1024;

/// Keep Channel's later origin fields within the reserved transport budget.
pub fn validate_origin(uri: &http::Uri) -> Result<(), String> {
    if !matches!(uri.scheme_str(), Some("http" | "https"))
        || uri
            .authority()
            .is_none_or(|authority| authority.as_str().len() > 512)
    {
        return Err(
            "Outbound RPC origin requires http/https and an authority of at most 512 bytes".into(),
        );
    }
    Ok(())
}

/// Must sit immediately above Channel, inside the trace and auth layers.
#[derive(Clone, Debug)]
pub struct BudgetService<S> {
    inner: S,
}

impl<S> BudgetService<S> {
    pub fn new(inner: S) -> Self {
        Self { inner }
    }
}

fn enforce<B>(request: &mut http::Request<B>) -> Result<(), Status> {
    let provenance = request
        .extensions_mut()
        .remove::<ForwardedMetadata>()
        .unwrap_or_default();
    let mut names: Vec<_> = provenance.0.keys().cloned().collect();
    names.sort_unstable_by(|a, b| a.as_str().cmp(b.as_str()));
    let mut injected_trace = http::HeaderMap::new();
    if names
        .iter()
        .any(|name| matches!(name.as_str(), "traceparent" | "tracestate"))
    {
        // The trace service enters its client span around inner.call(). Use
        // its exact injector to distinguish owned replacements (even identical
        // bytes) from caller fields it did not inject, such as absent tracestate
        // or tracing disabled. A name alone does not establish ownership.
        otel_tools::context::propagate::inject(&tracing::Span::current(), &mut injected_trace);
    }
    let mut candidates = Vec::new();
    for name in names {
        // All guarded production paths authenticate. A service credential can
        // replace a forwarded value with identical bytes, too.
        if name == "authorization"
            || (injected_trace.contains_key(&name)
                && request
                    .headers()
                    .get_all(&name)
                    .iter()
                    .eq(injected_trace.get_all(&name).iter()))
        {
            continue;
        }
        if request
            .headers()
            .get_all(&name)
            .iter()
            .eq(provenance.0.get_all(&name).iter())
        {
            let values: Vec<_> = request.headers().get_all(&name).iter().cloned().collect();
            request.headers_mut().remove(&name);
            candidates.push((name, values));
        }
    }
    let mut bytes = TRANSPORT_RESERVE_BYTES
        + ":method".len()
        + request.method().as_str().len()
        + 32
        + ":path".len()
        + request
            .uri()
            .path_and_query()
            .map_or(1, |path| path.as_str().len())
        + 32;
    for (name, value) in request.headers() {
        bytes = bytes.saturating_add(header_list_bytes(name, value.as_bytes()));
    }
    if bytes > MAX_OUTBOUND_METADATA_BYTES {
        return Err(Status::resource_exhausted(
            "Outbound service-owned metadata exceeds the 8192-byte RPC budget",
        ));
    }
    let mut omitted = Omissions::default();
    for (name, values) in candidates {
        for value in values {
            let cost = header_list_bytes(&name, value.as_bytes());
            if cost > MAX_OUTBOUND_METADATA_BYTES - bytes {
                omitted.record(
                    name.as_str(),
                    "outbound RPC metadata budget",
                    Some(value.as_bytes().len()),
                );
            } else {
                bytes += cost;
                request.headers_mut().append(name.clone(), value);
            }
        }
    }
    if omitted.total > 0 {
        tracing::warn!(omitted_count = omitted.total, omitted = ?omitted.reasons,
            "Omitting forwarded headers from outbound RPC");
    }
    Ok(())
}

impl<S, B, R> Service<http::Request<B>> for BudgetService<S>
where
    S: Service<http::Request<B>, Response = http::Response<R>>,
    S::Future: Send + 'static,
    R: Default,
{
    type Response = S::Response;
    type Error = S::Error;
    type Future = BoxFuture<Self::Response, Self::Error>;

    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.inner.poll_ready(cx)
    }

    fn call(&mut self, mut request: http::Request<B>) -> Self::Future {
        if let Err(status) = enforce(&mut request) {
            // Keep Channel's transport error type for the trace middleware.
            // A trailers-only gRPC response exposes the local status to both
            // tracing and the generated client without dispatching any RPC.
            return Box::pin(async move { Ok(status.into_http()) });
        }
        let future = self.inner.call(request);
        Box::pin(future)
    }
}

#[cfg(test)]
mod tests;
