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

use std::sync::Arc;

use serde_json::{Map, Value};
use tonic::{Request, Response, Status};
use tracing::{Instrument, warn};

use crate::metrics;

use crate::access::{AccessLog, Operation};
use crate::config::ForwardHeaders;
use crate::grpc::proto::v1beta as proto;
use crate::grpc::proto::{
    v1alpha::user_info_service_server as v1alpha_server,
    v1beta::user_info_service_server as v1beta_server,
};
use crate::models;
use crate::permission::{
    Action, AuthorizationDecision, PermissionChecker, PermissionError, Resource,
};
use crate::provider::{IdentityProvider, ProviderError};

/// gRPC implementation of the UserInfoService backed by an IdentityProvider.
pub struct UserInfoServiceImpl {
    provider: Arc<dyn IdentityProvider>,
    permission_checker: Option<Arc<PermissionChecker>>,
    access: Arc<AccessLog>,
    forward_headers: Arc<ForwardHeaders>,
}

impl UserInfoServiceImpl {
    pub fn new(
        provider: Arc<dyn IdentityProvider>,
        permission_checker: Option<Arc<PermissionChecker>>,
        access: Arc<AccessLog>,
        forward_headers: Arc<ForwardHeaders>,
    ) -> Self {
        Self {
            provider,
            permission_checker,
            access,
            forward_headers,
        }
    }
}

#[tonic::async_trait]
impl v1beta_server::UserInfoService for UserInfoServiceImpl {
    async fn get_current_user(
        &self,
        request: Request<proto::GetCurrentUserRequest>,
    ) -> Result<Response<proto::GetCurrentUserResponse>, Status> {
        self.get_current_user(v1beta_server::SERVICE_NAME, request)
            .await
    }

    async fn list_users(
        &self,
        request: Request<proto::ListUsersRequest>,
    ) -> Result<Response<proto::ListUsersResponse>, Status> {
        self.list_users(v1beta_server::SERVICE_NAME, request).await
    }

    async fn get_user(
        &self,
        request: Request<proto::GetUserRequest>,
    ) -> Result<Response<proto::GetUserResponse>, Status> {
        self.get_user(v1beta_server::SERVICE_NAME, request).await
    }

    async fn list_groups(
        &self,
        request: Request<proto::ListGroupsRequest>,
    ) -> Result<Response<proto::ListGroupsResponse>, Status> {
        self.list_groups(v1beta_server::SERVICE_NAME, request).await
    }

    async fn get_group(
        &self,
        request: Request<proto::GetGroupRequest>,
    ) -> Result<Response<proto::GetGroupResponse>, Status> {
        self.get_group(v1beta_server::SERVICE_NAME, request).await
    }

    async fn list_group_members(
        &self,
        request: Request<proto::ListGroupMembersRequest>,
    ) -> Result<Response<proto::ListGroupMembersResponse>, Status> {
        self.list_group_members(v1beta_server::SERVICE_NAME, request)
            .await
    }

    async fn list_user_groups(
        &self,
        request: Request<proto::ListUserGroupsRequest>,
    ) -> Result<Response<proto::ListUserGroupsResponse>, Status> {
        self.list_user_groups(v1beta_server::SERVICE_NAME, request)
            .await
    }

    async fn get_user_group(
        &self,
        request: Request<proto::GetUserGroupRequest>,
    ) -> Result<Response<proto::GetUserGroupResponse>, Status> {
        self.get_user_group(v1beta_server::SERVICE_NAME, request)
            .await
    }

    async fn get_group_member(
        &self,
        request: Request<proto::GetGroupMemberRequest>,
    ) -> Result<Response<proto::GetGroupMemberResponse>, Status> {
        self.get_group_member(v1beta_server::SERVICE_NAME, request)
            .await
    }
}

#[tonic::async_trait]
impl v1alpha_server::UserInfoService for UserInfoServiceImpl {
    async fn get_current_user(
        &self,
        request: Request<proto::GetCurrentUserRequest>,
    ) -> Result<Response<proto::GetCurrentUserResponse>, Status> {
        self.get_current_user(v1alpha_server::SERVICE_NAME, request)
            .await
    }

