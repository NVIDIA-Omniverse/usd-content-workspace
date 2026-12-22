// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use bytes::Bytes;
use reqwest::header::HeaderMap;
use reqwest::{Client, RequestBuilder, Response, StatusCode};
use storage_core::traits::fileobject::v1beta2::{
    read_response, write_response::WriteResponseType, Chunk, CopyRequest, CopyResponse, DeleteRequest, DeleteResponse,
    DownloadPreference, EnumerateRequest, EnumerateResponse, Metadata, MoveRequest, MoveResponse, ReadRequest,
    ReadResponse, Redirect, ResourceInfo, StatRequest, StatResponse, WriteParameters, WriteResponse,
};
use storage_core_builder::api_services::fileobject::v1beta2::types::{
    CopyRequestBody, EnumerateResponse as RestEnumerateResponse, MoveRequestBody,
};
use tokio::sync::mpsc;
use tokio_stream::wrappers::ReceiverStream;
use tonic::Status;
use url::Url;
use urlencoding::encode;

use super::super::{check_status_code, headers_to_header_map, request_with_retries};
use crate::clients::traits::v1beta2::FileObjectV1Beta2;
use crate::headers::HeadersConfig;

pub struct FileObjectClient {
    client: Client,
    port: u16,
    headers_config: HeadersConfig,
}

impl FileObjectClient {
    pub fn new(port: u16, headers_config: HeadersConfig) -> Self {
        Self {
            client: Client::new(),
            port,
            headers_config,
        }
    }

    fn url(&self, path: &str) -> Url {
        Url::parse(&format!("http://localhost:{}/v1beta2/fileobject/{path}", self.port)).unwrap()
    }

    /// Sends a request built by `build`, retrying while the server is still coming up, and maps an
    /// error status to the gRPC code the gRPC client would report.
    async fn send(&self, build: impl Fn(&Client) -> RequestBuilder) -> Result<Response, Status> {
        let response = request_with_retries(|| {
            build(&self.client)
                .headers(headers_to_header_map(self.headers_config.get_headers()))
                .send()
        })
        .await
        .map_err(|e| Status::unavailable(e.to_string()))?;
        check_status_code(response.status())?;
        Ok(response)
    }
}

fn header(headers: &HeaderMap, name: &str) -> Option<String> {
    headers
        .get(name)
        .and_then(|value| value.to_str().ok())
        .map(str::to_string)
}

/// Decodes the percent-encoding the server applies to address headers.
fn address_header(headers: &HeaderMap, name: &str) -> Option<String> {
    header(headers, name).map(|value| urlencoding::decode(&value).unwrap().into_owned())
}

/// Rebuilds the ResourceInfo a REST response describes in its headers.
fn resource_info_from_headers(headers: &HeaderMap) -> ResourceInfo {
    ResourceInfo {
        metadata: header(headers, "x-nvidia-omniverse-storage-metadata")
            .map(|metadata| serde_json::from_str::<Metadata>(&metadata).unwrap()),
        resource_address: address_header(headers, "x-nvidia-omniverse-storage-resource-address").unwrap_or_default(),
        versioned_resource_address: address_header(headers, "x-nvidia-omniverse-storage-versioned-resource-address"),
        etag: header(headers, "x-nvidia-omniverse-storage-etag").unwrap_or_default(),
    }
}

/// Adds an etag condition as the query parameter `name`, the way v1beta2 REST takes it.
fn append_etag(url: &mut Url, name: &str, etag: Option<&str>) {
    if let Some(etag) = etag {
        url.query_pairs_mut().append_pair(name, etag);
    }
}

fn download_preference(preference: Option<i32>) -> Option<&'static str> {
    match preference.and_then(|p| DownloadPreference::try_from(p).ok()) {
        Some(DownloadPreference::Body) => Some("body"),
        Some(DownloadPreference::Redirect) => Some("redirect"),
        _ => None,
    }
}

/// Streams a read response as the gRPC client would: the description first, then the body in
/// chunks or a redirect.
fn read_stream<T: Send + 'static>(
    response: Response,
    first: T,
    redirect: fn(Redirect) -> T,
    chunk: fn(Chunk) -> T,
) -> ReceiverStream<Result<T, Status>> {
    let (tx, rx) = mpsc::channel(1);
    tokio::spawn(async move {
        if tx.send(Ok(first)).await.is_err() {
            return;
        }
        if response.status() == StatusCode::MULTIPLE_CHOICES {
            let body = response.bytes().await.unwrap();
            let _ = tx.send(Ok(redirect(serde_json::from_slice(&body).unwrap()))).await;
            return;
        }
        match response.bytes().await {
            // An empty object has no chunk, as over gRPC.
            Ok(body) if body.is_empty() => {},
            Ok(body) => {
                let _ = tx.send(Ok(chunk(Chunk { chunk: body }))).await;
            },
            Err(e) => {
                let _ = tx.send(Err(Status::internal(e.to_string()))).await;
            },
        }
    });
    ReceiverStream::new(rx)
}

#[tonic::async_trait]
impl FileObjectV1Beta2 for FileObjectClient {
    async fn stat(&mut self, request: StatRequest) -> Result<StatResponse, Status> {
        let url = self.url(&format!("{}", encode(&request.resource_address)));
        let response = self.send(|client| client.head(url.clone())).await?;
        Ok(StatResponse {
            resource_info: Some(resource_info_from_headers(response.headers())),
        })
    }

