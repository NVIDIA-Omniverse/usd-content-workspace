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

mod access_log;
mod authorization;
mod capabilities;
pub mod interceptors;
mod metrics;

use crate::grpc::access_log::GrpcAccessLogLayer;
use crate::grpc::authorization::PermissionServiceImpl;
use crate::grpc::capabilities::CapabilitiesServiceImpl;
use crate::grpc::interceptors::auth::AuthInterceptor;
use crate::grpc::metrics::GrpcMetricsLayer;
use crate::shutdown::{self, ServerResult, Shutdown};
use crate::state::AppState;
use axum::http::Request;
use clap::Args;
use opentelemetry::trace::TraceContextExt;
use opentelemetry_http::HeaderExtractor;
use permission_service_capabilities_proto::nvidia::omniverse::discovery::capabilities::v2alpha::capabilities_service_server::CapabilitiesServiceServer;
use permission_service_proto::nvidia::omniverse::permission::v1beta::permission_service_server::PermissionServiceServer;
use tokio::net::TcpListener;
use tonic::server::NamedService;
use tonic::transport::server::TcpIncoming;
use tonic::transport::Server;
use tonic_async_interceptor::async_interceptor;
use tonic_health::server::{health_reporter, HealthReporter};
use tonic_health::ServingStatus;
use tower::ServiceBuilder;
use tower_http::trace::TraceLayer;
use tracing::{field, info_span, Span};
use tracing_opentelemetry::OpenTelemetrySpanExt;

#[derive(Args, Clone, Debug)]
pub struct GrpcArgs {
    #[arg(
        long,
        env = "TONIC_INITIAL_CONNECTION_WINDOW_SIZE",
        default_value_t = 65535
    )]
    pub tonic_initial_connection_window_size: u32,

    #[arg(
        long,
        env = "TONIC_INITIAL_STREAM_WINDOW_SIZE",
        default_value_t = 65535
    )]
    pub tonic_initial_stream_window_size: u32,

    #[arg(long, env = "TONIC_MAX_DECODING_MESSAGE_SIZE", default_value_t = 4 * 1024 * 1024)]
    pub tonic_max_decoding_message_size: usize,
}

pub async fn start_grpc_service(state: AppState, shutdown: Shutdown) -> ServerResult {
    let listener = TcpListener::bind("0.0.0.0:3010").await?;
    tracing::info!("Listening gRPC on 0.0.0.0:3010");
    serve_grpc(listener, state, shutdown).await
}

