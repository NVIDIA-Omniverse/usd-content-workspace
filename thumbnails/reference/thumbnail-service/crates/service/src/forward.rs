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

//! Capture headers before protocol decoding, then scope all downstream calls.
use axum::{
    extract::{Request, State},
    middleware::Next,
    response::Response,
};
use std::{
    future::Future,
    pin::Pin,
    task::{Context, Poll},
};
use thumbnail_common::forward::{self, ForwardArgs, ForwardedHeaders};
use tower::{Layer, Service};

pub async fn rest(State(config): State<ForwardArgs>, request: Request, next: Next) -> Response {
    let headers = ForwardedHeaders::select(request.headers(), &config.forward_headers);
    forward::scope_request(headers, config.forward_headers_to_worker, next.run(request)).await
}
#[derive(Clone)]
pub struct ForwardLayer(pub ForwardArgs);
impl<S> Layer<S> for ForwardLayer {
    type Service = ForwardService<S>;
    fn layer(&self, inner: S) -> Self::Service {
        ForwardService {
            inner,
            names: self.0.clone(),
        }
    }
}
#[derive(Clone)]
pub struct ForwardService<S> {
    inner: S,
    names: ForwardArgs,
}
impl<S, B> Service<axum::http::Request<B>> for ForwardService<S>
where
    S: Service<axum::http::Request<B>>,
    S::Future: Send + 'static,
{
    type Response = S::Response;
    type Error = S::Error;
    type Future = Pin<Box<dyn Future<Output = Result<S::Response, S::Error>> + Send>>;
    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.inner.poll_ready(cx)
    }
    fn call(&mut self, request: axum::http::Request<B>) -> Self::Future {
        let headers = ForwardedHeaders::select(request.headers(), &self.names.forward_headers);
        // The request task owns the selected headers until its handler completes.
        let future = self.inner.call(request);
        Box::pin(forward::scope_request(
            headers,
            self.names.forward_headers_to_worker.clone(),
            future,
        ))
    }
}

#[cfg(test)]
mod tests;