    async fn list_users(
        &self,
        request: Request<proto::ListUsersRequest>,
    ) -> Result<Response<proto::ListUsersResponse>, Status> {
        self.list_users(v1alpha_server::SERVICE_NAME, request).await
    }

    async fn get_user(
        &self,
        request: Request<proto::GetUserRequest>,
    ) -> Result<Response<proto::GetUserResponse>, Status> {
        self.get_user(v1alpha_server::SERVICE_NAME, request).await
    }

    async fn list_groups(
        &self,
        request: Request<proto::ListGroupsRequest>,
    ) -> Result<Response<proto::ListGroupsResponse>, Status> {
        self.list_groups(v1alpha_server::SERVICE_NAME, request)
            .await
    }

    async fn get_group(
        &self,
        request: Request<proto::GetGroupRequest>,
    ) -> Result<Response<proto::GetGroupResponse>, Status> {
        self.get_group(v1alpha_server::SERVICE_NAME, request).await
    }

    async fn list_group_members(
        &self,
        request: Request<proto::ListGroupMembersRequest>,
    ) -> Result<Response<proto::ListGroupMembersResponse>, Status> {
        self.list_group_members(v1alpha_server::SERVICE_NAME, request)
            .await
    }

    async fn list_user_groups(
        &self,
        request: Request<proto::ListUserGroupsRequest>,
    ) -> Result<Response<proto::ListUserGroupsResponse>, Status> {
        self.list_user_groups(v1alpha_server::SERVICE_NAME, request)
            .await
    }

    async fn get_user_group(
        &self,
        request: Request<proto::GetUserGroupRequest>,
    ) -> Result<Response<proto::GetUserGroupResponse>, Status> {
        self.get_user_group(v1alpha_server::SERVICE_NAME, request)
            .await
    }

    async fn get_group_member(
        &self,
        request: Request<proto::GetGroupMemberRequest>,
    ) -> Result<Response<proto::GetGroupMemberResponse>, Status> {
        self.get_group_member(v1alpha_server::SERVICE_NAME, request)
            .await
    }
}

impl UserInfoServiceImpl {
    async fn get_current_user(
        &self,
        service: &str,
        request: Request<proto::GetCurrentUserRequest>,
    ) -> Result<Response<proto::GetCurrentUserResponse>, Status> {
        let span = crate::telemetry::grpc_span(request.metadata(), "GetCurrentUser");
        let start = std::time::Instant::now();
        let header_fields = self.access.header_fields_grpc(request.metadata());
        let result = async {
            let token = extract_bearer_token(&request)?;
            let user = self.provider.get_me(token).await.map_err(into_status)?;
            Ok(Response::new(proto::GetCurrentUserResponse {
                user: Some(user.into()),
            }))
        }
        .instrument(span)
        .await;
        record_rpc_metrics(service, "GetCurrentUser", &result, start);
        self.access.emit_grpc(
            header_fields,
            Operation::GetCurrentUser,
            endpoint(service, "GetCurrentUser"),
            Map::new(),
            None,
            &result,
        );
        result
    }

    async fn list_users(
        &self,
        service: &str,
        request: Request<proto::ListUsersRequest>,
    ) -> Result<Response<proto::ListUsersResponse>, Status> {
        let span = crate::telemetry::grpc_span(request.metadata(), "ListUsers");
        let start = std::time::Instant::now();
        let header_fields = self.access.header_fields_grpc(request.metadata());
        let params = user_query_params(
            None,
            request.get_ref().email.as_deref(),
            request.get_ref().display_name.as_deref(),
            request.get_ref().page_size,
            &request.get_ref().page_token,
        );
        let result = async {
            self.check_permission(&request, Action::ListUsers, None)
                .await?;
            let token = metadata_bearer_token(&request).map(str::to_owned);
            let extra_headers = self.forward_headers.select_grpc(request.metadata());
            let req = request.into_inner();
            let query = models::UserQuery {
                email: req.email,
                display_name: req.display_name,
                limit: page_size_to_limit(req.page_size),
                cursor: non_empty(req.page_token),
            };
            let page = self
                .provider
                .list_users(&query)
                .await
                .map_err(into_status)?;
            let users = self
                .filter_items(page.items, token.as_deref(), Action::GetUser, extra_headers)
                .await?;
            Ok(Response::new(proto::ListUsersResponse {
                users: users.into_iter().map(Into::into).collect(),
                next_page_token: page.next_cursor.unwrap_or_default(),
            }))
        }
        .instrument(span)
        .await;
        record_rpc_metrics(service, "ListUsers", &result, start);
        let item_count = result.as_ref().ok().map(|r| r.get_ref().users.len());
        self.access.emit_grpc(
            header_fields,
            Operation::ListUsers,
            endpoint(service, "ListUsers"),
            params,
            item_count,
            &result,
        );
        result
    }

