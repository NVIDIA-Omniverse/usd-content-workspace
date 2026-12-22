// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use async_stream::stream;
use bytes::Bytes;
use storage_core::traits::fileobject::v1beta2::{
    self, file_object_service_client::FileObjectServiceClient, write_request::WriteRequestType,
    write_response::WriteResponseType, CopyRequest, CopyResponse, DeleteRequest, DeleteResponse, EnumerateRequest,
    EnumerateResponse, MoveRequest, MoveResponse, ReadRequest, ReadResponse, StatRequest, StatResponse,
    WriteParameters, WriteRequest, WriteResponse,
};
use tokio::sync::{mpsc, oneshot};
use tokio_stream::wrappers::ReceiverStream;
use tonic::transport::Channel;
use tonic::{Status, Streaming};

use super::super::{connect_with_retries, request_with_headers_config};
use crate::clients::traits::v1beta2::FileObjectV1Beta2;
use crate::headers::HeadersConfig;

pub struct FileObjectClient {
    client: FileObjectServiceClient<Channel>,
    headers_config: HeadersConfig,
}

impl FileObjectClient {
    pub async fn new(address: impl AsRef<str>, headers_config: HeadersConfig) -> Self {
        let client = connect_with_retries(|| FileObjectServiceClient::connect(address.as_ref().to_owned())).await;
        Self { client, headers_config }
    }
}

/// Forwards a server stream into a channel, so every client hands back the same stream type.
fn forward<T: Send + 'static>(mut stream: Streaming<T>) -> ReceiverStream<Result<T, Status>> {
    let (tx, rx) = mpsc::channel(1);
    tokio::spawn(async move {
        loop {
            match stream.message().await {
                Ok(Some(message)) => {
                    if tx.send(Ok(message)).await.is_err() {
                        break;
                    }
                },
                Ok(None) => break,
                Err(e) => {
                    let _ = tx.send(Err(e)).await;
                    break;
                },
            }
        }
    });
    ReceiverStream::new(rx)
}

#[tonic::async_trait]
impl FileObjectV1Beta2 for FileObjectClient {
    async fn stat(&mut self, request: StatRequest) -> Result<StatResponse, Status> {
        Ok(self
            .client
            .stat(request_with_headers_config(request, &self.headers_config))
            .await?
            .into_inner())
    }

    async fn read(&mut self, request: ReadRequest) -> Result<ReceiverStream<Result<ReadResponse, Status>>, Status> {
        let stream = self
            .client
            .read(request_with_headers_config(request, &self.headers_config))
            .await?
            .into_inner();
        Ok(forward(stream))
    }

    async fn enumerate(
        &mut self,
        request: EnumerateRequest,
    ) -> Result<ReceiverStream<Result<EnumerateResponse, Status>>, Status> {
        let stream = self
            .client
            .enumerate(request_with_headers_config(request, &self.headers_config))
            .await?
            .into_inner();
        Ok(forward(stream))
    }

    async fn write(&mut self, request: WriteParameters, data: Bytes) -> Result<WriteResponse, Status> {
        let (data_tx, data_rx) = oneshot::channel::<()>();
        let write_tx_stream = stream! {
            yield WriteRequest {
                write_request_type: Some(WriteRequestType::Params(request)),
            };
            // Wait for the server to accept the chunks before sending them.
            if data_rx.await.is_ok() {
                for chunk in data.chunks(1024) {
                    yield WriteRequest {
                        write_request_type: Some(WriteRequestType::Chunk(v1beta2::Chunk {
                            chunk: Bytes::copy_from_slice(chunk),
                        })),
                    };
                }
            }
        };
        let mut responses = self
            .client
            .write(request_with_headers_config(write_tx_stream, &self.headers_config))
            .await?
            .into_inner();

        let mut data_tx = Some(data_tx);
        while let Some(response) = responses.message().await? {
            match response.write_response_type {
                Some(WriteResponseType::WriteChunksAccepted(_)) => {
                    if let Some(data_tx) = data_tx.take() {
                        let _ = data_tx.send(());
                    }
                },
                Some(_) => return Ok(response),
                None => return Err(Status::internal("write response without a type")),
            }
        }
        Err(Status::internal("write stream ended without a response"))
    }

    async fn delete(&mut self, request: DeleteRequest) -> Result<DeleteResponse, Status> {
        Ok(self
            .client
            .delete(request_with_headers_config(request, &self.headers_config))
            .await?
            .into_inner())
    }

    async fn copy(&mut self, request: CopyRequest) -> Result<CopyResponse, Status> {
        Ok(self
            .client
            .copy(request_with_headers_config(request, &self.headers_config))
            .await?
            .into_inner())
    }

    async fn move_object(&mut self, request: MoveRequest) -> Result<MoveResponse, Status> {
        Ok(self
            .client
            .r#move(request_with_headers_config(request, &self.headers_config))
            .await?
            .into_inner())
    }
}
