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

//! Shared REST and gRPC access-record collection and completion guards.

use axum::http::{HeaderMap, Method, StatusCode};
use axum::{
    extract::{MatchedPath, Request, State},
    middleware::Next,
    response::Response,
};
use http_body::Body as _;
use serde_json::{json, Map, Value};
use std::{
    collections::BTreeMap,
    future::Future,
    pin::Pin,
    sync::{Arc, Mutex},
    task::{Context, Poll},
    time::Duration,
};
use thumbnail_common::access_log_config::{
    exceeds_log_field_limit, redact_address_for_log, AccessLogArgs, RESERVED_ACCESS_FIELDS,
};
use thumbnail_common::resource::canonicalize_resource_address;
use tokio::time::Instant;
use tower::{Layer, Service};

tokio::task_local! { static COLLECTOR: Arc<Mutex<Collected>>; }

#[derive(Default)]
struct Collected {
    params: Option<Value>,
    items: Vec<Value>,
    item_details: BTreeMap<usize, Value>,
    detail: Option<Value>,
    failure: Option<String>,
    redactions: Vec<(String, String)>,
}

/// Handler-side handle; calls are no-ops when access logging is disabled.
pub struct AccessLog;
impl AccessLog {
    fn update(f: impl FnOnce(&mut Collected)) {
        let _ = COLLECTOR.try_with(|state| f(&mut state.lock().unwrap_or_else(|e| e.into_inner())));
    }
    pub fn params(mut value: Value) {
        let mut redactions = Vec::new();
        collect_redactions(&value, &mut redactions);
        sanitize_params(&mut value);
        Self::update(|s| {
            s.params = Some(value);
            s.redactions.extend(redactions);
            s.redactions.sort_by(|a, b| b.0.len().cmp(&a.0.len()));
            s.redactions.dedup_by(|a, b| a.0 == b.0);
        });
    }
    pub fn items(mut values: Vec<Value>) {
        for value in &mut values {
            sanitize_params(value);
        }
        Self::update(|s| s.items = values);
    }
    pub fn item_detail(index: usize, value: Value) {
        Self::update(|s| {
            s.item_details.insert(index, value);
        });
    }
    pub fn detail(value: Value) {
        Self::update(|s| s.detail = Some(value));
    }
    pub fn fail(message: impl AsRef<str>) {
        Self::update(|s| {
            s.failure = Some(bounded_failure_message(message.as_ref(), &s.redactions));
        });
    }
    pub fn association_params(request: &thumbnail_common::AssociationRequest) {
        Self::params(serde_json::to_value(request).expect("association parameters serialize"));
    }
    pub fn disassociate_params(request: &thumbnail_common::DisassociateRequest) {
        Self::params(json!({
            "thumbnail": {"resource_address": request.thumbnail_resource_address},
            "association_target": {"resource_address": request.association_target_resource_address},
            "target_type": request.target_kind,
        }));
    }
    pub fn disassociate_outcome(outcome: &thumbnail_common::DisassociateOutcome) {
        let mut detail =
            json!({"removed_count": outcome.succeeded.len(), "failed_count": outcome.failed.len()});
        if let Some(failure) = outcome.failed.first() {
            detail["message"] = failure.error.to_string().into();
        }
        if let Some(abort) = &outcome.aborted {
            detail["message"] = abort.to_string().into();
        }
        Self::detail(detail);
    }
    pub fn read_params(request: &crate::http::GetThumbnailsRequest) {
        Self::params(serde_json::to_value(request).expect("read parameters serialize"));
    }
    pub fn proto_specification(
        spec: &thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha::ThumbnailSpecification,
    ) -> Value {
        use thumbnail_proto::nvidia::omniverse::thumbnail::v1alpha as proto;
        match &spec.specification {
            Some(proto::thumbnail_specification::Specification::ImageToImage(image)) => {
                let mut value = json!({"image_to_image": {
                    "width": image.width, "height": image.height,
                    "encoding_format": proto_enum_value::<proto::ImageEncodingFormat, _>(image.encoding_format, thumbnail_common::EncodingFormat::from),
                    "transform_type": proto_enum_value::<proto::TransformType, _>(image.transform_type, thumbnail_common::TransformType::from),
                    "crop_strategy": proto_enum_value::<proto::CropStrategy, _>(image.crop_strategy, thumbnail_common::CropStrategy::from),
                    "quality": image.quality, "preserve_aspect_ratio": image.preserve_aspect_ratio,
                }});
                sanitize_params(&mut value);
                value
            }
            Some(proto::thumbnail_specification::Specification::Manual(manual)) => {
                json!({"manual": {
                    "width": manual.width, "height": manual.height,
                    "encoding_format": proto_enum_value::<proto::ImageEncodingFormat, _>(manual.encoding_format, thumbnail_common::EncodingFormat::from),
                }})
            }
            None => json!({}),
        }
    }
    pub fn create_params(address: &str, specifications: Vec<Value>) {
        Self::params(json!({"resource_address": address}));
        if specifications.len() <= 1000 {
            Self::items(
                specifications
                    .into_iter()
                    .map(|value| json!({"specification": value}))
                    .collect(),
            );
        }
    }
    pub fn create_outcome(outcome: &thumbnail_common::CreateThumbnailsOutcome, empty: bool) {
        if empty {
            let mut detail = json!({"failed_count": outcome.failed.len()});
            if let Some(failure) = outcome.failed.first() {
                detail["message"] = failure.error_message.clone().into();
            }
            Self::detail(detail);
        } else {
            for failure in &outcome.failed {
                Self::item_detail(failure.index, json!({"message": failure.error_message}));
            }
        }
    }
}