/// Serves the gRPC API on `listener` until the service has drained.
pub async fn serve_grpc(
    listener: TcpListener,
    state: AppState,
    shutdown: Shutdown,
) -> ServerResult {
    let (health_reporter, health_service) = health_reporter();
    health_reporter
        .set_serving::<PermissionServiceServer<PermissionServiceImpl>>()
        .await;
    health_reporter
        .set_serving::<CapabilitiesServiceServer<CapabilitiesServiceImpl>>()
        .await;
    tokio::spawn(report_not_serving_on_termination(
        health_reporter,
        shutdown.clone(),
    ));

    let reflection_service_v1 = tonic_reflection::server::Builder::configure()
        .register_encoded_file_descriptor_set(
            permission_service_proto::google::protobuf::FILE_DESCRIPTOR_SET,
        )
        .register_encoded_file_descriptor_set(
            permission_service_proto::nvidia::omniverse::permission::v1beta::FILE_DESCRIPTOR_SET,
        )
        .register_encoded_file_descriptor_set(
            permission_service_capabilities_proto::nvidia::omniverse::discovery::capabilities::v2alpha::FILE_DESCRIPTOR_SET,
        )
        .register_encoded_file_descriptor_set(tonic_health::pb::FILE_DESCRIPTOR_SET)
        .build_v1()?;

    let reflection_service_v1alpha = tonic_reflection::server::Builder::configure()
        .register_encoded_file_descriptor_set(
            permission_service_proto::google::protobuf::FILE_DESCRIPTOR_SET,
        )
        .register_encoded_file_descriptor_set(
            permission_service_proto::nvidia::omniverse::permission::v1beta::FILE_DESCRIPTOR_SET,
        )
        .register_encoded_file_descriptor_set(
            permission_service_capabilities_proto::nvidia::omniverse::discovery::capabilities::v2alpha::FILE_DESCRIPTOR_SET,
        )
        .register_encoded_file_descriptor_set(tonic_health::pb::FILE_DESCRIPTOR_SET)
        .build_v1alpha()?;

    let permission_service = PermissionServiceServer::new(PermissionServiceImpl {
        state: state.clone(),
    })
    .max_decoding_message_size(state.config.grpc.tonic_max_decoding_message_size);

    let capabilities_service = CapabilitiesServiceServer::new(CapabilitiesServiceImpl);

    let auth_interceptor = AuthInterceptor::new(state.clone());

    // Infrastructure and discovery services that must never appear in access logs.
    // Everything else (business RPCs and unknown/invalid paths) is logged.
    let access_log_skip_services = vec![
        "grpc.health.v1.Health".to_string(),
        "grpc.reflection.v1.ServerReflection".to_string(),
        "grpc.reflection.v1alpha.ServerReflection".to_string(),
        <CapabilitiesServiceServer<CapabilitiesServiceImpl> as NamedService>::NAME.to_string(),
    ];

    let grpc = Server::builder()
        .layer(
            ServiceBuilder::new()
                .layer(GrpcMetricsLayer::new(state.metrics.clone()))
                .layer(GrpcAccessLogLayer::new(
                    state.access_log.clone(),
                    access_log_skip_services,
                ))
                .layer(TraceLayer::new_for_grpc().make_span_with(make_span))
                .map_request(record_trace_id),
        )
        .initial_connection_window_size(state.config.grpc.tonic_initial_connection_window_size)
        .initial_stream_window_size(state.config.grpc.tonic_initial_stream_window_size)
        .add_service(health_service)
        .add_service(reflection_service_v1)
        .add_service(reflection_service_v1alpha)
        .add_service(capabilities_service)
        .add_service(
            ServiceBuilder::new()
                .layer(async_interceptor(auth_interceptor.clone()))
                .service(permission_service),
        );

    let incoming = TcpIncoming::from(listener).with_nodelay(Some(true));
    grpc.serve_with_incoming_shutdown(
        shutdown::until_draining(incoming, shutdown),
        std::future::pending(),
    )
    .await?;
    Ok(())
}

/// Switches every reported gRPC health status, including the overall server
/// status, to `NOT_SERVING` once the service starts terminating.
async fn report_not_serving_on_termination(health_reporter: HealthReporter, shutdown: Shutdown) {
    shutdown.terminating().await;
    health_reporter
        .set_service_status("", ServingStatus::NotServing)
        .await;
    health_reporter
        .set_not_serving::<PermissionServiceServer<PermissionServiceImpl>>()
        .await;
    health_reporter
        .set_not_serving::<CapabilitiesServiceServer<CapabilitiesServiceImpl>>()
        .await;
}

/// Creates the span of a gRPC request, continuing the trace that the caller
/// propagated in the request metadata, if any.
///
/// The parent is set before the span is returned: once `TraceLayer` enters
/// the span, the OpenTelemetry span is started and its parent can no longer
/// change.
fn make_span<B>(request: &Request<B>) -> Span {
    let path = request.uri().path();
    let span = info_span!(
        "grpc_request",
        otel.name = path,
        otel.kind = "server",
        trace_id = field::Empty
    );
    // Without valid trace context in the request, the span starts a new trace.
    let parent_context = opentelemetry::global::get_text_map_propagator(|propagator| {
        propagator.extract(&HeaderExtractor(request.headers()))
    });
    let _ = span.set_parent(parent_context);
    span
}

