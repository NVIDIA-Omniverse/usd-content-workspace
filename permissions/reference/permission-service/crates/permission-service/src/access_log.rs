// SPDX-FileCopyrightText: Copyright 2026 NVIDIA CORPORATION & AFFILIATES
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

//! Access logging: configuration, header copying, the response envelope, and the
//! single request-scoped collector shared by the REST middleware and the gRPC
//! Tower layer. The collector lives in a task-local scope (no `Arc`/`Mutex`);
//! handlers record `params`/`detail` through the zero-sized [`AccessLog`] handle,
//! and the transport emits once after the response. The record-building helpers
//! never inspect request bodies or map endpoint types.

use crate::service::authorization::AuthorizationErr;
use axum::http::StatusCode;
use clap::{ArgAction, Args};
use serde::ser::SerializeMap;
use serde::{Serialize, Serializer};
use serde_json::{json, Map, Value};
use std::cell::RefCell;
use std::collections::BTreeMap;
use std::future::Future;
use std::sync::Arc;
use tonic::Status;

/// Tracing target that carries access-log events. Filtered by `RUST_LOG` like
/// any other target and used to route events to the dedicated `AccessLogLayer`.
pub const ACCESS_TARGET: &str = "access";

/// `transport` value for REST-over-HTTP calls; tells consumers to read
/// `response.status` as an HTTP status code.
const TRANSPORT_REST: &str = "REST";

/// `transport` value for gRPC calls; tells consumers to read `response.status`
/// as a numeric gRPC status code.
const TRANSPORT_GRPC: &str = "gRPC";

/// Access-field names that are reserved for the envelope and can never be
/// overwritten by an operator-configured header mapping.
const RESERVED_FIELDS: [&str; 5] = ["transport", "operation", "endpoint", "request", "response"];

/// Clap/env-backed access-log arguments, flattened onto `ServiceConfig`.
#[derive(Args, Clone, Debug)]
pub struct AccessLogArgs {
    /// Master switch for API access logs. Disabled by default.
    #[arg(
        id = "access-log-enabled",
        long = "access-log-enabled",
        env = "ACCESS_LOG_ENABLED",
        action = ArgAction::Set,
        default_value_t = false,
        default_missing_value = "true",
        num_args = 0..=1,
        require_equals = false
    )]
    pub enabled: bool,

    /// JSON object mapping an access field name to the request header whose value
    /// should be copied onto every access line (e.g. `{"ip":"x-forwarded-for"}`).
    #[arg(
        id = "access-log-headers",
        long = "access-log-headers",
        env = "ACCESS_LOG_HEADERS",
        default_value = "{}"
    )]
    pub headers: String,

    /// Comma-separated operation names to log; all other operations are dropped.
    /// Must be empty when `ACCESS_LOG_EXCLUDE_OPERATIONS` is set.
    #[arg(
        id = "access-log-include-operations",
        long = "access-log-include-operations",
        env = "ACCESS_LOG_INCLUDE_OPERATIONS",
        value_delimiter = ','
    )]
    pub include_operations: Vec<String>,

    /// Comma-separated operation names that are never logged.
    /// Must be empty when `ACCESS_LOG_INCLUDE_OPERATIONS` is set.
    #[arg(
        id = "access-log-exclude-operations",
        long = "access-log-exclude-operations",
        env = "ACCESS_LOG_EXCLUDE_OPERATIONS",
        value_delimiter = ','
    )]
    pub exclude_operations: Vec<String>,
}

impl AccessLogArgs {
    /// Resolves the clap arguments into the runtime [`AccessLogConfig`] consumed
    /// by the collectors and emit helpers. `structured` mirrors the tracing mode
    /// and selects the emit shape (JSON envelope vs. a plain pretty message).
    /// When enabled, fails if the operation filter names an unknown operation or
    /// sets both lists; when disabled, the filter is ignored.
    pub fn config(&self, structured: bool) -> Result<AccessLogConfig, String> {
        let operations = if self.enabled {
            self.operation_filter()?
        } else {
            OperationFilter::All
        };
        Ok(AccessLogConfig {
            enabled: self.enabled,
            structured,
            headers: self.parse_headers(),
            operations,
        })
    }

    fn parse_headers(&self) -> Vec<(String, String)> {
        match serde_json::from_str::<BTreeMap<String, String>>(&self.headers) {
            Ok(map) => map.into_iter().collect(),
            Err(err) => {
                tracing::warn!(
                    "Failed to parse ACCESS_LOG_HEADERS as a JSON object: {}",
                    err
                );
                Vec::new()
            }
        }
    }

    fn operation_filter(&self) -> Result<OperationFilter, String> {
        let include = Self::known_operations(
            &self.include_operations,
            "ACCESS_LOG_INCLUDE_OPERATIONS (observability.logging.access.operations.include)",
        )?;
        let exclude = Self::known_operations(
            &self.exclude_operations,
            "ACCESS_LOG_EXCLUDE_OPERATIONS (observability.logging.access.operations.exclude)",
        )?;
        match (include.is_empty(), exclude.is_empty()) {
            (true, true) => Ok(OperationFilter::All),
            (false, true) => Ok(OperationFilter::Include(include)),
            (true, false) => Ok(OperationFilter::Exclude(exclude)),
            (false, false) => Err(
                "ACCESS_LOG_INCLUDE_OPERATIONS and ACCESS_LOG_EXCLUDE_OPERATIONS must not both be set"
                    .to_string(),
            ),
        }
    }