/// Bound the log copy before fan-out. Substitutions run longest first, just
/// as for other access-log fields: shorter identities can overlap signed URLs.
fn bounded_failure_message(source: &str, redactions: &[(String, String)]) -> String {
    use crate::http::MAX_ERROR_MESSAGE_CHARS;
    use std::borrow::Cow;

    const MAX_BYTES: usize = 4 * MAX_ERROR_MESSAGE_CHARS;
    const OVERSIZED: &str = "[error message too long]";
    const REDACTED: &str = "[error message redacted]";
    if source.len() > MAX_BYTES {
        return OVERSIZED.to_owned();
    }
    let mut safe = Cow::Borrowed(source);
    for (index, (raw, replacement)) in redactions.iter().enumerate() {
        if raw.len() > safe.len() {
            continue;
        }
        let mut matches = 0;
        for (start, _) in safe.match_indices(raw.as_str()) {
            // A shorter pattern can start inside this match and extend past
            // it, or end inside it. Replacing either would expose a fragment.
            // Fully contained matches, such as a trimmed URL, remain safe.
            if redactions[index + 1..].iter().any(|(other, _)| {
                crosses_boundary(&safe, start, other)
                    || crosses_boundary(&safe, start + raw.len(), other)
            }) {
                return REDACTED.to_owned();
            }
            matches += 1;
        }
        if matches == 0 {
            continue;
        }
        // Replacing a short identity with its placeholder can expand the
        // message. Check the size before constructing any intermediate copy.
        let bytes = safe.len() - matches * raw.len() + matches * replacement.len();
        if bytes > MAX_BYTES {
            return OVERSIZED.to_owned();
        }
        safe = Cow::Owned(safe.replace(raw, replacement));
    }
    if safe.chars().nth(MAX_ERROR_MESSAGE_CHARS).is_some() {
        OVERSIZED.to_owned()
    } else if redactions
        .iter()
        .any(|(raw, _)| raw.len() <= safe.len() && safe.contains(raw))
    {
        // A replacement can itself contain a previously processed identity.
        REDACTED.to_owned()
    } else {
        safe.into_owned()
    }
}

/// A match crossing a byte boundary needs at most `len - 1` bytes on either
/// side. Restricting the search also excludes matches strictly on one side.
fn crosses_boundary(text: &str, boundary: usize, pattern: &str) -> bool {
    let width = pattern.len() - 1; // collect_redactions excludes empty values.
    let start = text.ceil_char_boundary(boundary.saturating_sub(width));
    let end = text.floor_char_boundary(boundary.saturating_add(width).min(text.len()));
    text[start..end].contains(pattern)
}

