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

//! The largest accepted origin must fit the budget after Channel adds it on wire.

use std::{
    sync::{Arc, Mutex},
    task::{Context, Poll},
    time::Duration,
};

use notifications_proto::nvidia::omniverse::notifications::publisher::v1beta::{
    event_publishing_service_client::EventPublishingServiceClient,
    event_publishing_service_server::{EventPublishingService, EventPublishingServiceServer},
    BatchPublishEventsRequest, BatchPublishEventsResponse, PublishEventRequest,
    PublishEventResponse, PublishingResult,
};
use thumbnail_common::forward::{
    self,
    budget::{validate_origin, BudgetService},
    ForwardedHeaders,
};
use tokio_stream::wrappers::TcpListenerStream;
use tonic::{
    codegen::{http, Service},
    transport::{Endpoint, Server},
    Request, Response, Status,
};
use tower_layer::Layer;

const PEER_LIMIT: u32 = 8192;
const REQUEST_ID: &str = "44cfd0cf-5186-4559-af72-52a40ae7829e";
const RPC_PATH: &str =
    "/nvidia.omniverse.notifications.publisher.v1beta.EventPublishingService/PublishEvent";

#[derive(Clone, Default)]
struct WireRecorder(Arc<Mutex<Vec<(http::Uri, http::HeaderMap)>>>);

impl<S> Layer<S> for WireRecorder {
    type Service = RecordWire<S>;

    fn layer(&self, inner: S) -> Self::Service {
        RecordWire {
            inner,
            recorder: self.clone(),
        }
    }
}

#[derive(Clone)]
struct RecordWire<S> {
    inner: S,
    recorder: WireRecorder,
}

impl<S, B> Service<http::Request<B>> for RecordWire<S>
where
    S: Service<http::Request<B>>,
{
    type Response = S::Response;
    type Error = S::Error;
    type Future = S::Future;

    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), Self::Error>> {
        self.inner.poll_ready(cx)
    }

    fn call(&mut self, request: http::Request<B>) -> Self::Future {
        self.recorder
            .0
            .lock()
            .unwrap()
            .push((request.uri().clone(), request.headers().clone()));
        self.inner.call(request)
    }
}

struct Publisher;

#[tonic::async_trait]
impl EventPublishingService for Publisher {
    async fn publish_event(
        &self,
        _: Request<PublishEventRequest>,
    ) -> Result<Response<PublishEventResponse>, Status> {
        Ok(Response::new(PublishEventResponse {
            result: Some(PublishingResult {
                success: true,
                ..Default::default()
            }),
        }))
    }

    async fn batch_publish_events(
        &self,
        _: Request<BatchPublishEventsRequest>,
    ) -> Result<Response<BatchPublishEventsResponse>, Status> {
        Err(Status::unimplemented(
            "this test exercises unary PublishEvent",
        ))
    }
}

struct StopServer(tokio::task::JoinHandle<Result<(), tonic::transport::Error>>);

impl Drop for StopServer {
    fn drop(&mut self) {
        self.0.abort();
    }
}

async fn request(forwarded: http::HeaderMap, authorization: &str) -> Request<PublishEventRequest> {
    forward::scope(ForwardedHeaders(forwarded), async {
        let mut request = Request::new(PublishEventRequest::default());
        request
            .metadata_mut()
            .insert("authorization", authorization.parse().unwrap());
        request.metadata_mut().insert(
            "traceparent",
            "00-791168cd79ac5712772cfea983ad001a-a9fb4a0ff52aee90-01"
                .parse()
                .unwrap(),
        );
        request.set_timeout(Duration::from_secs(2));
        forward::apply(&mut request);
        request
    })
    .await
}