    /// Maps configured names onto the known operation names, ignoring surrounding
    /// whitespace and empty entries, and rejecting any name that is not an operation.
    fn known_operations(names: &[String], setting: &str) -> Result<Vec<&'static str>, String> {
        names
            .iter()
            .map(|name| name.trim())
            .filter(|name| !name.is_empty())
            .map(|name| {
                operations::ALL
                    .iter()
                    .copied()
                    .find(|operation| *operation == name)
                    .ok_or_else(|| {
                        format!("{setting} contains unknown access-log operation '{name}'")
                    })
            })
            .collect()
    }
}

/// Runtime access-log configuration resolved from [`AccessLogArgs`].
#[derive(Clone, Debug)]
pub struct AccessLogConfig {
    pub enabled: bool,
    /// Mirrors the tracing mode: `true` emits the JSON envelope for the
    /// `AccessLogLayer`, `false` emits a plain message the fmt layer formats.
    pub structured: bool,
    /// Ordered `(access field name, request header name)` pairs.
    pub headers: Vec<(String, String)>,
    /// Which operations produce access records.
    pub operations: OperationFilter,
}

impl AccessLogConfig {
    /// Test-only constructor for a fully specified configuration.
    #[cfg(test)]
    pub fn new(enabled: bool, headers: Vec<(String, String)>) -> Self {
        Self {
            enabled,
            structured: false,
            headers,
            operations: OperationFilter::All,
        }
    }

    /// Whether a call is logged: enabled, and its operation passes the filter. A
    /// call without an operation (no business endpoint matched) always passes.
    pub fn logs(&self, operation: Option<&str>) -> bool {
        if !self.enabled {
            return false;
        }
        let Some(operation) = operation else {
            return true;
        };
        match &self.operations {
            OperationFilter::All => true,
            OperationFilter::Include(names) => names.contains(&operation),
            OperationFilter::Exclude(names) => !names.contains(&operation),
        }
    }
}

/// Operation filter selecting access-logged calls by operation name.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum OperationFilter {
    All,
    Include(Vec<&'static str>),
    Exclude(Vec<&'static str>),
}

/// One request-side record awaiting the shared response envelope. `params` is the
/// endpoint-selected input; `detail` is an optional per-item success object.
#[derive(Clone, Debug)]
pub struct AccessRecord {
    pub params: Value,
    pub detail: Option<Value>,
}

impl AccessRecord {
    pub fn new(params: Value) -> Self {
        Self {
            params,
            detail: None,
        }
    }
}

/// One access line, borrowing the call's target and header fields and the
/// record's `params` and `detail`. Serializes its fields in the published order:
/// `transport`, `operation`, `endpoint`, the header fields, `request`, `response`.
pub(crate) struct AccessLine<'a> {
    transport: &'a str,
    target: &'a AccessTarget,
    header_extras: &'a [(String, String)],
    request: Option<AccessRequest<'a>>,
    response: AccessResponse<'a>,
}

impl Serialize for AccessLine<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let mut map = serializer.serialize_map(None)?;
        map.serialize_entry("transport", self.transport)?;
        if let Some(operation) = self.target.operation {
            map.serialize_entry("operation", operation)?;
        }
        map.serialize_entry("endpoint", &self.target.endpoint)?;
        for (field, value) in self.header_extras {
            map.serialize_entry(field, value)?;
        }
        if let Some(request) = &self.request {
            map.serialize_entry("request", request)?;
        }
        map.serialize_entry("response", &self.response)?;
        map.end()
    }
}

/// Request side of one access line. `index` is present only when the call has
/// more than one line.
#[derive(Serialize)]
struct AccessRequest<'a> {
    #[serde(skip_serializing_if = "Option::is_none")]
    index: Option<usize>,
    params: &'a Value,
}

/// Response side of one access line. `detail` is always a JSON object when
/// present, never a bare string or array.
#[derive(Serialize)]
struct AccessResponse<'a> {
    status: u16,
    #[serde(skip_serializing_if = "Option::is_none")]
    detail: Option<&'a Value>,
}

#[derive(Clone, Debug)]
pub struct AccessTarget {
    pub operation: Option<&'static str>,
    pub endpoint: String,
}

pub mod operations {
    /// Every operation name the service reports; the operation filter accepts only these.
    pub const ALL: &[&str] = &[
        AUTHORIZATION,
        AUTHORIZATION_BATCH,
        DIAGNOSTICS_AUTHORIZE,
        DIAGNOSTICS_AUTHORIZE_BATCH,
        LIST_POLICIES,
        GET_POLICY,
        PUT_POLICY,
        PUT_POLICY_BATCH,
        DELETE_POLICY,
        LIST_SERVICES,
        GET_SERVICE,
        PUT_SERVICE,
        DELETE_SERVICE,
        LIST_SERVICE_ACTIONS,
        REPLACE_SERVICE_ACTIONS,
        PUT_SERVICE_ACTION,
        DELETE_SERVICE_ACTION,
        LIST_RESOURCE_TYPES,
        REPLACE_RESOURCE_TYPES,
        GET_RESOURCE_TYPE,
        PUT_RESOURCE_TYPE,
        DELETE_RESOURCE_TYPE,
        GET_IDP_KEYS,
    ];

