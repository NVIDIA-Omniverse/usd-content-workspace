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

use std::convert::Infallible;

use axum::{
    body::{Body, Bytes},
    extract::{
        rejection::{JsonRejection, MissingJsonContentType},
        DefaultBodyLimit, FromRequest, Request,
    },
    http::Error as HttpError,
    http::{header::CONTENT_TYPE, request::Parts, response::Builder, HeaderName, HeaderValue, StatusCode},
    response::Response,
    Json, RequestExt,
};
use serde::{de::DeserializeOwned, Serialize};
use tracing::error;

/// The parts of a request without its body.
pub struct RequestParts(pub Parts);

impl<S: Send + Sync> FromRequest<S> for RequestParts {
    type Rejection = Infallible;

    async fn from_request(request: Request, _: &S) -> Result<Self, Self::Rejection> {
        let (parts, _) = request.into_parts();

        Ok(Self(parts))
    }
}

/// The parts of a request and its deserialized JSON body.
#[derive(Debug)]
pub struct JsonRequest<T> {
    pub parts: Parts,
    pub body: T,
}

impl<T: DeserializeOwned, S: Send + Sync> FromRequest<S> for JsonRequest<T> {
    type Rejection = JsonRejection;

    async fn from_request(request: Request, state: &S) -> Result<Self, Self::Rejection> {
        let is_json_content_type = request
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .and_then(|value| value.parse::<mime::Mime>().ok())
            .is_some_and(|mime| {
                mime.type_() == mime::APPLICATION && (mime.subtype() == mime::JSON || mime.suffix() == Some(mime::JSON))
            });
        if !is_json_content_type {
            return Err(MissingJsonContentType::default().into());
        }

        let (parts, body) = request.with_limited_body().into_parts();
        let mut request = Request::new(body);

        // The original request's body limit is already applied.
        DefaultBodyLimit::disable().apply(&mut request);
        let bytes = Bytes::from_request(request, state).await?;
        let Json(body) = Json::<T>::from_bytes(&bytes)?;

        Ok(Self { parts, body })
    }
}

/// A response builder.
pub struct ResponseBuilder(Builder);

impl Default for ResponseBuilder {
    fn default() -> Self {
        Self::new()
    }
}

impl ResponseBuilder {
    /// Create a response builder.
    pub fn new() -> Self {
        Self(Builder::new())
    }

    /// Set the response status.
    pub fn status(self, status: impl Into<StatusCode>) -> Self {
        Self(self.0.status(status))
    }

    /// Add a response header.
    pub fn header<K, V>(self, key: K, value: V) -> Self
    where
        K: TryInto<HeaderName>,
        <K as TryInto<HeaderName>>::Error: Into<HttpError>,
        V: TryInto<HeaderValue>,
        <V as TryInto<HeaderValue>>::Error: Into<HttpError>,
    {
        Self(self.0.header(key, value))
    }

    /// Create a response with an arbitrary response body.
    pub fn body(self, body: impl Into<Body>) -> Result<Response, StatusCode> {
        self.0
            .body(body.into())
            .inspect_err(|error| error!(?error, "failed to build a response"))
            .map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)
    }

    /// Create an empty response.
    pub fn empty(self) -> Result<Response, StatusCode> {
        self.body(Body::empty())
    }

    /// Create a JSON response.
    pub fn json(self, response: &impl Serialize) -> Result<Response, StatusCode> {
        self.header(CONTENT_TYPE, "application/json").body(Body::from(
            serde_json::to_vec(&response)
                .inspect_err(|error| error!(?error, "failed to serialize a response"))
                .map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?,
        ))
    }
}

#[cfg(test)]
mod tests {
    use assert_matches::assert_matches;
    use axum::{
        body::Body,
        extract::{rejection::JsonRejection, DefaultBodyLimit, FromRequest},
        http::header::CONTENT_TYPE,
    };
    use rstest::rstest;

    use super::JsonRequest;

    #[rstest]
    #[case::json("application/json")]
    #[case::with_charset("application/json; charset=utf-8")]
    #[tokio::test]
    async fn test_json_request_valid_content_type_and_payload_are_accepted(#[case] content_type: &str) {
        use axum::extract::Request;

        let request = Request::builder()
            .header(CONTENT_TYPE, content_type)
            .body(Body::from(r#"{"value":42}"#))
            .unwrap();

        let extracted = JsonRequest::<serde_json::Value>::from_request(request, &())
            .await
            .unwrap();

        assert_eq!(extracted.body, serde_json::json!({"value": 42}));
    }

    #[rstest]
    #[case::missing(None)]
    #[case::not_json(Some("text/plain"))]
    #[tokio::test]
    async fn test_json_request_missing_or_invalid_content_type_is_rejected(#[case] content_type: Option<&str>) {
        use axum::extract::Request;

        let mut builder = Request::builder();
        if let Some(content_type) = content_type {
            builder = builder.header(CONTENT_TYPE, content_type);
        }

        let request = builder.body(Body::from(r#"{"value":42}"#)).unwrap();
        let error = JsonRequest::<serde_json::Value>::from_request(request, &())
            .await
            .unwrap_err();

        assert_matches!(error, JsonRejection::MissingJsonContentType(_));
    }

    #[tokio::test]
    async fn test_json_request_payload_exceeding_body_limit_is_rejected() {
        use axum::extract::Request;

        let mut request = Request::builder()
            .header(CONTENT_TYPE, "application/json")
            .body(Body::from(r#"{"value":42}"#))
            .unwrap();
        DefaultBodyLimit::max(8).apply(&mut request);

        let error = JsonRequest::<serde_json::Value>::from_request(request, &())
            .await
            .unwrap_err();

        assert_matches!(error, JsonRejection::BytesRejection(_));
    }
}