#[tokio::test]
async fn maximum_authority_fits_a_real_8k_peer_after_channel_adds_transport_headers() {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let recorder = WireRecorder::default();
    let _server = StopServer(tokio::spawn(
        Server::builder()
            .http2_max_header_list_size(PEER_LIMIT)
            .layer(recorder.clone())
            .add_service(EventPublishingServiceServer::new(Publisher))
            .serve_with_incoming(TcpListenerStream::new(listener)),
    ));

    let authority = "a".repeat(512);
    let origin: http::Uri = format!("http://{authority}").parse().unwrap();
    validate_origin(&origin).unwrap();
    // Test-only origin override keeps all connections on loopback without DNS
    // or another connector dependency. Channel adds the long authority at the
    // same late stage as production, whose builders validate their endpoint URI.
    let channel = Endpoint::from_shared(format!("http://{address}"))
        .unwrap()
        .origin(origin)
        .connect_timeout(Duration::from_secs(2))
        .connect()
        .await
        .unwrap();
    let authorization = format!("Bearer {}", "s".repeat(1455));
    let mut forwarded = http::HeaderMap::new();
    forwarded.append("x-request-id", REQUEST_ID.parse().unwrap());
    for index in 0..9 {
        let prefix = format!("nonsecret-authority-{index}-");
        let value = format!("{prefix}{}", "p".repeat(900 - prefix.len()));
        forwarded.append("x-request-id", value.parse().unwrap());
    }

    // An unguarded request must be rejected by the actual HTTP/2 peer before
    // the application handler, so success below cannot rely on a lenient mock.
    let rejected = tokio::time::timeout(
        Duration::from_secs(3),
        EventPublishingServiceClient::new(channel.clone())
            .publish_event(request(forwarded.clone(), &authorization).await),
    )
    .await
    .expect("oversized control must finish")
    .unwrap_err();
    assert_eq!(rejected.code(), tonic::Code::Unknown);
    assert!(rejected.message().contains("431"), "{rejected}");
    assert!(recorder.0.lock().unwrap().is_empty());

    let accepted = tokio::time::timeout(
        Duration::from_secs(3),
        EventPublishingServiceClient::new(BudgetService::new(channel.clone()))
            .publish_event(request(forwarded.clone(), &authorization).await),
    )
    .await
    .expect("budgeted request must finish")
    .expect("maximum accepted authority must fit after late Channel additions")
    .into_inner();
    assert!(accepted.result.unwrap().success);

    let (uri, headers) = {
        let received = recorder.0.lock().unwrap();
        assert_eq!(received.len(), 1);
        received[0].clone()
    };
    assert_eq!(uri.authority().unwrap().as_str(), authority);
    assert_eq!(uri.path(), RPC_PATH);
    assert!(headers["authorization"].as_bytes() == authorization.as_bytes());
    assert!(headers.contains_key("grpc-timeout"));
    assert!(headers.contains_key("traceparent"));
    assert!(headers.contains_key("user-agent"));
    let retained: Vec<_> = headers.get_all("x-request-id").iter().collect();
    let supplied: Vec<_> = forwarded.get_all("x-request-id").iter().collect();
    assert_eq!(retained[0], REQUEST_ID);
    assert!(retained.len() > 1 && retained.len() < supplied.len());
    assert_eq!(retained, supplied[..retained.len()]);

    // Count received fields and real pseudo-headers, not the guard's private
    // reservation constant. One more 900-byte value must exceed the peer limit:
    // this exercises pressure from the authority, rather than a mostly empty RPC.
    let pseudo_headers = [
        (":method", "POST"),
        (":scheme", uri.scheme_str().unwrap()),
        (":authority", uri.authority().unwrap().as_str()),
        (":path", uri.path()),
    ];
    let wire_bytes: usize = pseudo_headers
        .iter()
        .map(|(name, value)| name.len() + value.len() + 32)
        .sum::<usize>()
        + headers
            .iter()
            .map(|(name, value)| name.as_str().len() + value.as_bytes().len() + 32)
            .sum::<usize>();
    assert!(
        wire_bytes <= PEER_LIMIT as usize,
        "wire bytes: {wire_bytes}"
    );
    let next_value_bytes = "x-request-id".len() + 900 + 32;
    assert!(wire_bytes + next_value_bytes > PEER_LIMIT as usize);

    // Confirm that pressure against the peer as well: admitting even the next
    // whole value exceeds its limit. A smaller transport reservation that lets
    // this value through would fail the successful guarded call above.
    let mut one_more = http::HeaderMap::new();
    for value in supplied.into_iter().take(retained.len() + 1) {
        one_more.append("x-request-id", value.clone());
    }
    let rejected = tokio::time::timeout(
        Duration::from_secs(3),
        EventPublishingServiceClient::new(channel)
            .publish_event(request(one_more, &authorization).await),
    )
    .await
    .expect("one-value overflow must finish")
    .unwrap_err();
    assert_eq!(rejected.code(), tonic::Code::Unknown);
    assert!(rejected.message().contains("431"), "{rejected}");
    assert_eq!(recorder.0.lock().unwrap().len(), 1);
}
