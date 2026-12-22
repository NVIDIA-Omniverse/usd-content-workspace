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

use serde_json::{Map, Value};

/// API access logger. Emits one structured record per business REST/gRPC call
/// when enabled, following the access-log record contract. Disabled by default;
/// every emit method is a no-op until enabled, and for calls whose operation
/// the operation filter drops.
pub struct AccessLog {
    enabled: bool,
    headers: Vec<(String, String)>,
    filter: OperationFilter,
}

impl AccessLog {
    /// `headers` maps access-record field name to a lowercased request header
    /// name. Credential and reserved-field entries are expected to have already
    /// been dropped by configuration parsing.
    pub fn new(enabled: bool, headers: Vec<(String, String)>, filter: OperationFilter) -> Self {
        Self {
            enabled,
            headers,
            filter,
        }
    }

    pub fn is_enabled(&self) -> bool {
        self.enabled
    }

    /// Whether a call produces an access record. A call that resolves to no
    /// operation is always logged while logging is enabled, so unknown and
    /// probing requests stay auditable under any filter.
    pub fn logs(&self, operation: Option<Operation>) -> bool {
        self.enabled && operation.is_none_or(|operation| self.filter.keeps(operation))
    }

    /// Emits a record for a REST call. Skipped when disabled or when the
    /// operation filter drops the call. A combined record carries
    /// `request.params` (`params` = `Some`); a call-level record for a request
    /// rejected before a handler omits `request` entirely (`params` = `None`).
    /// `operation` is `None` for a request that resolved to no business
    /// operation.
    pub fn emit_rest(
        &self,
        header_fields: Vec<(String, String)>,
        operation: Option<Operation>,
        endpoint: String,
        params: Option<Map<String, Value>>,
        status: u16,
        detail: Map<String, Value>,
    ) {
        if !self.logs(operation) {
            return;
        }
        self.emit(build_record(
            Transport::Rest,
            header_fields,
            operation,
            endpoint,
            params,
            i64::from(status),
            detail,
        ));
    }

    /// Emits a combined record for a unary gRPC call. Skipped when disabled or
    /// when the operation filter drops the call. `item_count` is added to the
    /// success detail for list RPCs.
    pub fn emit_grpc<T>(
        &self,
        header_fields: Vec<(String, String)>,
        operation: Operation,
        endpoint: String,
        params: Map<String, Value>,
        item_count: Option<usize>,
        result: &Result<tonic::Response<T>, tonic::Status>,
    ) {
        if !self.logs(Some(operation)) {
            return;
        }
        let code = match result {
            Ok(_) => tonic::Code::Ok,
            Err(status) => status.code(),
        };

        let mut detail = Map::new();
        detail.insert("code".to_owned(), Value::from(code_name(code)));
        if let (Ok(_), Some(count)) = (result, item_count) {
            detail.insert("item_count".to_owned(), Value::from(count));
        }
        if let Err(status) = result {
            let message = status.message();
            if !message.is_empty() {
                detail.insert("message".to_owned(), Value::from(message));
            }
        }

        self.emit(build_record(
            Transport::Grpc,
            header_fields,
            Some(operation),
            endpoint,
            Some(params),
            i64::from(code as i32),
            detail,
        ));
    }

    /// Emits a call-level record for a gRPC request rejected before a handler
    /// runs (an unknown method, or a request whose payload failed to decode).
    /// Skipped when disabled or when the operation filter drops the call.
    /// `request` is omitted since no input was parsed into operation fields.
    /// `operation` is `None` for an unknown method.
    pub fn emit_grpc_call_level(
        &self,
        header_fields: Vec<(String, String)>,
        operation: Option<Operation>,
        endpoint: String,
        code: tonic::Code,
        message: &str,
    ) {
        if !self.logs(operation) {
            return;
        }
        let mut detail = Map::new();
        detail.insert("code".to_owned(), Value::from(code_name(code)));
        if !message.is_empty() {
            detail.insert("message".to_owned(), Value::from(message));
        }
        self.emit(build_record(
            Transport::Grpc,
            header_fields,
            operation,
            endpoint,
            None,
            i64::from(code as i32),
            detail,
        ));
    }