    async fn get_user(
        &self,
        service: &str,
        request: Request<proto::GetUserRequest>,
    ) -> Result<Response<proto::GetUserResponse>, Status> {
        let span = crate::telemetry::grpc_span(request.metadata(), "GetUser");
        let start = std::time::Instant::now();
        let header_fields = self.access.header_fields_grpc(request.metadata());
        let mut params = Map::new();
        insert_param(&mut params, "user_id", &request.get_ref().user_id);
        let result = async {
            let resource = Resource::user(&request.get_ref().user_id);
            self.check_permission(&request, Action::GetUser, Some(resource))
                .await?;
            let user_id = request.into_inner().user_id;
            let user = self
                .provider
                .get_user(&user_id)
                .await
                .map_err(into_status)?;
            Ok(Response::new(proto::GetUserResponse {
                user: Some(user.into()),
            }))
        }
        .instrument(span)
        .await;
        record_rpc_metrics(service, "GetUser", &result, start);
        self.access.emit_grpc(
            header_fields,
            Operation::GetUser,
            endpoint(service, "GetUser"),
            params,
            None,
            &result,
        );
        result
    }

    async fn list_groups(
        &self,
        service: &str,
        request: Request<proto::ListGroupsRequest>,
    ) -> Result<Response<proto::ListGroupsResponse>, Status> {
        let span = crate::telemetry::grpc_span(request.metadata(), "ListGroups");
        let start = std::time::Instant::now();
        let header_fields = self.access.header_fields_grpc(request.metadata());
        let params = group_query_params(
            None,
            request.get_ref().display_name.as_deref(),
            request.get_ref().page_size,
            &request.get_ref().page_token,
        );
        let result = async {
            self.check_permission(&request, Action::ListGroups, None)
                .await?;
            let token = metadata_bearer_token(&request).map(str::to_owned);
            let extra_headers = self.forward_headers.select_grpc(request.metadata());
            let req = request.into_inner();
            let query = models::GroupQuery {
                display_name: req.display_name,
                limit: page_size_to_limit(req.page_size),
                cursor: non_empty(req.page_token),
            };
            let page = self
                .provider
                .list_groups(&query)
                .await
                .map_err(into_status)?;
            let groups = self
                .filter_items(
                    page.items,
                    token.as_deref(),
                    Action::GetGroup,
                    extra_headers,
                )
                .await?;
            Ok(Response::new(proto::ListGroupsResponse {
                groups: groups.into_iter().map(Into::into).collect(),
                next_page_token: page.next_cursor.unwrap_or_default(),
            }))
        }
        .instrument(span)
        .await;
        record_rpc_metrics(service, "ListGroups", &result, start);
        let item_count = result.as_ref().ok().map(|r| r.get_ref().groups.len());
        self.access.emit_grpc(
            header_fields,
            Operation::ListGroups,
            endpoint(service, "ListGroups"),
            params,
            item_count,
            &result,
        );
        result
    }