fn proto_enum_value<P: TryFrom<i32>, T: serde::Serialize>(
    raw: i32,
    convert: impl FnOnce(P) -> T,
) -> Value {
    if raw == 0 {
        return "UNSPECIFIED".into();
    }
    match P::try_from(raw) {
        Ok(value) => serde_json::to_value(convert(value)).expect("enum parameter serializes"),
        Err(_) => raw.into(),
    }
}

fn collect_redactions(value: &Value, redactions: &mut Vec<(String, String)>) {
    if let Value::Object(map) = value {
        for (key, value) in map {
            if let Value::String(text) = value {
                if key == "resource_identity" && !text.is_empty() {
                    redactions.push((text.clone(), "[resource identity omitted]".into()));
                } else if key.ends_with("resource_address") {
                    let stripped = redact_address_for_log(text);
                    // Business errors can echo the raw, trimmed, or Storage
                    // canonical form. Register all forms before sanitizing params.
                    for echoed in [
                        text.clone(),
                        text.trim().to_owned(),
                        canonicalize_resource_address(text),
                    ] {
                        if !echoed.is_empty() && echoed != stripped {
                            redactions.push((echoed, stripped.clone()));
                        }
                    }
                }
            } else {
                collect_redactions(value, redactions);
            }
        }
    } else if let Value::Array(values) = value {
        for value in values {
            collect_redactions(value, redactions);
        }
    }
}

fn sanitize_params(value: &mut Value) {
    match value {
        Value::Object(map) => {
            map.remove("resource_identity");
            map.retain(|_, value| !value.is_null());
            for (key, value) in map {
                if key.ends_with("resource_address") {
                    if let Value::String(address) = value {
                        *address = redact_address_for_log(address);
                    }
                } else {
                    sanitize_params(value);
                }
            }
        }
        Value::Array(values) => {
            for value in values {
                sanitize_params(value);
            }
        }
        _ => {}
    }
}

pub(crate) fn json_rejection_message(
    rejection: &axum::extract::rejection::JsonRejection,
) -> String {
    use axum::extract::rejection::JsonRejection;
    let category = match rejection {
        JsonRejection::JsonDataError(_) => "Invalid JSON data",
        JsonRejection::JsonSyntaxError(_) => "Invalid JSON syntax",
        JsonRejection::MissingJsonContentType(_) => "Missing JSON content type",
        JsonRejection::BytesRejection(_) => "Could not read request body",
        _ => "Invalid JSON body",
    };
    rejection_message::<serde_json::Error>(category, rejection)
}

pub(crate) fn query_rejection_message(
    rejection: &axum::extract::rejection::QueryRejection,
) -> String {
    // serde_urlencoded exposes serde's value::Error as its deserializer error.
    rejection_message::<serde::de::value::Error>("Invalid query parameters", rejection)
}

fn rejection_message<E: std::error::Error + 'static>(
    category: &str,
    rejection: &(dyn std::error::Error + 'static),
) -> String {
    // Error Display implementations include rejected values. Even a path can
    // contain arbitrary map keys or enum variants, so emit only a known schema
    // field's static name. An unfamiliar error shape gets the category alone.
    const FIELDS: &[&str] = &[
        "resource_address",
        "association_target_resource_address",
        "thumbnail_resource_address",
        "thumbnail",
        "association_target",
        "target_type",
        "specifications",
        "specification",
        "image_to_image",
        "manual",
        "encoding_format",
        "width",
        "height",
        "transform_type",
        "crop_strategy",
        "quality",
        "preserve_aspect_ratio",
    ];
    let mut source = Some(rejection);
    while let Some(error) = source {
        if let Some(error) = error.downcast_ref::<serde_path_to_error::Error<E>>() {
            if let Some(field) = error.path().iter().rev().find_map(|segment| match segment {
                serde_path_to_error::Segment::Map { key } => {
                    FIELDS.iter().copied().find(|field| *field == key)
                }
                _ => None,
            }) {
                return format!("{category} (field: {field})");
            }
        }
        source = error.source();
    }
    category.to_owned()
}

fn detail_object(value: Option<&Value>) -> Map<String, Value> {
    match value {
        Some(Value::Object(map)) => map.clone(),
        Some(Value::String(message)) if !message.is_empty() => {
            Map::from_iter([("message".into(), message.clone().into())])
        }
        _ => Map::new(),
    }
}