    async fn read(&mut self, request: ReadRequest) -> Result<ReceiverStream<Result<ReadResponse, Status>>, Status> {
        let mut url = self.url(&format!("{}", encode(&request.resource_address)));
        if let Some(preference) = download_preference(request.download_preference) {
            url.query_pairs_mut().append_pair("download_preference", preference);
        }
        append_etag(&mut url, "if_match_etag", request.if_match_etag.as_deref());
        let response = self.send(|client| client.get(url.clone())).await?;
        let resource_info = resource_info_from_headers(response.headers());
        Ok(read_stream(
            response,
            ReadResponse {
                reply_type: Some(read_response::ReplyType::ResourceInfo(resource_info)),
            },
            |redirect| ReadResponse {
                reply_type: Some(read_response::ReplyType::Redirect(redirect)),
            },
            |chunk| ReadResponse {
                reply_type: Some(read_response::ReplyType::Chunk(chunk)),
            },
        ))
    }

    async fn enumerate(
        &mut self,
        request: EnumerateRequest,
    ) -> Result<ReceiverStream<Result<EnumerateResponse, Status>>, Status> {
        let mut pages = Vec::new();
        let mut continuation_handle: Option<String> = None;
        loop {
            let mut url = self.url(&format!("{}/enumerate", encode(&request.resource_address)));
            if let Some(handle) = &continuation_handle {
                url.query_pairs_mut().append_pair("continuation_handle", handle);
            }
            let body = self
                .send(|client| client.get(url.clone()))
                .await?
                .bytes()
                .await
                .unwrap();
            let page: RestEnumerateResponse = serde_json::from_slice(&body).unwrap();
            pages.push(Ok(EnumerateResponse { items: page.items }));
            match page.next_continuation_handle {
                Some(handle) => continuation_handle = Some(handle),
                None => break,
            }
        }
        let (tx, rx) = mpsc::channel(pages.len().max(1));
        for page in pages {
            let _ = tx.send(page).await;
        }
        Ok(ReceiverStream::new(rx))
    }

    async fn write(&mut self, request: WriteParameters, data: Bytes) -> Result<WriteResponse, Status> {
        let mut url = self.url(&format!("{}", encode(&request.destination_resource_address)));
        {
            let mut query = url.query_pairs_mut();
            query.append_pair("data_object_size", &request.data_object_size.to_string());
            query.append_pair("upload_preference", "body");
            if let Some(fail_if_exists) = request.fail_if_exists {
                query.append_pair("fail_if_exists", &fail_if_exists.to_string());
            }
        }
        append_etag(&mut url, "if_match_etag", request.if_match_etag.as_deref());
        let response = self.send(|client| client.put(url.clone()).body(data.clone())).await?;
        let body = response.bytes().await.unwrap();
        Ok(WriteResponse {
            write_response_type: Some(WriteResponseType::ResourceInfo(serde_json::from_slice(&body).unwrap())),
        })
    }

    async fn delete(&mut self, request: DeleteRequest) -> Result<DeleteResponse, Status> {
        let mut url = self.url(&format!("{}", encode(&request.resource_address)));
        append_etag(&mut url, "if_match_etag", request.if_match_etag.as_deref());
        self.send(|client| client.delete(url.clone())).await?;
        Ok(DeleteResponse {})
    }

    async fn copy(&mut self, request: CopyRequest) -> Result<CopyResponse, Status> {
        let mut url = self.url(&format!("{}/copy", encode(&request.source_resource_address)));
        // The conditions are query parameters; unpack the proto oneof into them.
        append_etag(
            &mut url,
            "if_match_source_etag",
            request.if_match_source_etag.as_deref(),
        );
        append_etag(
            &mut url,
            "if_match_destination_etag",
            request.if_match_destination_etag(),
        );
        if request.fail_if_exists() {
            url.query_pairs_mut().append_pair("fail_if_exists", "true");
        }
        let body = CopyRequestBody {
            destination_resource_address: request.destination_resource_address.clone(),
        };
        let response = self.send(|client| client.post(url.clone()).json(&body)).await?;
        Ok(serde_json::from_slice(&response.bytes().await.unwrap()).unwrap())
    }

    async fn move_object(&mut self, request: MoveRequest) -> Result<MoveResponse, Status> {
        let mut url = self.url(&format!("{}/move", encode(&request.source_resource_address)));
        // The conditions are query parameters; unpack the proto oneof into them.
        append_etag(
            &mut url,
            "if_match_source_etag",
            request.if_match_source_etag.as_deref(),
        );
        append_etag(
            &mut url,
            "if_match_destination_etag",
            request.if_match_destination_etag(),
        );
        if request.fail_if_exists() {
            url.query_pairs_mut().append_pair("fail_if_exists", "true");
        }
        let body = MoveRequestBody {
            destination_resource_address: request.destination_resource_address.clone(),
        };
        let response = self.send(|client| client.post(url.clone()).json(&body)).await?;
        Ok(serde_json::from_slice(&response.bytes().await.unwrap()).unwrap())
    }
}