    async fn get_group(
        &self,
        service: &str,
        request: Request<proto::GetGroupRequest>,
    ) -> Result<Response<proto::GetGroupResponse>, Status> {
        let span = crate::telemetry::grpc_span(request.metadata(), "GetGroup");
        let start = std::time::Instant::now();
        let header_fields = self.access.header_fields_grpc(request.metadata());
        let mut params = Map::new();
        insert_param(&mut params, "group_id", &request.get_ref().group_id);
        let result = async {
            let resource = Resource::group(&request.get_ref().group_id);
            self.check_permission(&request, Action::GetGroup, Some(resource))
                .await?;
            let group_id = request.into_inner().group_id;
            let group = self
                .provider
                .get_group(&group_id)
                .await
                .map_err(into_status)?;
            Ok(Response::new(proto::GetGroupResponse {
                group: Some(group.into()),
            }))
        }
        .instrument(span)
        .await;
        record_rpc_metrics(service, "GetGroup", &result, start);
        self.access.emit_grpc(
            header_fields,
            Operation::GetGroup,
            endpoint(service, "GetGroup"),
            params,
            None,
            &result,
        );
        result
    }

    async fn list_group_members(
        &self,
        service: &str,
        request: Request<proto::ListGroupMembersRequest>,
    ) -> Result<Response<proto::ListGroupMembersResponse>, Status> {
        let span = crate::telemetry::grpc_span(request.metadata(), "ListGroupMembers");
        let start = std::time::Instant::now();
        let header_fields = self.access.header_fields_grpc(request.metadata());
        let params = user_query_params(
            Some(("group_id", &request.get_ref().group_id)),
            request.get_ref().email.as_deref(),
            request.get_ref().display_name.as_deref(),
            request.get_ref().page_size,
            &request.get_ref().page_token,
        );
        let result = async {
            let resource = Resource::group(&request.get_ref().group_id);
            self.check_permission(&request, Action::ListGroupMembers, Some(resource))
                .await?;
            let token = metadata_bearer_token(&request).map(str::to_owned);
            let extra_headers = self.forward_headers.select_grpc(request.metadata());
            let req = request.into_inner();
            let query = models::UserQuery {
                email: req.email,
                display_name: req.display_name,
                limit: page_size_to_limit(req.page_size),
                cursor: non_empty(req.page_token),
            };
            let page = self
                .provider
                .list_group_members(&req.group_id, &query)
                .await
                .map_err(into_status)?;
            let users = self
                .filter_items(page.items, token.as_deref(), Action::GetUser, extra_headers)
                .await?;
            Ok(Response::new(proto::ListGroupMembersResponse {
                users: users.into_iter().map(Into::into).collect(),
                next_page_token: page.next_cursor.unwrap_or_default(),
            }))
        }
        .instrument(span)
        .await;
        record_rpc_metrics(service, "ListGroupMembers", &result, start);
        let item_count = result.as_ref().ok().map(|r| r.get_ref().users.len());
        self.access.emit_grpc(
            header_fields,
            Operation::ListGroupMembers,
            endpoint(service, "ListGroupMembers"),
            params,
            item_count,
            &result,
        );
        result
    }

    async fn list_user_groups(
        &self,
        service: &str,
        request: Request<proto::ListUserGroupsRequest>,
    ) -> Result<Response<proto::ListUserGroupsResponse>, Status> {
        let span = crate::telemetry::grpc_span(request.metadata(), "ListUserGroups");
        let start = std::time::Instant::now();
        let header_fields = self.access.header_fields_grpc(request.metadata());
        let params = group_query_params(
            Some(("user_id", &request.get_ref().user_id)),
            request.get_ref().display_name.as_deref(),
            request.get_ref().page_size,
            &request.get_ref().page_token,
        );
        let result = async {
            let resource = Resource::user(&request.get_ref().user_id);
            self.check_permission(&request, Action::ListUserGroups, Some(resource))
                .await?;
            let token = metadata_bearer_token(&request).map(str::to_owned);
            let extra_headers = self.forward_headers.select_grpc(request.metadata());
            let req = request.into_inner();
            let query = models::GroupQuery {
                display_name: req.display_name,
                limit: page_size_to_limit(req.page_size),
                cursor: non_empty(req.page_token),
            };
            let page = self
                .provider
                .list_user_groups(&req.user_id, &query)
                .await
                .map_err(into_status)?;
            let groups = self
                .filter_items(
                    page.items,
                    token.as_deref(),
                    Action::GetGroup,
                    extra_headers,
                )
                .await?;
            Ok(Response::new(proto::ListUserGroupsResponse {
                groups: groups.into_iter().map(Into::into).collect(),
                next_page_token: page.next_cursor.unwrap_or_default(),
            }))
        }
        .instrument(span)
        .await;
        record_rpc_metrics(service, "ListUserGroups", &result, start);
        let item_count = result.as_ref().ok().map(|r| r.get_ref().groups.len());
        self.access.emit_grpc(
            header_fields,
            Operation::ListUserGroups,
            endpoint(service, "ListUserGroups"),
            params,
            item_count,
            &result,
        );
        result
    }