struct Completion {
    state: Arc<Mutex<Collected>>,
    envelope: Value,
    grpc: bool,
    deadline: Option<Instant>,
    span: tracing::Span,
    dispatch: tracing::Dispatch,
    emitted: bool,
}
impl Completion {
    fn new(
        grpc: bool,
        endpoint: String,
        operation: Option<&str>,
        headers: &HeaderMap,
        config: &AccessLogArgs,
    ) -> Self {
        let mut envelope =
            json!({"transport": if grpc {"gRPC"} else {"REST"}, "endpoint": endpoint});
        if let Some(operation) = operation {
            envelope["operation"] = operation.into();
        }
        for (field, header) in config
            .headers()
            .expect("access-log configuration validated")
        {
            if RESERVED_ACCESS_FIELDS.contains(&field.as_str()) {
                continue;
            }
            if let Some(value) = headers
                .get(header)
                .and_then(|v| v.to_str().ok())
                .filter(|v| !v.is_empty())
            {
                envelope[field] = if exceeds_log_field_limit(value) {
                    "[header value too long]".into()
                } else {
                    value.into()
                };
            }
        }
        Self {
            state: Arc::new(Mutex::new(Collected::default())),
            envelope,
            grpc,
            deadline: headers
                .get("grpc-timeout")
                .and_then(|v| v.to_str().ok())
                .and_then(grpc_timeout)
                .and_then(|duration| Instant::now().checked_add(duration)),
            span: tracing::Span::current(),
            dispatch: tracing::dispatcher::get_default(Clone::clone),
            emitted: false,
        }
    }
    fn records(&self, status: u16, fallback: Option<String>) -> Vec<Value> {
        let state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        let count = state.items.len().max(1);
        (0..count)
            .map(|index| {
                let mut record = self.envelope.clone();
                let mut detail =
                    detail_object(state.item_details.get(&index).or(state.detail.as_ref()));
                if let Some(message) = state.failure.as_ref() {
                    detail = Map::from_iter([("message".into(), message.clone().into())]);
                } else {
                    if !detail.contains_key("message") {
                        if let Some(message) = &fallback {
                            detail.insert("message".into(), message.clone().into());
                        }
                    }
                    if let Some(Value::String(message)) = detail.get_mut("message") {
                        for (raw, replacement) in &state.redactions {
                            // A longer byte pattern cannot occur in this message.
                            // Avoid rebuilding its searcher for every unwound record.
                            if raw.len() <= message.len() {
                                *message = message.replace(raw, replacement);
                            }
                        }
                    }
                }
                if self.grpc {
                    detail.insert("code".into(), grpc_code_name(status).into());
                }
                let mut response = json!({"status": status});
                if !detail.is_empty() {
                    response["detail"] = detail.into();
                }
                record["response"] = response;
                if let Some(params) = &state.params {
                    let mut params = params.clone();
                    if let Some(Value::Object(item)) = state.items.get(index) {
                        if let Some(map) = params.as_object_mut() {
                            map.extend(item.clone());
                        }
                    }
                    record["request"] = json!({"params": params});
                    if count > 1 {
                        record["request"]["index"] = index.into();
                    }
                }
                record
            })
            .collect()
    }
    fn emit(&mut self, status: u16, fallback: Option<String>) {
        if self.emitted {
            return;
        }
        self.emitted = true;
        tracing::dispatcher::with_default(&self.dispatch, || {
            let _entered = self.span.enter();
            for record in self.records(status, fallback) {
                tracing::info!(target: "access", r#type = "access", access = %record);
            }
        });
    }
    fn grpc_status(&mut self, headers: &HeaderMap) -> bool {
        let Some(status) = headers
            .get("grpc-status")
            .and_then(|v| v.to_str().ok())
            .and_then(|v| v.parse::<u16>().ok())
        else {
            return false;
        };
        let message = headers
            .get("grpc-message")
            .and_then(|v| v.to_str().ok())
            .filter(|v| !v.is_empty())
            .map(|message| {
                if self
                    .state
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .params
                    .is_none()
                {
                    // Tonic can reject before a handler runs and echo arbitrary
                    // header values. Explicit safe handler errors still win.
                    format!("Request rejected: {}", grpc_code_name(status))
                } else {
                    percent_encoding::percent_decode_str(message)
                        .decode_utf8_lossy()
                        .into_owned()
                }
            });
        self.emit(status, message);
        true
    }
}
impl Drop for Completion {
    fn drop(&mut self) {
        let status = if std::thread::panicking() {
            if self.grpc {
                13
            } else {
                500
            }
        } else if !self.grpc {
            499
        } else if self
            .deadline
            .is_some_and(|deadline| Instant::now() >= deadline)
        {
            4
        } else {
            1
        };
        self.emit(status, None);
    }
}

fn grpc_code_name(status: u16) -> &'static str {
    match status {
        0 => "OK",
        1 => "CANCELLED",
        2 => "UNKNOWN",
        3 => "INVALID_ARGUMENT",
        4 => "DEADLINE_EXCEEDED",
        5 => "NOT_FOUND",
        6 => "ALREADY_EXISTS",
        7 => "PERMISSION_DENIED",
        8 => "RESOURCE_EXHAUSTED",
        9 => "FAILED_PRECONDITION",
        10 => "ABORTED",
        11 => "OUT_OF_RANGE",
        12 => "UNIMPLEMENTED",
        13 => "INTERNAL",
        14 => "UNAVAILABLE",
        15 => "DATA_LOSS",
        16 => "UNAUTHENTICATED",
        _ => "UNKNOWN",
    }
}
fn grpc_timeout(value: &str) -> Option<Duration> {
    if value.len() < 2 || value.len() > 9 {
        return None;
    }
    let (digits, unit) = value.split_at(value.len() - 1);
    let n = digits.parse::<u64>().ok()?;
    Some(match unit {
        "H" => Duration::from_secs(n.checked_mul(3600)?),
        "M" => Duration::from_secs(n.checked_mul(60)?),
        "S" => Duration::from_secs(n),
        "m" => Duration::from_millis(n),
        "u" => Duration::from_micros(n),
        "n" => Duration::from_nanos(n),
        _ => return None,
    })
}
fn rest_operation(method: &Method, path: &str) -> Option<&'static str> {
    match (method.as_str(), path) {
        ("GET" | "HEAD", "/v1alpha/thumbnails") => Some("getThumbnails"),
        ("POST", "/v1alpha/thumbnails") => Some("createThumbnails"),
        ("POST", "/v1alpha/associations") => Some("associateThumbnail"),
        ("DELETE", "/v1alpha/associations") => Some("disassociateThumbnail"),
        _ => None,
    }
}

