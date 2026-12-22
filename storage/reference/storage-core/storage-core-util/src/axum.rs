// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

//! Axum extractors that preserve request headers, extensions, and body.

use std::convert::Infallible;

use ::axum::{
    body::{to_bytes, Body},
    extract::{
        rejection::{JsonRejection, MissingJsonContentType},
        FromRequest, Request,
    },
    response::{IntoResponse, Response},
    Json, RequestExt,
};
use http::{header::CONTENT_TYPE, Extensions, HeaderMap, StatusCode};

/// Consumes an HTTP request, preserving its headers, extensions and raw body.
/// This must be the last extractor in a handler's argument list.
pub struct RequestParts(pub HeaderMap, pub Extensions, pub Body);

impl<S: Send + Sync> FromRequest<S> for RequestParts {
    type Rejection = Infallible;

    async fn from_request(request: Request, _state: &S) -> Result<Self, Self::Rejection> {
        let (parts, body) = request.into_parts();

        Ok(Self(parts.headers, parts.extensions, body))
    }
}

/// Consumes an HTTP request and parses its JSON body while preserving context.
/// This must be the last extractor in a handler's argument list.
pub struct JsonRequestParts<T>(pub HeaderMap, pub Extensions, pub T);

impl<S, T> FromRequest<S> for JsonRequestParts<T>
where
    S: Send + Sync,
    T: serde::de::DeserializeOwned,
{
    type Rejection = JsonRequestPartsRejection;

    async fn from_request(request: Request, _state: &S) -> Result<Self, Self::Rejection> {
        check_json_content_type(request.headers())?;

        // Apply Axum's configured body limit before moving the extensions out.
        let (parts, body) = request.with_limited_body().into_parts();
        let bytes = read_request_body(body).await?;
        let Json(body) = Json::<T>::from_bytes(&bytes).map_err(JsonRequestPartsRejection::InvalidJson)?;

        Ok(Self(parts.headers, parts.extensions, body))
    }
}

/// Errors encountered while extracting JSON and its request context.
#[derive(Debug)]
pub enum JsonRequestPartsRejection {
    MissingJsonContentType,
    BodyTooLarge(axum::Error),
    BodyRead(axum::Error),
    InvalidJson(JsonRejection),
}

impl IntoResponse for JsonRequestPartsRejection {
    fn into_response(self) -> Response {
        match self {
            Self::MissingJsonContentType => MissingJsonContentType::default().into_response(),
            Self::BodyTooLarge(error) => (
                StatusCode::PAYLOAD_TOO_LARGE,
                format!("Failed to buffer the request body: {error}"),
            )
                .into_response(),
            Self::BodyRead(error) => (
                StatusCode::BAD_REQUEST,
                format!("Failed to buffer the request body: {error}"),
            )
                .into_response(),
            Self::InvalidJson(error) => error.into_response(),
        }
    }
}

/// Checks whether the request declares a JSON content type.
pub fn check_json_content_type(headers: &HeaderMap) -> Result<(), JsonRequestPartsRejection> {
    let mime_type = headers
        .get(CONTENT_TYPE)
        .ok_or(JsonRequestPartsRejection::MissingJsonContentType)?
        .to_str()
        .ok()
        .and_then(|value| value.parse::<mime::Mime>().ok())
        .ok_or(JsonRequestPartsRejection::MissingJsonContentType)?;

    if mime_type.type_() == mime::APPLICATION
        && (mime_type.subtype() == mime::JSON || mime_type.suffix() == Some(mime::JSON))
    {
        Ok(())
    } else {
        Err(JsonRequestPartsRejection::MissingJsonContentType)
    }
}