    async fn get_user_group(
        &self,
        service: &str,
        request: Request<proto::GetUserGroupRequest>,
    ) -> Result<Response<proto::GetUserGroupResponse>, Status> {
        let span = crate::telemetry::grpc_span(request.metadata(), "GetUserGroup");
        let start = std::time::Instant::now();
        let header_fields = self.access.header_fields_grpc(request.metadata());
        let mut params = Map::new();
        insert_param(&mut params, "user_id", &request.get_ref().user_id);
        insert_param(&mut params, "group_id", &request.get_ref().group_id);
        let result = async {
            let resource = Resource::user(&request.get_ref().user_id);
            self.check_permission(&request, Action::GetUserGroup, Some(resource))
                .await?;
            let req = request.into_inner();
            let group = self
                .provider
                .get_user_group(&req.user_id, &req.group_id)
                .await
                .map_err(into_status)?;
            Ok(Response::new(proto::GetUserGroupResponse {
                group: Some(group.into()),
            }))
        }
        .instrument(span)
        .await;
        record_rpc_metrics(service, "GetUserGroup", &result, start);
        self.access.emit_grpc(
            header_fields,
            Operation::GetUserGroup,
            endpoint(service, "GetUserGroup"),
            params,
            None,
            &result,
        );
        result
    }

    async fn get_group_member(
        &self,
        service: &str,
        request: Request<proto::GetGroupMemberRequest>,
    ) -> Result<Response<proto::GetGroupMemberResponse>, Status> {
        let span = crate::telemetry::grpc_span(request.metadata(), "GetGroupMember");
        let start = std::time::Instant::now();
        let header_fields = self.access.header_fields_grpc(request.metadata());
        let mut params = Map::new();
        insert_param(&mut params, "group_id", &request.get_ref().group_id);
        insert_param(&mut params, "user_id", &request.get_ref().user_id);
        let result = async {
            let resource = Resource::group(&request.get_ref().group_id);
            self.check_permission(&request, Action::GetGroupMember, Some(resource))
                .await?;
            let req = request.into_inner();
            let user = self
                .provider
                .get_group_member(&req.group_id, &req.user_id)
                .await
                .map_err(into_status)?;
            Ok(Response::new(proto::GetGroupMemberResponse {
                user: Some(user.into()),
            }))
        }
        .instrument(span)
        .await;
        record_rpc_metrics(service, "GetGroupMember", &result, start);
        self.access.emit_grpc(
            header_fields,
            Operation::GetGroupMember,
            endpoint(service, "GetGroupMember"),
            params,
            None,
            &result,
        );
        result
    }

    async fn check_permission<T>(
        &self,
        request: &Request<T>,
        action: Action,
        resource: Option<Resource>,
    ) -> Result<(), Status> {
        let checker = match &self.permission_checker {
            Some(c) => c,
            None => return Ok(()),
        };

        let token = extract_bearer_token(request)?;
        let extra_headers = self.forward_headers.select_grpc(request.metadata());

        match checker.check(token, action, resource, extra_headers).await {
            Ok(AuthorizationDecision::Allow | AuthorizationDecision::Skip) => Ok(()),
            Ok(AuthorizationDecision::Deny) => Err(Status::permission_denied("permission denied")),
            Err(PermissionError::Unauthorized(msg)) => Err(Status::unauthenticated(msg)),
            Err(PermissionError::RateLimited { retry_after }) => Err(Status::resource_exhausted(
                format!("rate limited, retry after {retry_after}s"),
            )),
            Err(e) => {
                warn!(%action, error = %e, "permission check failed");
                Err(Status::internal("authorization check failed"))
            }
        }
    }