    /// Selects the configured header fields from incoming REST headers.
    pub fn header_fields_http(&self, headers: &http::HeaderMap) -> Vec<(String, String)> {
        self.headers
            .iter()
            .filter_map(|(field, header)| {
                header_value(headers.get(header)?.to_str().ok()).map(|value| (field.clone(), value))
            })
            .collect()
    }

    /// Selects the configured header fields from incoming gRPC metadata.
    pub fn header_fields_grpc(
        &self,
        metadata: &tonic::metadata::MetadataMap,
    ) -> Vec<(String, String)> {
        self.headers
            .iter()
            .filter_map(|(field, header)| {
                let value = metadata.get(header.as_str()).and_then(|v| v.to_str().ok());
                header_value(value).map(|value| (field.clone(), value))
            })
            .collect()
    }

    /// Emits one access record as a `tracing` event on the `access` target. The
    /// record is carried in the `access` field and rendered by the access-log
    /// formatter (`crate::telemetry`); the enclosing envelope carries
    /// `type: "access"`.
    fn emit(&self, access: Value) {
        tracing::info!(target: "access", r#type = "access", access = %access);
    }
}

/// Selects which operations produce access records: every operation, only the
/// listed ones, or every operation except the listed ones.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub enum OperationFilter {
    #[default]
    All,
    Include(Vec<Operation>),
    Exclude(Vec<Operation>),
}

impl OperationFilter {
    fn keeps(&self, operation: Operation) -> bool {
        match self {
            Self::All => true,
            Self::Include(operations) => operations.contains(&operation),
            Self::Exclude(operations) => !operations.contains(&operation),
        }
    }
}

fn header_value(raw: Option<&str>) -> Option<String> {
    let value = raw?.trim();
    if value.is_empty() {
        None
    } else {
        Some(value.to_owned())
    }
}

#[derive(Clone, Copy)]
enum Transport {
    Rest,
    Grpc,
}

impl Transport {
    fn as_str(self) -> &'static str {
        match self {
            Self::Rest => "REST",
            Self::Grpc => "gRPC",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Operation {
    GetCurrentUser,
    ListUsers,
    GetUser,
    ListUserGroups,
    GetUserGroup,
    ListGroups,
    GetGroup,
    ListGroupMembers,
    GetGroupMember,
}

impl Operation {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::GetCurrentUser => "getCurrentUser",
            Self::ListUsers => "listUsers",
            Self::GetUser => "getUser",
            Self::ListUserGroups => "listUserGroups",
            Self::GetUserGroup => "getUserGroup",
            Self::ListGroups => "listGroups",
            Self::GetGroup => "getGroup",
            Self::ListGroupMembers => "listGroupMembers",
            Self::GetGroupMember => "getGroupMember",
        }
    }

    /// Resolves a published operation name, matched exactly, including letter
    /// case.
    pub fn from_name(name: &str) -> Option<Self> {
        Self::ALL
            .into_iter()
            .find(|operation| operation.as_str() == name)
    }

    /// Every published operation, in the order of the logged-operations table
    /// of the service documentation.
    pub const ALL: [Operation; 9] = [
        Self::GetCurrentUser,
        Self::ListUsers,
        Self::GetUser,
        Self::ListUserGroups,
        Self::GetUserGroup,
        Self::ListGroups,
        Self::GetGroup,
        Self::ListGroupMembers,
        Self::GetGroupMember,
    ];
}