pub async fn rest_middleware(
    State(config): State<AccessLogArgs>,
    request: Request,
    next: Next,
) -> Response {
    let path = request.uri().path();
    if !config.access_log_enabled
        || matches!(path, "/health" | "/health/live" | "/api-docs/openapi.json")
        || path == "/swagger-ui"
        || path.starts_with("/swagger-ui/")
    {
        return next.run(request).await;
    }
    let route = request
        .extensions()
        .get::<MatchedPath>()
        .map(|v| v.as_str())
        .unwrap_or(path);
    let operation = rest_operation(request.method(), route);
    let mut guard = Completion::new(
        false,
        format!("{} {}", request.method(), route),
        operation,
        request.headers(),
        &config,
    );
    COLLECTOR
        .scope(guard.state.clone(), async move {
            let response = next.run(request).await;
            let status = response.status();
            // Handlers record their own diagnostics. A middleware rejection
            // may stream arbitrary input, so derive its fallback from the
            // status without polling or replacing the response body.
            let fallback = if status == StatusCode::REQUEST_TIMEOUT {
                Some("Request timed out".to_owned())
            } else if (status.is_client_error() || status.is_server_error())
                && !response.body().is_end_stream()
            {
                Some(format!("Request rejected: HTTP {}", status.as_u16()))
            } else {
                None
            };
            guard.emit(status.as_u16(), fallback);
            response
        })
        .await
}