    /// Post-filters a list of items by batch-checking an action per item.
    ///
    /// The bearer token is `Option<&str>` because authorization is
    /// optional on this service: when no `permission_checker` is
    /// configured the request is allowed through without authentication,
    /// and there is no token to forward. When a checker IS configured the
    /// token is required and a missing one is reported as
    /// `UNAUTHENTICATED`. This mirrors the REST post-filter helper in
    /// `api/mod.rs::filter_page`.
    async fn filter_items<T>(
        &self,
        items: Vec<T>,
        bearer_token: Option<&str>,
        action: Action,
        extra_headers: reqwest::header::HeaderMap,
    ) -> Result<Vec<T>, Status>
    where
        for<'a> Resource: From<&'a T>,
    {
        let checker = match &self.permission_checker {
            Some(c) => c,
            None => return Ok(items),
        };
        if items.is_empty() {
            return Ok(items);
        }
        let Some(token) = bearer_token else {
            return Err(Status::unauthenticated(
                "missing or invalid authorization metadata",
            ));
        };
        let resources = items.iter().map(Resource::from).collect();
        let allowed = checker
            .batch_check(token, action, resources, extra_headers)
            .await
            .map_err(|e| {
                warn!(%action, error = %e, "batch permission check failed");
                Status::internal("authorization check failed")
            })?;
        Ok(allowed
            .into_iter()
            .zip(items)
            .filter_map(|(ok, item)| ok.then_some(item))
            .collect())
    }
}

impl From<models::User> for proto::User {
    fn from(u: models::User) -> Self {
        Self {
            id: u.id,
            display_name: u.display_name,
            given_name: u.given_name,
            family_name: u.family_name,
            email: u.email,
            username: u.username,
            active: u.active,
            job_title: u.job_title,
        }
    }
}

impl From<models::Group> for proto::Group {
    fn from(g: models::Group) -> Self {
        Self {
            id: g.id,
            display_name: g.display_name,
            description: g.description,
        }
    }
}

fn extract_bearer_token<T>(request: &Request<T>) -> Result<&str, Status> {
    metadata_bearer_token(request)
        .ok_or_else(|| Status::unauthenticated("missing or invalid authorization metadata"))
}

/// Returns the bearer token from the `authorization` metadata if present,
/// without erroring when it is missing. Use this in handlers that pass the
/// token to authorization helpers (which decide whether the token is
/// required) so that requests against an instance with no permission
/// checker do not fail unnecessarily.
fn metadata_bearer_token<T>(request: &Request<T>) -> Option<&str> {
    let auth = request
        .metadata()
        .get("authorization")
        .and_then(|v| v.to_str().ok());
    crate::http::parse_bearer_token(auth)
}

fn into_status(err: ProviderError) -> Status {
    match err {
        ProviderError::NotFound(msg) => Status::not_found(msg),
        ProviderError::Unauthorized(msg) => Status::unauthenticated(msg),
        ProviderError::Forbidden(msg) => Status::permission_denied(msg),
        ProviderError::InvalidCursor(msg) => Status::invalid_argument(msg),
        ProviderError::Upstream(msg) => Status::unavailable(msg),
        ProviderError::Internal(msg) => Status::internal(msg),
        ProviderError::RateLimited { retry_after } => {
            Status::resource_exhausted(format!("rate limited, retry after {retry_after}s"))
        }
        ProviderError::DeltaExpired => Status::internal("delta token expired"),
    }
}

fn page_size_to_limit(page_size: i32) -> u32 {
    if page_size <= 0 { 20 } else { page_size as u32 }
}

fn non_empty(s: String) -> Option<String> {
    if s.is_empty() { None } else { Some(s) }
}

fn record_rpc_metrics<T>(
    service: &str,
    method: &str,
    result: &Result<Response<T>, Status>,
    start: std::time::Instant,
) {
    let code = match result {
        Ok(_) => 0i32,
        Err(status) => status.code() as i32,
    };
    metrics::record_rpc_request(service, method, code, start.elapsed().as_secs_f64());
}