/// Builds the `access` object of a record. The result is the value logged under
/// the `access` field; the enclosing envelope carries `type: "access"`. When
/// `params` is `None` the record is call-level and `request` is omitted. When
/// `operation` is `None` the field is omitted.
fn build_record(
    transport: Transport,
    header_fields: Vec<(String, String)>,
    operation: Option<Operation>,
    endpoint: String,
    params: Option<Map<String, Value>>,
    status: i64,
    detail: Map<String, Value>,
) -> Value {
    let mut access = Map::new();
    access.insert("transport".to_owned(), Value::from(transport.as_str()));
    for (field, value) in header_fields {
        access.insert(field, Value::from(value));
    }
    if let Some(operation) = operation {
        access.insert("operation".to_owned(), Value::from(operation.as_str()));
    }
    access.insert("endpoint".to_owned(), Value::from(endpoint));

    if let Some(params) = params {
        let mut request = Map::new();
        request.insert("params".to_owned(), Value::Object(params));
        access.insert("request".to_owned(), Value::Object(request));
    }

    let mut response = Map::new();
    response.insert("status".to_owned(), Value::from(status));
    if !detail.is_empty() {
        response.insert("detail".to_owned(), Value::Object(detail));
    }
    access.insert("response".to_owned(), Value::Object(response));

    Value::Object(access)
}

fn code_name(code: tonic::Code) -> &'static str {
    use tonic::Code;
    match code {
        Code::Ok => "OK",
        Code::Cancelled => "CANCELLED",
        Code::Unknown => "UNKNOWN",
        Code::InvalidArgument => "INVALID_ARGUMENT",
        Code::DeadlineExceeded => "DEADLINE_EXCEEDED",
        Code::NotFound => "NOT_FOUND",
        Code::AlreadyExists => "ALREADY_EXISTS",
        Code::PermissionDenied => "PERMISSION_DENIED",
        Code::ResourceExhausted => "RESOURCE_EXHAUSTED",
        Code::FailedPrecondition => "FAILED_PRECONDITION",
        Code::Aborted => "ABORTED",
        Code::OutOfRange => "OUT_OF_RANGE",
        Code::Unimplemented => "UNIMPLEMENTED",
        Code::Internal => "INTERNAL",
        Code::Unavailable => "UNAVAILABLE",
        Code::DataLoss => "DATA_LOSS",
        Code::Unauthenticated => "UNAUTHENTICATED",
    }
}

/// Whether a matched REST route template is a business operation whose record
/// carries `request.params`. Business operations live under `/api/`.
pub fn is_business_route(route_template: &str) -> bool {
    route_template.starts_with("/api/")
}

/// Whether a matched REST route is an infrastructure endpoint that must never
/// be logged, even on failure (health and readiness probes).
pub fn is_infra_route(route_template: &str) -> bool {
    matches!(route_template, "/healthz" | "/readyz")
}

/// `HEAD` is served by the `GET` routes.
pub fn rest_operation(method: &http::Method, route_template: &str) -> Option<Operation> {
    if !matches!(*method, http::Method::GET | http::Method::HEAD) {
        return None;
    }
    let (version, route) = route_template.strip_prefix("/api/")?.split_once('/')?;
    if !crate::api::REST_API_VERSIONS.contains(&version) {
        return None;
    }
    match route {
        "users/me" => Some(Operation::GetCurrentUser),
        "users" => Some(Operation::ListUsers),
        "users/{userId}" => Some(Operation::GetUser),
        "users/{userId}/groups" => Some(Operation::ListUserGroups),
        "users/{userId}/groups/{groupId}" => Some(Operation::GetUserGroup),
        "groups" => Some(Operation::ListGroups),
        "groups/{groupId}" => Some(Operation::GetGroup),
        "groups/{groupId}/users" => Some(Operation::ListGroupMembers),
        "groups/{groupId}/users/{userId}" => Some(Operation::GetGroupMember),
        _ => None,
    }
}

/// Extracts `request.params` for a REST call from the matched route template
/// (path parameters) and the request URI (whitelisted query parameters).
pub fn rest_params(route_template: &str, uri: &http::Uri) -> Map<String, Value> {
    let mut params = Map::new();
    for (key, value) in path_params(route_template, uri.path()) {
        params.insert(key, Value::from(value));
    }
    for (key, value) in query_params(uri.query()) {
        params.entry(key).or_insert(Value::from(value));
    }
    params
}