#[derive(Clone)]
pub struct AccessLogLayer(pub AccessLogArgs);
impl<S> Layer<S> for AccessLogLayer {
    type Service = AccessLogService<S>;
    fn layer(&self, inner: S) -> Self::Service {
        AccessLogService {
            inner,
            config: self.0.clone(),
        }
    }
}
#[derive(Clone)]
pub struct AccessLogService<S> {
    inner: S,
    config: AccessLogArgs,
}
impl<S, ReqBody, B> Service<axum::http::Request<ReqBody>> for AccessLogService<S>
where
    S: Service<axum::http::Request<ReqBody>, Response = axum::http::Response<B>>,
    S::Future: Send + 'static,
    S::Error: Send + 'static,
    B: http_body::Body + Send + 'static,
{
    type Response = axum::http::Response<AccessBody<B>>;
    type Error = S::Error;
    type Future = Pin<Box<dyn Future<Output = Result<Self::Response, Self::Error>> + Send>>;
    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.inner.poll_ready(cx)
    }
    fn call(&mut self, request: axum::http::Request<ReqBody>) -> Self::Future {
        let path = request.uri().path().to_owned();
        let config = self.config.clone();
        let enabled = config.access_log_enabled
            && ![
                "/grpc.health.v1.Health/",
                "/grpc.reflection.v1.ServerReflection/",
                "/grpc.reflection.v1alpha.ServerReflection/",
                "/nvidia.omniverse.discovery.capabilities.v2alpha.CapabilitiesService/",
            ]
            .iter()
            .any(|prefix| path.starts_with(prefix));
        let headers = request.headers().clone();
        // Tonic 0.14.6 starts its outer timer after inner Service::call returns.
        // Arm here using the same monotonic clock, before future polling, so a
        // drop from that timer is never classified against a restarted deadline.
        let deadline = headers
            .get("grpc-timeout")
            .and_then(|value| value.to_str().ok())
            .and_then(grpc_timeout)
            .and_then(|duration| Instant::now().checked_add(duration));
        let operation = path
            .strip_prefix("/nvidia.omniverse.thumbnail.v1alpha.ThumbnailService/")
            .and_then(|method| match method {
                "GetThumbnails" => Some("getThumbnails"),
                "CreateThumbnails" => Some("createThumbnails"),
                "AssociateThumbnail" => Some("associateThumbnail"),
                "DisassociateThumbnail" => Some("disassociateThumbnail"),
                _ => None,
            });
        // The outer trace layer enters the request span before calling us.
        // Construct the guard now so even an unpolled future emits on drop.
        let completion = enabled.then(|| {
            let mut guard = Completion::new(true, path, operation, &headers, &config);
            guard.deadline = deadline;
            guard
        });
        let future = self.inner.call(request);
        Box::pin(async move {
            let Some(mut guard) = completion else {
                return future.await.map(|response| {
                    response.map(|body| AccessBody {
                        inner: Box::pin(body),
                        completion: None,
                    })
                });
            };
            COLLECTOR
                .scope(guard.state.clone(), async move {
                    match future.await {
                        Ok(response) => {
                            guard.grpc_status(response.headers());
                            Ok(response.map(|body| AccessBody {
                                inner: Box::pin(body),
                                completion: Some(guard),
                            }))
                        }
                        Err(error) => {
                            guard.emit(13, None);
                            Err(error)
                        }
                    }
                })
                .await
        })
    }
}

pub struct AccessBody<B> {
    inner: Pin<Box<B>>,
    completion: Option<Completion>,
}
impl<B: http_body::Body> http_body::Body for AccessBody<B> {
    type Data = B::Data;
    type Error = B::Error;
    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<http_body::Frame<Self::Data>, Self::Error>>> {
        let frame = self.inner.as_mut().poll_frame(cx);
        if let Poll::Ready(Some(Ok(frame))) = &frame {
            if let Some(trailers) = frame.trailers_ref() {
                if let Some(guard) = &mut self.completion {
                    guard.grpc_status(trailers);
                }
            }
        }
        frame
    }
    fn is_end_stream(&self) -> bool {
        self.inner.is_end_stream()
    }
    fn size_hint(&self) -> http_body::SizeHint {
        self.inner.size_hint()
    }
}

#[cfg(test)]
mod tests;