fn endpoint(service: &str, method: &str) -> String {
    format!("/{service}/{method}")
}

fn user_query_params(
    id: Option<(&str, &str)>,
    email: Option<&str>,
    display_name: Option<&str>,
    page_size: i32,
    page_token: &str,
) -> Map<String, Value> {
    let mut params = Map::new();
    if let Some((key, value)) = id {
        insert_param(&mut params, key, value);
    }
    insert_param(&mut params, "email", email.unwrap_or_default());
    insert_param(
        &mut params,
        "display_name",
        display_name.unwrap_or_default(),
    );
    insert_page(&mut params, page_size, page_token);
    params
}

fn group_query_params(
    id: Option<(&str, &str)>,
    display_name: Option<&str>,
    page_size: i32,
    page_token: &str,
) -> Map<String, Value> {
    let mut params = Map::new();
    if let Some((key, value)) = id {
        insert_param(&mut params, key, value);
    }
    insert_param(
        &mut params,
        "display_name",
        display_name.unwrap_or_default(),
    );
    insert_page(&mut params, page_size, page_token);
    params
}

fn insert_page(params: &mut Map<String, Value>, page_size: i32, page_token: &str) {
    if page_size > 0 {
        params.insert("page_size".to_owned(), Value::from(page_size));
    }
    insert_param(params, "page_token", page_token);
}

fn insert_param(params: &mut Map<String, Value>, key: &str, value: &str) {
    if !value.is_empty() {
        params.insert(key.to_owned(), Value::from(value));
    }
}

#[cfg(test)]
mod tests {
    use mockito::{Matcher, Server};

    use super::*;
    use crate::access::OperationFilter;
    use crate::entra::client::EntraClient;
    use crate::entra::provider::EntraProvider;

    #[tokio::test]
    async fn every_version_serves_the_same_user() {
        let mut graph = Server::new_async().await;
        let _mocks = mock_graph_user(&mut graph, "u1").await;
        let service = user_info_service(
            &graph.url(),
            AccessLog::new(false, Vec::new(), OperationFilter::All),
        );

        let beta = get_user_v1beta(&service, "u1")
            .await
            .expect("v1beta GetUser succeeds");
        let alpha = get_user_v1alpha(&service, "u1")
            .await
            .expect("v1alpha GetUser succeeds");

        assert_eq!(beta.user.as_ref().map(|u| u.id.as_str()), Some("u1"));
        assert_eq!(beta, alpha);
    }

    #[tokio::test]
    async fn every_version_labels_access_records_with_its_service_name() {
        let mut graph = Server::new_async().await;
        let _mocks = mock_graph_user(&mut graph, "u1").await;
        let service = user_info_service(
            &graph.url(),
            AccessLog::new(true, Vec::new(), OperationFilter::All),
        );

        let capture = AccessCapture::default();
        {
            let _guard = tracing::subscriber::set_default(access_subscriber(capture.clone()));
            get_user_v1beta(&service, "u1")
                .await
                .expect("v1beta GetUser succeeds");
            get_user_v1alpha(&service, "u1")
                .await
                .expect("v1alpha GetUser succeeds");
        }

        assert_eq!(
            access_operations_and_endpoints(&capture),
            [
                (
                    "getUser".to_owned(),
                    "/nvidia.omniverse.userinfo.v1beta.UserInfoService/GetUser".to_owned()
                ),
                (
                    "getUser".to_owned(),
                    "/nvidia.omniverse.userinfo.v1alpha.UserInfoService/GetUser".to_owned()
                ),
            ]
        );
    }

    #[tokio::test]
    async fn excluded_operation_has_no_access_record_in_any_version() {
        let mut graph = Server::new_async().await;
        let _mocks = mock_graph_user(&mut graph, "u1").await;
        let service = user_info_service(
            &graph.url(),
            AccessLog::new(
                true,
                Vec::new(),
                OperationFilter::Exclude(vec![Operation::GetUser]),
            ),
        );

        let capture = AccessCapture::default();
        {
            let _guard = tracing::subscriber::set_default(access_subscriber(capture.clone()));
            get_user_v1beta(&service, "u1")
                .await
                .expect("v1beta GetUser succeeds");
            get_user_v1alpha(&service, "u1")
                .await
                .expect("v1alpha GetUser succeeds");
        }

        assert!(access_operations_and_endpoints(&capture).is_empty());
    }