pub fn record_trace_id<B>(request: Request<B>) -> Request<B> {
    let span = Span::current();

    let trace_id = span.context().span().span_context().trace_id();
    span.record("trace_id", trace_id.to_string());

    request
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;
    use tokio::time::timeout;
    use tonic::Request;
    use tonic_health::pb::health_check_response::ServingStatus as ReportedStatus;
    use tonic_health::pb::health_server::Health;
    use tonic_health::pb::HealthCheckRequest;
    use tonic_health::server::HealthService;

    #[tokio::test]
    async fn reports_not_serving_once_terminating() {
        let (health_reporter, _) = health_reporter();
        health_reporter
            .set_serving::<PermissionServiceServer<PermissionServiceImpl>>()
            .await;
        health_reporter
            .set_serving::<CapabilitiesServiceServer<CapabilitiesServiceImpl>>()
            .await;
        let health = HealthService::from_health_reporter(health_reporter.clone());
        let shutdown = Shutdown::default();
        let reporting = tokio::spawn(report_not_serving_on_termination(
            health_reporter,
            shutdown.clone(),
        ));
        assert_eq!(statuses(&health).await, [ReportedStatus::Serving; 3]);

        shutdown.terminate();
        timeout(REPORTING_TIMEOUT, reporting)
            .await
            .expect("health statuses were not updated")
            .unwrap();

        assert_eq!(statuses(&health).await, [ReportedStatus::NotServing; 3]);
    }

    const REPORTING_TIMEOUT: Duration = Duration::from_secs(10);

    async fn statuses(health: &HealthService) -> Vec<ReportedStatus> {
        let mut statuses = Vec::new();
        for service in REPORTED_SERVICES {
            let request = Request::new(HealthCheckRequest {
                service: service.to_string(),
            });
            let response = health.check(request).await.unwrap().into_inner();
            statuses.push(response.status());
        }
        statuses
    }

    const REPORTED_SERVICES: [&str; 3] = [
        "",
        <PermissionServiceServer<PermissionServiceImpl> as NamedService>::NAME,
        <CapabilitiesServiceServer<CapabilitiesServiceImpl> as NamedService>::NAME,
    ];

    /// A gRPC request carrying W3C trace context is served in the caller's
    /// trace, through the same span layers as the server.
    #[tokio::test]
    async fn continues_the_trace_of_the_caller() {
        use opentelemetry::trace::{TraceId, TracerProvider};
        use opentelemetry_sdk::propagation::TraceContextPropagator;
        use opentelemetry_sdk::trace::SdkTracerProvider;
        use std::convert::Infallible;
        use std::sync::{Arc, Mutex};
        use tower::{service_fn, ServiceExt};
        use tracing_subscriber::layer::SubscriberExt;

        opentelemetry::global::set_text_map_propagator(TraceContextPropagator::new());
        let provider = SdkTracerProvider::builder().build();
        let subscriber = tracing_subscriber::registry()
            .with(tracing_opentelemetry::layer().with_tracer(provider.tracer("test")));
        let _guard = tracing::subscriber::set_default(subscriber);

        let served_in = Arc::new(Mutex::new(None));
        let served_in_handler = served_in.clone();
        let service = ServiceBuilder::new()
            .layer(TraceLayer::new_for_grpc().make_span_with(make_span))
            .map_request(record_trace_id)
            .service(service_fn(move |_request: axum::http::Request<String>| {
                let served_in = served_in_handler.clone();
                async move {
                    let trace_id = Span::current().context().span().span_context().trace_id();
                    *served_in.lock().unwrap() = Some(trace_id);
                    Ok::<_, Infallible>(axum::http::Response::new(String::new()))
                }
            }));

        let request = axum::http::Request::builder()
            .uri("/nvidia.omniverse.permission.v1beta.PermissionService/CheckPermissionBatch")
            .header(
                "traceparent",
                "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
            )
            .body(String::new())
            .unwrap();
        service.oneshot(request).await.unwrap();

        assert_eq!(
            *served_in.lock().unwrap(),
            Some(TraceId::from_hex("4bf92f3577b34da6a3ce929d0e0e4736").unwrap())
        );
    }
}