    pub const AUTHORIZATION: &str = "authorization";
    pub const AUTHORIZATION_BATCH: &str = "authorization_batch";
    pub const DIAGNOSTICS_AUTHORIZE: &str = "diagnostics_authorize";
    pub const DIAGNOSTICS_AUTHORIZE_BATCH: &str = "diagnostics_authorize_batch";
    pub const LIST_POLICIES: &str = "list_policies";
    pub const GET_POLICY: &str = "get_policy";
    pub const PUT_POLICY: &str = "put_policy";
    pub const PUT_POLICY_BATCH: &str = "put_policy_batch";
    pub const DELETE_POLICY: &str = "delete_policy";
    pub const LIST_SERVICES: &str = "list_services";
    pub const GET_SERVICE: &str = "get_service";
    pub const PUT_SERVICE: &str = "put_service";
    pub const DELETE_SERVICE: &str = "delete_service";
    pub const LIST_SERVICE_ACTIONS: &str = "list_service_actions";
    pub const REPLACE_SERVICE_ACTIONS: &str = "replace_service_actions";
    pub const PUT_SERVICE_ACTION: &str = "put_service_action";
    pub const DELETE_SERVICE_ACTION: &str = "delete_service_action";
    pub const LIST_RESOURCE_TYPES: &str = "list_resource_types";
    pub const REPLACE_RESOURCE_TYPES: &str = "replace_resource_types";
    pub const GET_RESOURCE_TYPE: &str = "get_resource_type";
    pub const PUT_RESOURCE_TYPE: &str = "put_resource_type";
    pub const DELETE_RESOURCE_TYPE: &str = "delete_resource_type";
    pub const GET_IDP_KEYS: &str = "get_idp_keys";
}

/// Wraps a plain text message as the homogeneous `detail` object so a response
/// detail is always a struct (`{ "message": "..." }`).
pub fn message_detail(message: impl Into<String>) -> Value {
    json!({ "message": message.into() })
}

/// Resolves the operator-configured header extras against a case-normalized
/// lookup. Reserved field names, `Authorization`, and `Cookie` are never copied,
/// and missing or empty headers are omitted.
pub fn resolve_header_extras<F>(config: &AccessLogConfig, lookup: F) -> Vec<(String, String)>
where
    F: Fn(&str) -> Option<String>,
{
    let mut extras = Vec::new();
    for (field, header) in &config.headers {
        if RESERVED_FIELDS.contains(&field.as_str()) {
            continue;
        }
        let header = header.to_ascii_lowercase();
        if header == "authorization" || header == "cookie" {
            continue;
        }
        if let Some(value) = lookup(&header) {
            if !value.is_empty() {
                extras.push((field.clone(), value));
            }
        }
    }
    extras
}

/// Emits the access lines for one API call as `info` events on target
/// [`ACCESS_TARGET`]. Structured mode emits the lines as compact JSON in as few
/// events as [`emit_structured`] allows; pretty mode emits one event per line.
pub fn emit_access(
    config: &AccessLogConfig,
    transport: &str,
    target: &AccessTarget,
    header_extras: &[(String, String)],
    records: &[AccessRecord],
    status: u16,
    failure: Option<&Value>,
) {
    let lines = access_lines(
        config,
        transport,
        target,
        header_extras,
        records,
        status,
        failure,
    );
    if config.structured {
        emit_structured(&lines);
        return;
    }
    for line in &lines {
        if let Ok(access) = serde_json::to_value(line) {
            tracing::info!(target: ACCESS_TARGET, "{}", pretty_body(&access));
        }
    }
}

/// Builds the access lines of one API call: one line per record, adding
/// `request.index` when the call has more than one. When a call produced no
/// records (rejected before or without a handler), a single call-level line with
/// no `request` is returned so invalid requests are still logged. A whole-call
/// `failure` replaces every record's `detail`. Empty when access logging is
/// disabled.
pub(crate) fn access_lines<'a>(
    config: &AccessLogConfig,
    transport: &'a str,
    target: &'a AccessTarget,
    header_extras: &'a [(String, String)],
    records: &'a [AccessRecord],
    status: u16,
    failure: Option<&'a Value>,
) -> Vec<AccessLine<'a>> {
    if !config.enabled {
        return Vec::new();
    }
    let line = |request, detail| AccessLine {
        transport,
        target,
        header_extras,
        request,
        response: AccessResponse { status, detail },
    };

    if records.is_empty() {
        return vec![line(None, failure)];
    }
    let multiple = records.len() > 1;
    records
        .iter()
        .enumerate()
        .map(|(index, record)| {
            let request = AccessRequest {
                index: multiple.then_some(index),
                params: &record.params,
            };
            line(Some(request), failure.or(record.detail.as_ref()))
        })
        .collect()
}