    async fn mock_graph_user(graph: &mut Server, user_id: &str) -> [mockito::Mock; 2] {
        let token = graph
            .mock("POST", "/token")
            .with_body(r#"{"access_token":"test-token","expires_in":3600}"#)
            .create_async()
            .await;
        let user = graph
            .mock("GET", format!("/users/{user_id}").as_str())
            .match_query(Matcher::Any)
            .with_body(
                serde_json::json!({
                    "id": user_id,
                    "displayName": "Jane Doe",
                    "mail": "jane@example.com",
                    "userPrincipalName": "jane@corp.com",
                    "accountEnabled": true
                })
                .to_string(),
            )
            .create_async()
            .await;
        [token, user]
    }

    fn user_info_service(graph_url: &str, access: AccessLog) -> UserInfoServiceImpl {
        let client = Arc::new(EntraClient::with_base_url(
            "test-tenant".into(),
            "test-client".into(),
            "test-secret".into(),
            graph_url,
            3,
        ));
        UserInfoServiceImpl::new(
            Arc::new(EntraProvider::new(client, models::MAX_PAGE_SIZE)),
            None,
            Arc::new(access),
            Arc::new(ForwardHeaders(Vec::new())),
        )
    }

    async fn get_user_v1beta(
        service: &UserInfoServiceImpl,
        user_id: &str,
    ) -> Result<proto::GetUserResponse, Status> {
        let request = Request::new(proto::GetUserRequest {
            user_id: user_id.to_owned(),
        });
        v1beta_server::UserInfoService::get_user(service, request)
            .await
            .map(Response::into_inner)
    }

    async fn get_user_v1alpha(
        service: &UserInfoServiceImpl,
        user_id: &str,
    ) -> Result<proto::GetUserResponse, Status> {
        let request = Request::new(proto::GetUserRequest {
            user_id: user_id.to_owned(),
        });
        v1alpha_server::UserInfoService::get_user(service, request)
            .await
            .map(Response::into_inner)
    }

    #[derive(Clone, Default)]
    struct AccessCapture(Arc<std::sync::Mutex<Vec<u8>>>);

    impl std::io::Write for AccessCapture {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().extend_from_slice(buf);
            Ok(buf.len())
        }

        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    impl<'a> tracing_subscriber::fmt::MakeWriter<'a> for AccessCapture {
        type Writer = AccessCapture;

        fn make_writer(&'a self) -> Self::Writer {
            self.clone()
        }
    }

    fn access_subscriber(capture: AccessCapture) -> impl tracing::Subscriber + Send + Sync {
        use tracing_subscriber::Layer;
        use tracing_subscriber::layer::SubscriberExt;
        let layer = tracing_subscriber::fmt::layer()
            .json()
            .with_writer(capture)
            .with_filter(tracing_subscriber::filter::filter_fn(|meta| {
                meta.target() == "access"
            }));
        tracing_subscriber::registry().with(layer)
    }

    fn access_operations_and_endpoints(capture: &AccessCapture) -> Vec<(String, String)> {
        let bytes = capture.0.lock().unwrap().clone();
        String::from_utf8(bytes)
            .expect("access log output is UTF-8")
            .lines()
            .filter(|line| !line.trim().is_empty())
            .map(|line| {
                let outer: Value = serde_json::from_str(line).expect("access log line is JSON");
                let access: Value = serde_json::from_str(
                    outer["fields"]["access"]
                        .as_str()
                        .expect("access field is a string"),
                )
                .expect("access field is JSON");
                let field = |name: &str| {
                    access[name]
                        .as_str()
                        .unwrap_or_else(|| panic!("{name} is a string"))
                        .to_owned()
                };
                (field("operation"), field("endpoint"))
            })
            .collect()
    }
}