/// Buffers the request body, mapping size limits and read failures to HTTP rejections.
pub async fn read_request_body(body: Body) -> Result<bytes::Bytes, JsonRequestPartsRejection> {
    to_bytes(body, usize::MAX).await.map_err(|error| {
        use std::error::Error;

        let mut source: &(dyn Error + 'static) = &error;
        loop {
            if source.is::<http_body_util::LengthLimitError>() {
                return JsonRequestPartsRejection::BodyTooLarge(error);
            }

            match source.source() {
                Some(next) => source = next,
                None => return JsonRequestPartsRejection::BodyRead(error),
            }
        }
    })
}

#[cfg(test)]
mod tests {
    use std::sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    };

    use ::axum::{
        extract::{DefaultBodyLimit, Path, Query},
        routing::post,
        Router,
    };
    use rstest::rstest;
    use tower::ServiceExt;

    use super::*;

    struct CloneTracked(Arc<AtomicUsize>);

    impl Clone for CloneTracked {
        fn clone(&self) -> Self {
            self.0.fetch_add(1, Ordering::SeqCst);
            Self(Arc::clone(&self.0))
        }
    }

    #[derive(serde::Deserialize)]
    struct QueryParams {
        enabled: bool,
    }

    fn request(body: &'static str) -> (Request, Arc<AtomicUsize>) {
        let clones = Arc::new(AtomicUsize::new(0));
        let mut request = Request::builder()
            .method("POST")
            .uri("/object?enabled=true")
            .header(CONTENT_TYPE, "application/json")
            .header("x-caller", "caller")
            .body(Body::from(body))
            .unwrap();
        request.extensions_mut().insert(CloneTracked(Arc::clone(&clones)));
        (request, clones)
    }

    async fn json_handler(
        Path(path): Path<String>,
        Query(query): Query<QueryParams>,
        JsonRequestParts(headers, extensions, body): JsonRequestParts<String>,
    ) {
        assert_eq!(path, "object");
        assert!(query.enabled);
        assert_eq!(body, "payload");

        let downstream =
            tonic::Request::from_parts(tonic::metadata::MetadataMap::from_headers(headers), extensions, body);

        assert_eq!(downstream.metadata().get("x-caller").unwrap(), "caller");
        assert!(downstream.extensions().get::<CloneTracked>().is_some());
    }

    #[tokio::test]
    async fn raw_metadata_moves_context_and_preserves_body() {
        let (request, clones) = request("raw upload bytes");
        let RequestParts(headers, extensions, body) = RequestParts::from_request(request, &()).await.unwrap();

        let downstream =
            tonic::Request::from_parts(tonic::metadata::MetadataMap::from_headers(headers), extensions, ());

        assert_eq!(downstream.metadata().get("x-caller").unwrap(), "caller");
        assert!(downstream.extensions().get::<CloneTracked>().is_some());
        assert_eq!(to_bytes(body, usize::MAX).await.unwrap(), "raw upload bytes");
        assert_eq!(clones.load(Ordering::SeqCst), 0);
    }

    #[tokio::test]
    async fn json_metadata_moves_context_after_parts_extractors() {
        let (request, clones) = request("\"payload\"");

        let response = Router::new()
            .route("/{path}", post(json_handler))
            .oneshot(request)
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(clones.load(Ordering::SeqCst), 0);
    }

    #[rstest]
    #[case::missing(None)]
    #[case::unexpected(Some("text/plain"))]
    #[tokio::test]
    async fn json_metadata_preserves_content_type_rejection(#[case] content_type: Option<&str>) {
        let (mut request, _) = request("\"payload\"");
        request.headers_mut().remove(CONTENT_TYPE);
        if let Some(content_type) = content_type {
            request
                .headers_mut()
                .insert(CONTENT_TYPE, content_type.parse().unwrap());
        }

        let error = JsonRequestParts::<String>::from_request(request, &())
            .await
            .err()
            .unwrap();
        assert!(matches!(error, JsonRequestPartsRejection::MissingJsonContentType));

        let response = error.into_response();

        assert_eq!(response.status(), StatusCode::UNSUPPORTED_MEDIA_TYPE);
        assert_eq!(
            to_bytes(response.into_body(), usize::MAX).await.unwrap(),
            "Expected request with `Content-Type: application/json`"
        );
    }

    #[rstest]
    #[case::invalid_json("\"unterminated", StatusCode::BAD_REQUEST)]
    #[case::wrong_body_type("{}", StatusCode::UNPROCESSABLE_ENTITY)]
    #[tokio::test]
    async fn json_metadata_preserves_json_rejections(#[case] body: &'static str, #[case] expected: StatusCode) {
        let (request, _) = request(body);

        let response = Router::new()
            .route("/{path}", post(json_handler))
            .oneshot(request)
            .await
            .unwrap();

        assert_eq!(response.status(), expected);
    }

    #[tokio::test]
    async fn json_metadata_respects_configured_body_limit() {
        let (request, _) = request("\"payload\"");

        let response = Router::new()
            .route("/{path}", post(json_handler))
            .layer(DefaultBodyLimit::max(4))
            .oneshot(request)
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::PAYLOAD_TOO_LARGE);
    }
}