fn path_params(route_template: &str, uri_path: &str) -> Vec<(String, String)> {
    route_template
        .split('/')
        .zip(uri_path.split('/'))
        .filter_map(|(template, actual)| {
            let placeholder = template.strip_prefix('{')?.strip_suffix('}')?;
            let value = actual.trim();
            if value.is_empty() {
                return None;
            }
            Some((path_param_key(placeholder).to_owned(), value.to_owned()))
        })
        .collect()
}

fn path_param_key(placeholder: &str) -> &'static str {
    match placeholder {
        "userId" => "user_id",
        "groupId" => "group_id",
        _ => "id",
    }
}

fn query_params(query: Option<&str>) -> Vec<(String, String)> {
    let Some(query) = query else {
        return Vec::new();
    };
    query
        .split('&')
        .filter_map(|pair| {
            let (key, value) = pair.split_once('=')?;
            if !REST_QUERY_PARAMS.contains(&key) {
                return None;
            }
            let value = value.trim();
            if value.is_empty() {
                return None;
            }
            Some((key.to_owned(), value.to_owned()))
        })
        .collect()
}

const REST_QUERY_PARAMS: [&str; 4] = ["email", "display_name", "limit", "cursor"];

pub fn grpc_operation(method_path: &str) -> Option<Operation> {
    let (service, method) = method_path.strip_prefix('/')?.split_once('/')?;
    if !crate::grpc::proto::USER_INFO_SERVICE_NAMES.contains(&service) {
        return None;
    }
    match method {
        "GetCurrentUser" => Some(Operation::GetCurrentUser),
        "ListUsers" => Some(Operation::ListUsers),
        "GetUser" => Some(Operation::GetUser),
        "ListUserGroups" => Some(Operation::ListUserGroups),
        "GetUserGroup" => Some(Operation::GetUserGroup),
        "ListGroups" => Some(Operation::ListGroups),
        "GetGroup" => Some(Operation::GetGroup),
        "ListGroupMembers" => Some(Operation::ListGroupMembers),
        "GetGroupMember" => Some(Operation::GetGroupMember),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn logger() -> AccessLog {
        AccessLog::new(
            true,
            vec![
                ("ip".to_owned(), "x-forwarded-for".to_owned()),
                ("ua".to_owned(), "user-agent".to_owned()),
            ],
            OperationFilter::All,
        )
    }

    #[test]
    fn all_filter_logs_every_call() {
        let log = AccessLog::new(true, Vec::new(), OperationFilter::All);
        for operation in Operation::ALL {
            assert!(log.logs(Some(operation)), "{}", operation.as_str());
        }
        assert!(log.logs(None));
    }

    #[test]
    fn include_filter_logs_listed_and_unmatched_calls_only() {
        let log = AccessLog::new(
            true,
            Vec::new(),
            OperationFilter::Include(vec![Operation::GetUser, Operation::ListGroups]),
        );
        assert!(log.logs(Some(Operation::GetUser)));
        assert!(log.logs(Some(Operation::ListGroups)));
        assert!(!log.logs(Some(Operation::ListUsers)));
        assert!(!log.logs(Some(Operation::GetCurrentUser)));
        assert!(log.logs(None));
    }

    #[test]
    fn exclude_filter_drops_listed_calls_only() {
        let log = AccessLog::new(
            true,
            Vec::new(),
            OperationFilter::Exclude(vec![Operation::ListUsers]),
        );
        assert!(!log.logs(Some(Operation::ListUsers)));
        assert!(log.logs(Some(Operation::GetUser)));
        assert!(log.logs(Some(Operation::GetCurrentUser)));
        assert!(log.logs(None));
    }

    #[test]
    fn disabled_logs_nothing() {
        let log = AccessLog::new(false, Vec::new(), OperationFilter::All);
        assert!(!log.logs(None));
        for operation in Operation::ALL {
            assert!(!log.logs(Some(operation)), "{}", operation.as_str());
        }
    }

    #[test]
    fn operation_from_name_round_trips_every_operation() {
        for operation in Operation::ALL {
            assert_eq!(Operation::from_name(operation.as_str()), Some(operation));
        }
    }

    #[test]
    fn operation_from_name_matches_case_sensitively() {
        assert_eq!(Operation::from_name("GetUser"), None);
        assert_eq!(Operation::from_name("getuser"), None);
        assert_eq!(Operation::from_name(" getUser"), None);
        assert_eq!(Operation::from_name(""), None);
    }

    #[test]
    fn operation_names_are_unique_and_comma_free() {
        let names: std::collections::BTreeSet<&str> =
            Operation::ALL.into_iter().map(Operation::as_str).collect();
        assert_eq!(names.len(), Operation::ALL.len());
        assert!(names.iter().all(|name| !name.contains(',')), "{names:?}");
    }

    #[test]
    fn every_operation_is_served_by_a_rest_route_and_a_grpc_method() {
        for operation in Operation::ALL {
            assert!(
                REST_ROUTE_OPERATIONS.iter().any(|(_, o)| *o == operation),
                "{} has no REST route",
                operation.as_str()
            );
            assert!(
                GRPC_METHOD_OPERATIONS.iter().any(|(_, o)| *o == operation),
                "{} has no gRPC method",
                operation.as_str()
            );
        }
        assert_eq!(REST_ROUTE_OPERATIONS.len(), Operation::ALL.len());
        assert_eq!(GRPC_METHOD_OPERATIONS.len(), Operation::ALL.len());
    }

    #[test]
    fn is_business_route_excludes_infrastructure() {
        assert!(is_business_route("/api/v1beta/users"));
        assert!(is_business_route("/api/v1beta/users/{userId}"));
        assert!(!is_business_route("/healthz"));
        assert!(!is_business_route("/readyz"));
    }

    #[test]
    fn rest_params_extracts_path_and_query() {
        let uri: http::Uri = "/api/v1beta/groups/g-1/users?email=a@b.com&limit=5&secret=x"
            .parse()
            .unwrap();
        let params = rest_params("/api/v1beta/groups/{groupId}/users", &uri);
        assert_eq!(params.get("group_id"), Some(&Value::from("g-1")));
        assert_eq!(params.get("email"), Some(&Value::from("a@b.com")));
        assert_eq!(params.get("limit"), Some(&Value::from("5")));
        assert_eq!(params.get("secret"), None);
    }

    #[test]
    fn rest_params_for_users_me_is_empty() {
        let uri: http::Uri = "/api/v1beta/users/me".parse().unwrap();
        assert!(rest_params("/api/v1beta/users/me", &uri).is_empty());
    }

    #[test]
    fn header_fields_http_skips_missing_and_empty() {
        let mut headers = http::HeaderMap::new();
        headers.insert("x-forwarded-for", "203.0.113.10".parse().unwrap());
        headers.insert("user-agent", "".parse().unwrap());
        let fields = logger().header_fields_http(&headers);
        assert_eq!(fields, vec![("ip".to_owned(), "203.0.113.10".to_owned())]);
    }

    #[test]
    fn rest_operation_maps_every_route_for_every_served_version() {
        for version in crate::api::REST_API_VERSIONS {
            for (route, expected) in REST_ROUTE_OPERATIONS {
                let template = format!("/api/{version}{route}");
                assert_eq!(
                    rest_operation(&http::Method::GET, &template),
                    Some(expected),
                    "{template}"
                );
                assert_eq!(
                    rest_operation(&http::Method::HEAD, &template),
                    Some(expected),
                    "HEAD {template}"
                );
            }
        }
    }

    const REST_ROUTE_OPERATIONS: [(&str, Operation); 9] = [
        ("/users/me", Operation::GetCurrentUser),
        ("/users", Operation::ListUsers),
        ("/users/{userId}", Operation::GetUser),
        ("/users/{userId}/groups", Operation::ListUserGroups),
        ("/users/{userId}/groups/{groupId}", Operation::GetUserGroup),
        ("/groups", Operation::ListGroups),
        ("/groups/{groupId}", Operation::GetGroup),
        ("/groups/{groupId}/users", Operation::ListGroupMembers),
        (
            "/groups/{groupId}/users/{userId}",
            Operation::GetGroupMember,
        ),
    ];

    #[test]
    fn rest_operation_ignores_other_methods_versions_and_routes() {
        assert_eq!(
            rest_operation(&http::Method::POST, "/api/v1beta/users"),
            None
        );
        assert_eq!(rest_operation(&http::Method::GET, "/api/v1/users"), None);
        assert_eq!(rest_operation(&http::Method::GET, "/api/v1beta/nope"), None);
        assert_eq!(rest_operation(&http::Method::GET, "/users"), None);
        assert_eq!(rest_operation(&http::Method::GET, "/healthz"), None);
    }

    #[test]
    fn operation_names_match_openapi_operation_ids() {
        for spec in [
            include_str!("../../../../openapi.yaml"),
            include_str!("../../../../openapi-v1alpha.yaml"),
        ] {
            let operations = openapi_get_operations(spec);
            assert_eq!(operations.len(), REST_ROUTE_OPERATIONS.len());
            for (path, operation_id) in operations {
                assert_eq!(
                    rest_operation(&http::Method::GET, &path).map(Operation::as_str),
                    Some(operation_id.as_str()),
                    "{path}"
                );
            }
        }
    }

    fn openapi_get_operations(spec: &str) -> Vec<(String, String)> {
        let mut operations = Vec::new();
        let mut path = None;
        let mut in_get = false;
        for line in spec.lines() {
            if let Some(p) = line
                .strip_prefix("  /")
                .and_then(|rest| rest.strip_suffix(':'))
            {
                path = Some(format!("/{p}"));
                in_get = false;
            } else if line == "    get:" {
                in_get = true;
            } else if let Some(id) = line.strip_prefix("      operationId: ")
                && in_get
                && let Some(p) = &path
            {
                operations.push((p.clone(), id.trim().to_owned()));
            }
        }
        operations
    }

    #[test]
    fn grpc_operation_maps_every_method_for_every_served_version() {
        for service in crate::grpc::proto::USER_INFO_SERVICE_NAMES {
            for (method, expected) in GRPC_METHOD_OPERATIONS {
                let path = format!("/{service}/{method}");
                assert_eq!(grpc_operation(&path), Some(expected), "{path}");
            }
        }
    }

    const GRPC_METHOD_OPERATIONS: [(&str, Operation); 9] = [
        ("GetCurrentUser", Operation::GetCurrentUser),
        ("ListUsers", Operation::ListUsers),
        ("GetUser", Operation::GetUser),
        ("ListUserGroups", Operation::ListUserGroups),
        ("GetUserGroup", Operation::GetUserGroup),
        ("ListGroups", Operation::ListGroups),
        ("GetGroup", Operation::GetGroup),
        ("ListGroupMembers", Operation::ListGroupMembers),
        ("GetGroupMember", Operation::GetGroupMember),
    ];

    #[test]
    fn grpc_operation_ignores_unknown_methods_and_services() {
        assert_eq!(
            grpc_operation("/nvidia.omniverse.userinfo.v1beta.UserInfoService/DeleteUser"),
            None
        );
        assert_eq!(grpc_operation("/unknown.Service/GetUser"), None);
        assert_eq!(grpc_operation("/grpc.health.v1.Health/Check"), None);
        assert_eq!(grpc_operation("GetUser"), None);
    }

    #[test]
    fn build_record_get_has_no_detail() {
        let mut params = Map::new();
        params.insert("user_id".to_owned(), Value::from("u-1"));
        let record = build_record(
            Transport::Rest,
            vec![("ip".to_owned(), "203.0.113.10".to_owned())],
            Some(Operation::GetUser),
            "GET /api/v1beta/users/{userId}".to_owned(),
            Some(params),
            200,
            Map::new(),
        );
        assert_eq!(record["transport"], Value::from("REST"));
        assert_eq!(record["ip"], Value::from("203.0.113.10"));
        assert_eq!(record["operation"], Value::from("getUser"));
        assert_eq!(
            record["endpoint"],
            Value::from("GET /api/v1beta/users/{userId}")
        );
        assert_eq!(record["request"]["params"]["user_id"], Value::from("u-1"));
        assert_eq!(record["response"]["status"], Value::from(200));
        assert!(record["response"].get("detail").is_none());
    }

    #[test]
    fn build_record_list_carries_item_count() {
        let mut detail = Map::new();
        detail.insert("item_count".to_owned(), Value::from(3));
        let record = build_record(
            Transport::Grpc,
            Vec::new(),
            Some(Operation::ListUsers),
            "/nvidia.omniverse.userinfo.v1beta.UserInfoService/ListUsers".to_owned(),
            Some(Map::new()),
            0,
            detail,
        );
        assert_eq!(record["transport"], Value::from("gRPC"));
        assert_eq!(record["operation"], Value::from("listUsers"));
        assert_eq!(record["response"]["status"], Value::from(0));
        assert_eq!(record["response"]["detail"]["item_count"], Value::from(3));
    }

    #[test]
    fn build_record_call_level_omits_request() {
        let mut detail = Map::new();
        detail.insert(
            "message".to_owned(),
            Value::from("missing or invalid authorization"),
        );
        let record = build_record(
            Transport::Rest,
            Vec::new(),
            Some(Operation::ListUsers),
            "GET /api/v1beta/users".to_owned(),
            None,
            401,
            detail,
        );
        assert_eq!(record["transport"], Value::from("REST"));
        assert_eq!(record["operation"], Value::from("listUsers"));
        assert!(record.get("request").is_none());
        assert_eq!(record["response"]["status"], Value::from(401));
        assert_eq!(
            record["response"]["detail"]["message"],
            Value::from("missing or invalid authorization")
        );
    }

    #[test]
    fn build_record_without_operation_keeps_endpoint() {
        let record = build_record(
            Transport::Rest,
            Vec::new(),
            None,
            "GET /no/such/path".to_owned(),
            None,
            404,
            Map::new(),
        );
        assert!(record.get("operation").is_none());
        assert_eq!(record["endpoint"], Value::from("GET /no/such/path"));
    }

    #[test]
    fn build_record_orders_operation_before_endpoint() {
        let record = build_record(
            Transport::Rest,
            vec![("ip".to_owned(), "203.0.113.10".to_owned())],
            Some(Operation::GetUser),
            "GET /api/v1beta/users/{userId}".to_owned(),
            Some(Map::new()),
            200,
            Map::new(),
        );
        let keys: Vec<&str> = record
            .as_object()
            .expect("record is an object")
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(
            keys,
            [
                "transport",
                "ip",
                "operation",
                "endpoint",
                "request",
                "response"
            ]
        );
    }

    #[test]
    fn is_infra_route_matches_probes_only() {
        assert!(is_infra_route("/healthz"));
        assert!(is_infra_route("/readyz"));
        assert!(!is_infra_route("/api/v1beta/users"));
        assert!(!is_infra_route("/nope"));
    }

    #[test]
    fn code_name_matches_status_names() {
        assert_eq!(code_name(tonic::Code::Ok), "OK");
        assert_eq!(code_name(tonic::Code::NotFound), "NOT_FOUND");
        assert_eq!(
            code_name(tonic::Code::PermissionDenied),
            "PERMISSION_DENIED"
        );
    }
}