/// Emits the lines as compact JSON joined by `\n`, starting a new event once an
/// event holds [`MAX_ACCESS_EVENT_BYTES`] or more. A line is never split, so an
/// event holds at most that many bytes plus one line, and a call whose lines fit
/// is a single event.
fn emit_structured(lines: &[AccessLine<'_>]) {
    let mut event = Vec::new();
    for line in lines {
        let start = event.len();
        if start > 0 {
            event.push(b'\n');
        }
        if serde_json::to_writer(&mut event, line).is_err() {
            event.truncate(start);
            continue;
        }
        if event.len() >= MAX_ACCESS_EVENT_BYTES {
            emit_structured_event(&event);
            event.clear();
        }
    }
    if !event.is_empty() {
        emit_structured_event(&event);
    }
}

/// Size at which a structured access event is complete. The log writer queues
/// whole events, so this bounds the memory one queued event holds, except for the
/// last record, which is never split.
pub(crate) const MAX_ACCESS_EVENT_BYTES: usize = 32 * 1024;

fn emit_structured_event(event: &[u8]) {
    if let Ok(access) = std::str::from_utf8(event) {
        tracing::info!(target: ACCESS_TARGET, access, "access");
    }
}

/// Renders one `access` object as an indented, multi-line message for pretty
/// output: a leading newline, then one `path: value` line per leaf field. Nested
/// keys are joined with `.` and array elements indexed with `[n]`, so the fmt
/// layer prints readable rows instead of embedded JSON.
fn pretty_body(access: &Value) -> String {
    let mut fields = Vec::new();
    flatten_access(String::new(), access, &mut fields);
    let mut body = String::new();
    for (path, value) in fields {
        body.push_str("\n    ");
        body.push_str(&path);
        body.push_str(": ");
        body.push_str(&value);
    }
    body
}

fn flatten_access(prefix: String, value: &Value, out: &mut Vec<(String, String)>) {
    match value {
        Value::Object(map) => {
            for (key, child) in map {
                let path = if prefix.is_empty() {
                    key.clone()
                } else {
                    format!("{prefix}.{key}")
                };
                flatten_access(path, child, out);
            }
        }
        Value::Array(items) => {
            for (index, child) in items.iter().enumerate() {
                flatten_access(format!("{prefix}[{index}]"), child, out);
            }
        }
        Value::String(text) => out.push((prefix, text.clone())),
        other => out.push((prefix, other.to_string())),
    }
}

tokio::task_local! {
    /// Request-scoped access-log collector, installed by the REST middleware and
    /// the gRPC Tower layer around the handler and read back to emit once the
    /// response is known. A [`RefCell`] (never `Arc`/`Mutex`) is enough because
    /// the scope is per task and the handler and the emit step run sequentially,
    /// never concurrently.
    ///
    /// Limitation: a task-local is bound to the request task only; it is not
    /// inherited by tasks the handler starts with `tokio::spawn`/`spawn_blocking`.
    /// Inside such a task the [`AccessLog`] methods silently no-op (their records
    /// are dropped), and the emit already ran on the request task. Concurrency
    /// that stays on the request task (`join!`, `select!`, buffered streams) is
    /// fine and shares the one buffer. To log work fanned out to spawned tasks,
    /// return the data from those tasks to the request task and record it there,
    /// rather than calling [`AccessLog`] from inside the spawned task.
    static ACCESS: RefCell<AccessLogState>;
}

/// Request-scoped buffer of access records plus the metadata needed to emit them.
/// The same shape backs REST and gRPC; the transport picks the matching emit path
/// ([`emit_rest`] or [`emit_grpc`]).
pub(crate) struct AccessLogState {
    target: AccessTarget,
    header_extras: Vec<(String, String)>,
    config: Arc<AccessLogConfig>,
    records: Vec<AccessRecord>,
    deferred: Option<DeferredParams>,
    call_detail: Option<Value>,
    failure: Option<Value>,
    outcome: Option<(i32, Option<String>)>,
}

/// Builds the `params` of the lines recorded with [`AccessLog::deferred_items`].
type DeferredParams = Box<dyn FnOnce() -> Vec<Value> + Send>;

impl AccessLogState {
    pub(crate) fn new(
        target: AccessTarget,
        header_extras: Vec<(String, String)>,
        config: Arc<AccessLogConfig>,
    ) -> Self {
        Self {
            target,
            header_extras,
            config,
            records: Vec::new(),
            deferred: None,
            call_detail: None,
            failure: None,
            outcome: None,
        }
    }

    /// Appends the deferred lines to `records`, keeping the recording order.
    fn build_deferred(&mut self) {
        if let Some(build) = self.deferred.take() {
            self.records
                .extend(build().into_iter().map(AccessRecord::new));
        }
    }
}

/// Zero-sized handle handlers use to record access-log data. Every method
/// delegates to the request-scoped [`ACCESS`] state and is a no-op outside a
/// scope (access logging disabled), so handlers never branch on configuration
/// beyond the [`AccessLog::is_enabled`] guard for expensive unwinds.
#[derive(Clone, Copy, Debug)]
pub struct AccessLog;

impl AccessLog {
    /// Whether access logging is active for this request. Handlers guard
    /// expensive unwind construction with this so no work is done when disabled.
    pub fn is_enabled(&self) -> bool {
        with_access(|_| ()).is_some()
    }

    /// Records a single access line with the given input `params`.
    pub fn params(&self, params: Value) {
        with_access(|state| {
            state.build_deferred();
            state.records.push(AccessRecord::new(params));
        });
    }

    /// Records one access line per element (batch unwind). The iterator is not
    /// consumed when access logging is disabled.
    pub fn items<I>(&self, params: I)
    where
        I: IntoIterator<Item = Value>,
    {
        with_access(|state| {
            state.build_deferred();
            state
                .records
                .extend(params.into_iter().map(AccessRecord::new))
        });
    }

    /// Records one access line per element returned by `build`, which runs only
    /// when the lines are needed (details attached or emitted), so the params of a
    /// large batch are not held while the request is evaluated. `build` is dropped
    /// unused when access logging is disabled.
    pub fn deferred_items<F>(&self, build: F)
    where
        F: FnOnce() -> Vec<Value> + Send + 'static,
    {
        with_access(|state| {
            state.build_deferred();
            state.deferred = Some(Box::new(build));
        });
    }

    /// Records the success `detail` for a single-line call (status comes from the
    /// response for REST, or the terminal gRPC status).
    pub fn detail(&self, detail: Value) {
        with_access(|state| state.call_detail = Some(detail));
    }

    /// Attaches per-item success details to the recorded lines in order. The
    /// iterator is not consumed when access logging is disabled.
    pub fn zip_details<I>(&self, details: I)
    where
        I: IntoIterator<Item = Value>,
    {
        with_access(|state| {
            state.build_deferred();
            for (record, detail) in state.records.iter_mut().zip(details) {
                record.detail = Some(detail);
            }
        });
    }

    /// Records a REST whole-call failure `detail.message` and returns the
    /// `(status, body)` tuple to return from the handler. Use where the client
    /// body equals the logged message.
    pub fn fail(&self, status: StatusCode, message: impl Into<String>) -> (StatusCode, String) {
        let message = message.into();
        with_access(|state| state.failure = Some(message_detail(message.clone())));
        (status, message)
    }

    /// Records a REST whole-call failure from an [`AuthorizationErr`], logging the
    /// verbose internal `message()` while returning the canonical client body (for
    /// example `"Permission denied"` on 403).
    pub fn fail_err(&self, err: &AuthorizationErr) -> (StatusCode, String) {
        with_access(|state| state.failure = Some(message_detail(err.message())));
        err.to_status()
    }

    /// Records a failed gRPC outcome from a [`Status`] and returns it unchanged so
    /// handlers can `return Err(access.fail_grpc(status))`.
    pub fn fail_grpc(&self, status: Status) -> Status {
        with_access(|state| {
            state.outcome = Some((i32::from(status.code()), Some(status.message().to_string())));
        });
        status
    }

    /// Records a whole-call failure `detail.message` observed at the transport
    /// (for example an error body produced before or without a handler), unless a
    /// handler already recorded a failure. Used by the REST middleware.
    pub fn record_failure(&self, message: impl Into<String>) {
        with_access(|state| {
            if state.failure.is_none() {
                state.failure = Some(message_detail(message.into()));
            }
        });
    }

    /// Records the terminal gRPC outcome observed from the response headers, unless
    /// a handler already recorded one. Used by the gRPC layer so calls rejected
    /// before a handler (unauthenticated, unimplemented, decode errors) still carry
    /// their status. An empty `message` is dropped.
    pub fn record_grpc_outcome(&self, code: i32, message: Option<String>) {
        with_access(|state| {
            if state.outcome.is_none() {
                let message = message.filter(|value| !value.is_empty());
                state.outcome = Some((code, message));
            }
        });
    }
}

/// Applies `apply` to the request-scoped state, returning `None` when access
/// logging is disabled (no scope installed) so callers become no-ops.
fn with_access<R>(apply: impl FnOnce(&mut AccessLogState) -> R) -> Option<R> {
    ACCESS.try_with(|cell| apply(&mut cell.borrow_mut())).ok()
}

/// Runs `future` inside a request-scoped access-log collector. Installed only when
/// access logging is enabled; otherwise the transport skips the scope and the
/// [`AccessLog`] handle methods are no-ops.
pub(crate) async fn scoped<F: Future>(state: AccessLogState, future: F) -> F::Output {
    ACCESS.scope(RefCell::new(state), future).await
}

/// Emits the collected REST access lines with the resolved HTTP status. Called by
/// the middleware inside the scope after the handler returns.
pub(crate) fn emit_rest(status: u16) {
    with_access(|state| {
        state.build_deferred();
        apply_call_detail(state);
        emit_access(
            &state.config,
            TRANSPORT_REST,
            &state.target,
            &state.header_extras,
            &state.records,
            status,
            state.failure.as_ref(),
        );
    });
}

/// Emits the collected gRPC access lines using the recorded outcome (defaulting to
/// `OK`), injecting `detail.code`. Called by the Tower layer inside the scope after
/// the RPC returns.
pub(crate) fn emit_grpc() {
    with_access(|state| {
        state.build_deferred();
        let (code, message) = state.outcome.clone().unwrap_or((0, None));
        let code_name = grpc_code_name(code);

        let failure = if code == 0 {
            apply_call_detail(state);
            for record in state.records.iter_mut() {
                let mut detail = match record.detail.take() {
                    Some(Value::Object(map)) => map,
                    _ => Map::new(),
                };
                detail.insert("code".to_string(), json!(code_name));
                record.detail = Some(Value::Object(detail));
            }
            None
        } else {
            let mut detail = match message {
                Some(message) if !message.is_empty() => match message_detail(message) {
                    Value::Object(map) => map,
                    _ => Map::new(),
                },
                _ => Map::new(),
            };
            detail.insert("code".to_string(), json!(code_name));
            Some(Value::Object(detail))
        };

        emit_access(
            &state.config,
            TRANSPORT_GRPC,
            &state.target,
            &state.header_extras,
            &state.records,
            code as u16,
            failure.as_ref(),
        );
    });
}

/// Moves a single-line success `detail` onto the sole record when the handler used
/// [`AccessLog::detail`] instead of per-item details.
fn apply_call_detail(state: &mut AccessLogState) {
    if state.failure.is_some() {
        return;
    }
    if let Some(detail) = state.call_detail.take() {
        if state.records.len() == 1 && state.records[0].detail.is_none() {
            state.records[0].detail = Some(detail);
        }
    }
}

/// Maps a numeric gRPC status code to its canonical status name for
/// `response.detail.code`.
fn grpc_code_name(code: i32) -> &'static str {
    match code {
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

/// Runs `body` inside an access-log scope with access logging enabled and returns
/// the access objects it recorded, as the REST transport emits them with `status`.
#[cfg(test)]
pub(crate) fn recorded_access_objects(status: u16, body: impl FnOnce()) -> Vec<Value> {
    let target = AccessTarget {
        operation: None,
        endpoint: "TEST /".to_string(),
    };
    let config = Arc::new(AccessLogConfig::new(true, Vec::new()));
    let state = AccessLogState::new(target, Vec::new(), config);
    ACCESS.sync_scope(RefCell::new(state), || {
        body();
        with_access(|state| {
            state.build_deferred();
            apply_call_detail(state);
            access_lines(
                &state.config,
                TRANSPORT_REST,
                &state.target,
                &state.header_extras,
                &state.records,
                status,
                state.failure.as_ref(),
            )
            .iter()
            .map(|line| serde_json::to_value(line).unwrap())
            .collect()
        })
        .unwrap_or_default()
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, Ordering};

    fn config() -> AccessLogConfig {
        AccessLogConfig::new(true, Vec::new())
    }

    #[test]
    fn disabled_emits_nothing() {
        let mut cfg = config();
        cfg.enabled = false;
        let records = [AccessRecord::new(json!({"id": "1"}))];
        assert!(build_access_objects(
            &cfg,
            TRANSPORT_REST,
            &target("GET /x"),
            &[],
            &records,
            200,
            None
        )
        .is_empty());
    }

    fn target(endpoint: &str) -> AccessTarget {
        AccessTarget {
            operation: None,
            endpoint: endpoint.to_string(),
        }
    }

    #[test]
    fn empty_records_emit_call_level() {
        let target = AccessTarget {
            operation: Some(operations::PUT_POLICY),
            endpoint: "PUT /v1beta/policies/".to_string(),
        };
        let objects = build_access_objects(
            &config(),
            TRANSPORT_REST,
            &target,
            &[],
            &[],
            401,
            Some(&message_detail("Unauthorized")),
        );
        assert_eq!(objects.len(), 1);
        assert_eq!(objects[0]["operation"], json!("put_policy"));
        assert_eq!(objects[0]["endpoint"], json!("PUT /v1beta/policies/"));
        assert!(objects[0].get("request").is_none());
        assert_eq!(objects[0]["response"]["status"], json!(401));
        assert_eq!(
            objects[0]["response"]["detail"],
            json!({"message": "Unauthorized"})
        );
    }

    #[test]
    fn empty_records_without_failure_omit_request_and_detail() {
        let objects = build_access_objects(
            &config(),
            TRANSPORT_REST,
            &target("GET /unknown"),
            &[],
            &[],
            404,
            None,
        );
        assert_eq!(objects.len(), 1);
        assert!(objects[0].get("operation").is_none());
        assert_eq!(objects[0]["endpoint"], json!("GET /unknown"));
        assert!(objects[0].get("request").is_none());
        assert_eq!(objects[0]["response"]["status"], json!(404));
        assert!(objects[0]["response"].get("detail").is_none());
    }

    #[test]
    fn single_line_has_no_index() {
        let records = [AccessRecord {
            params: json!({"id": "1"}),
            detail: Some(json!({"item_count": 3})),
        }];
        let objects = build_access_objects(
            &config(),
            TRANSPORT_REST,
            &target("GET /x"),
            &[],
            &records,
            200,
            None,
        );
        assert_eq!(objects.len(), 1);
        assert_eq!(objects[0]["transport"], json!("REST"));
        let request = &objects[0]["request"];
        assert!(request.get("index").is_none());
        assert_eq!(request["params"], json!({"id": "1"}));
        assert_eq!(objects[0]["response"]["status"], json!(200));
        assert_eq!(objects[0]["response"]["detail"], json!({"item_count": 3}));
    }

    #[test]
    fn success_without_detail_omits_detail_key() {
        let records = [AccessRecord::new(json!({}))];
        let objects = build_access_objects(
            &config(),
            TRANSPORT_REST,
            &target("GET /health"),
            &[],
            &records,
            200,
            None,
        );
        assert!(objects[0]["response"].get("detail").is_none());
    }

    #[test]
    fn detail_is_always_an_object() {
        let detail = message_detail("Policy with ID '1' could not be found.");
        assert!(detail.is_object());
        assert_eq!(
            detail["message"],
            json!("Policy with ID '1' could not be found.")
        );
    }

    #[test]
    fn multiple_lines_carry_index() {
        let records: Vec<AccessRecord> =
            (0..3).map(|i| AccessRecord::new(json!({"n": i}))).collect();
        let objects = build_access_objects(
            &config(),
            TRANSPORT_REST,
            &target("POST /batch"),
            &[],
            &records,
            200,
            None,
        );
        assert_eq!(objects.len(), 3);
        for (i, object) in objects.iter().enumerate() {
            assert_eq!(object["request"]["index"], json!(i));
        }
    }

    #[test]
    fn failure_overrides_every_line() {
        let records: Vec<AccessRecord> = (0..2)
            .map(|i| AccessRecord {
                params: json!({"n": i}),
                detail: Some(json!({"decision": "allow"})),
            })
            .collect();
        let failure = message_detail("boom");
        let objects = build_access_objects(
            &config(),
            TRANSPORT_REST,
            &target("POST /batch"),
            &[],
            &records,
            500,
            Some(&failure),
        );
        for object in &objects {
            assert_eq!(object["response"]["status"], json!(500));
            assert_eq!(object["response"]["detail"], json!({"message": "boom"}));
        }
    }

    #[test]
    fn header_copy_skips_reserved_and_credentials() {
        let cfg = AccessLogConfig::new(
            true,
            vec![
                ("ip".to_string(), "x-forwarded-for".to_string()),
                ("operation".to_string(), "x-op".to_string()),
                ("endpoint".to_string(), "x-endpoint".to_string()),
                ("token".to_string(), "Authorization".to_string()),
                ("session".to_string(), "Cookie".to_string()),
                ("missing".to_string(), "x-missing".to_string()),
            ],
        );
        let extras = resolve_header_extras(&cfg, |header| match header {
            "x-forwarded-for" => Some("203.0.113.10".to_string()),
            "x-op" => Some("spoofed".to_string()),
            "x-endpoint" => Some("spoofed".to_string()),
            "authorization" => Some("Bearer secret".to_string()),
            "cookie" => Some("sid=abc".to_string()),
            _ => None,
        });
        assert_eq!(extras, vec![("ip".to_string(), "203.0.113.10".to_string())]);
    }

    #[test]
    fn header_extras_appear_on_lines() {
        let extras = vec![("ip".to_string(), "203.0.113.10".to_string())];
        let records = [AccessRecord::new(json!({}))];
        let objects = build_access_objects(
            &config(),
            TRANSPORT_REST,
            &target("GET /x"),
            &extras,
            &records,
            200,
            None,
        );
        assert_eq!(objects[0]["ip"], json!("203.0.113.10"));
    }

    #[test]
    fn access_response_skips_absent_detail() {
        let response = AccessResponse {
            status: 204,
            detail: None,
        };
        let value = serde_json::to_value(response).unwrap();
        assert_eq!(value, json!({"status": 204}));
    }

    #[test]
    fn structured_line_has_published_key_order() {
        let target = AccessTarget {
            operation: Some(operations::AUTHORIZATION_BATCH),
            endpoint: "POST /batch".to_string(),
        };
        let extras = vec![("ip".to_string(), "203.0.113.10".to_string())];
        let records = [
            AccessRecord {
                params: json!({"id": "1", "note": "a\nb"}),
                detail: Some(json!({"decision": "allow"})),
            },
            AccessRecord::new(json!({"id": "2"})),
        ];
        let lines: Vec<String> = access_lines(
            &config(),
            TRANSPORT_REST,
            &target,
            &extras,
            &records,
            200,
            None,
        )
        .iter()
        .map(|line| serde_json::to_string(line).unwrap())
        .collect();
        assert_eq!(
            lines,
            [
                r#"{"transport":"REST","operation":"authorization_batch","endpoint":"POST /batch","ip":"203.0.113.10","request":{"index":0,"params":{"id":"1","note":"a\nb"}},"response":{"status":200,"detail":{"decision":"allow"}}}"#,
                r#"{"transport":"REST","operation":"authorization_batch","endpoint":"POST /batch","ip":"203.0.113.10","request":{"index":1,"params":{"id":"2"}},"response":{"status":200}}"#,
            ]
        );
    }

    #[test]
    fn call_level_line_without_operation_omits_operation_and_request() {
        let target = target("/unknown.Service/Method");
        let failure = message_detail("unknown");
        let line = access_lines(
            &config(),
            TRANSPORT_GRPC,
            &target,
            &[],
            &[],
            12,
            Some(&failure),
        );
        assert_eq!(
            serde_json::to_string(&line[0]).unwrap(),
            r#"{"transport":"gRPC","endpoint":"/unknown.Service/Method","response":{"status":12,"detail":{"message":"unknown"}}}"#
        );
    }

    fn build_access_objects(
        config: &AccessLogConfig,
        transport: &str,
        target: &AccessTarget,
        header_extras: &[(String, String)],
        records: &[AccessRecord],
        status: u16,
        failure: Option<&Value>,
    ) -> Vec<Value> {
        access_lines(
            config,
            transport,
            target,
            header_extras,
            records,
            status,
            failure,
        )
        .iter()
        .map(|line| serde_json::to_value(line).unwrap())
        .collect()
    }

    fn scope<R>(config: AccessLogConfig, body: impl FnOnce() -> R) -> R {
        let state = AccessLogState::new(target("GET /x"), Vec::new(), Arc::new(config));
        ACCESS.sync_scope(RefCell::new(state), body)
    }

    fn snapshot() -> Vec<Value> {
        with_access(|state| {
            apply_call_detail(state);
            build_access_objects(
                &state.config,
                TRANSPORT_REST,
                &state.target,
                &state.header_extras,
                &state.records,
                200,
                state.failure.as_ref(),
            )
        })
        .unwrap_or_default()
    }

    #[test]
    fn handle_records_params_and_detail_in_scope() {
        let objects = scope(config(), || {
            AccessLog.params(json!({"id": "1"}));
            AccessLog.detail(json!({"item_count": 3}));
            assert!(AccessLog.is_enabled());
            snapshot()
        });
        assert_eq!(objects.len(), 1);
        assert_eq!(objects[0]["request"]["params"], json!({"id": "1"}));
        assert_eq!(objects[0]["response"]["detail"], json!({"item_count": 3}));
    }

    #[test]
    fn handle_is_noop_and_disabled_outside_scope() {
        assert!(!AccessLog.is_enabled());
        let mut iterated = false;
        AccessLog.items(std::iter::once_with(|| {
            iterated = true;
            json!({})
        }));
        assert!(!iterated);
    }

    #[test]
    fn deferred_items_keep_recording_order_and_receive_details() {
        let objects = scope(config(), || {
            AccessLog.params(json!({"id": "1"}));
            AccessLog.deferred_items(|| vec![json!({"id": "2"}), json!({"id": "3"})]);
            AccessLog.zip_details([json!({"n": 1}), json!({"n": 2}), json!({"n": 3})]);
            AccessLog.params(json!({"id": "4"}));
            snapshot()
        });
        let params: Vec<&Value> = objects.iter().map(|o| &o["request"]["params"]).collect();
        assert_eq!(
            params,
            [
                &json!({"id": "1"}),
                &json!({"id": "2"}),
                &json!({"id": "3"}),
                &json!({"id": "4"})
            ]
        );
        assert_eq!(objects[2]["response"]["detail"], json!({"n": 3}));
    }

    #[test]
    fn deferred_items_are_built_only_when_emitted() {
        let built = Arc::new(AtomicBool::new(false));
        let records = scope(config(), || {
            let flag = Arc::clone(&built);
            AccessLog.deferred_items(move || {
                flag.store(true, Ordering::SeqCst);
                vec![json!({"id": "1"})]
            });
            let before_emit = built.load(Ordering::SeqCst);
            emit_grpc();
            let count = with_access(|state| state.records.len());
            (before_emit, count)
        });
        assert_eq!(records, (false, Some(1)));
        assert!(built.load(Ordering::SeqCst));
    }

    #[test]
    fn deferred_items_are_dropped_unbuilt_outside_scope() {
        let built = Arc::new(AtomicBool::new(false));
        let flag = Arc::clone(&built);
        AccessLog.deferred_items(move || {
            flag.store(true, Ordering::SeqCst);
            Vec::new()
        });
        assert!(!built.load(Ordering::SeqCst));
    }

    #[test]
    fn fail_records_message_and_overrides_lines() {
        let objects = scope(config(), || {
            AccessLog.params(json!({"id": "1"}));
            let (status, body) = AccessLog.fail(StatusCode::NOT_FOUND, "missing");
            assert_eq!(status, StatusCode::NOT_FOUND);
            assert_eq!(body, "missing");
            snapshot()
        });
        assert_eq!(
            objects[0]["response"]["detail"],
            json!({"message": "missing"})
        );
    }

    #[test]
    fn grpc_emit_injects_code_on_success() {
        let records = scope(config(), || {
            AccessLog.params(json!({"id": "1"}));
            AccessLog.detail(json!({"decision": "allow"}));
            emit_grpc();
            with_access(|state| state.records[0].detail.clone()).flatten()
        });
        assert_eq!(records, Some(json!({"decision": "allow", "code": "OK"})));
    }

    #[test]
    fn record_failure_sets_only_when_absent() {
        let objects = scope(config(), || {
            AccessLog.record_failure("boom");
            AccessLog.record_failure("later");
            snapshot()
        });
        assert_eq!(objects[0]["response"]["detail"], json!({"message": "boom"}));
        assert!(objects[0].get("request").is_none());
    }

    #[test]
    fn record_grpc_outcome_sets_only_when_absent_and_drops_empty_message() {
        scope(config(), || {
            AccessLog.record_grpc_outcome(16, Some("denied".to_string()));
            AccessLog.record_grpc_outcome(0, None);
            with_access(|state| assert_eq!(state.outcome, Some((16, Some("denied".to_string())))));
        });
        scope(config(), || {
            AccessLog.record_grpc_outcome(12, Some(String::new()));
            with_access(|state| assert_eq!(state.outcome, Some((12, None))));
        });
    }

    #[test]
    fn no_operation_lists_log_every_operation() {
        let config = parse_config(true, &[]).unwrap();
        assert_eq!(config.operations, OperationFilter::All);
        assert!(config.logs(Some(operations::GET_POLICY)));
        assert!(config.logs(None));
    }

    fn parse_config(enabled: bool, args: &[&str]) -> Result<AccessLogConfig, String> {
        use clap::Parser;

        #[derive(Parser)]
        struct Cli {
            #[command(flatten)]
            access_log: AccessLogArgs,
        }

        let enabled = format!("--access-log-enabled={enabled}");
        let args = ["permission-service", enabled.as_str()]
            .into_iter()
            .chain(args.iter().copied());
        Cli::parse_from(args).access_log.config(false)
    }

    #[test]
    fn include_list_logs_only_listed_and_unmatched_operations() {
        let config = parse_config(
            true,
            &["--access-log-include-operations=authorization,authorization_batch"],
        )
        .unwrap();
        assert_eq!(
            config.operations,
            OperationFilter::Include(vec![
                operations::AUTHORIZATION,
                operations::AUTHORIZATION_BATCH
            ])
        );
        assert!(config.logs(Some(operations::AUTHORIZATION)));
        assert!(config.logs(Some(operations::AUTHORIZATION_BATCH)));
        assert!(!config.logs(Some(operations::LIST_POLICIES)));
        assert!(config.logs(None));
    }

    #[test]
    fn exclude_list_drops_listed_operations_only() {
        let config = parse_config(
            true,
            &["--access-log-exclude-operations= list_services , ,get_service"],
        )
        .unwrap();
        assert_eq!(
            config.operations,
            OperationFilter::Exclude(vec![operations::LIST_SERVICES, operations::GET_SERVICE])
        );
        assert!(!config.logs(Some(operations::LIST_SERVICES)));
        assert!(!config.logs(Some(operations::GET_SERVICE)));
        assert!(config.logs(Some(operations::PUT_SERVICE)));
        assert!(config.logs(None));
    }

    #[test]
    fn empty_operation_list_value_is_no_list() {
        let config = parse_config(
            true,
            &[
                "--access-log-include-operations=",
                "--access-log-exclude-operations=",
            ],
        )
        .unwrap();
        assert_eq!(config.operations, OperationFilter::All);
    }

    #[test]
    fn unknown_operation_is_rejected_with_its_name() {
        let err = parse_config(
            true,
            &["--access-log-exclude-operations=list_services,health"],
        )
        .unwrap_err();
        assert!(err.contains("'health'"), "{err}");
        assert!(err.contains("ACCESS_LOG_EXCLUDE_OPERATIONS"), "{err}");
    }

    #[test]
    fn operation_names_match_case_sensitively() {
        let err =
            parse_config(true, &["--access-log-include-operations=Authorization"]).unwrap_err();
        assert!(err.contains("'Authorization'"), "{err}");
    }

    #[test]
    fn both_operation_lists_are_rejected() {
        let err = parse_config(
            true,
            &[
                "--access-log-include-operations=authorization",
                "--access-log-exclude-operations=list_policies",
            ],
        )
        .unwrap_err();
        assert!(err.contains("must not both be set"), "{err}");
    }

    #[test]
    fn operation_filter_is_ignored_when_disabled() {
        let config = parse_config(
            false,
            &[
                "--access-log-include-operations=unknown",
                "--access-log-exclude-operations=list_policies",
            ],
        )
        .unwrap();
        assert_eq!(config.operations, OperationFilter::All);
        assert!(!config.logs(Some(operations::LIST_POLICIES)));
    }

    #[test]
    fn disabled_logs_nothing() {
        let mut config = config();
        config.enabled = false;
        assert!(!config.logs(Some(operations::AUTHORIZATION)));
        assert!(!config.logs(None));
    }

    #[test]
    fn operation_names_are_unique_and_comma_free() {
        let unique: std::collections::BTreeSet<_> = operations::ALL.iter().collect();
        assert_eq!(unique.len(), operations::ALL.len());
        assert!(operations::ALL.iter().all(|name| !name.contains(',')));
    }
}
