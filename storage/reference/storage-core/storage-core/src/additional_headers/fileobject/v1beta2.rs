// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use async_trait::async_trait;

use crate::traits::{
    error::Result,
    fileobject::v1beta2::{
        AbortMultipartUploadRequest, AbortMultipartUploadResponse, CompleteMultipartUploadRequest,
        CompleteMultipartUploadResponse, CompleteRedirectUploadRequest, CompleteRedirectUploadResponse, CopyRequest,
        CopyResponse, DeleteRequest, DeleteResponse, EnumerateRequest, EnumerateResponseWithContinueToken,
        FetchWriteTypeInfoRequest, FetchWriteTypeInfoResponse, FileObject, MoveRequest, MoveResponse, ReadRequest,
        ReadResponse, StatRequest, StatResponse, UploadPartRequest, UploadPartResponse, WriteParameters, WriteResponse,
    },
    BoxFuture, BoxStream, Bytes, Request, StreamingOptions,
};

use super::super::AdditionalHeaderManager;

#[async_trait]
impl<S> FileObject for AdditionalHeaderManager<S>
where
    S: FileObject + Send + Sync,
{
    fn inner(&self) -> Option<&dyn FileObject> {
        Some(&self.inner)
    }

    async fn stat(&self, mut request: Request<StatRequest>) -> Result<StatResponse> {
        let additional_headers = self.parse(&request)?;
        request.extensions_mut().insert(additional_headers);

        self.inner.stat(request).await
    }

    async fn read(&self, mut request: Request<ReadRequest>) -> Result<BoxStream<ReadResponse>> {
        let additional_headers = self.parse(&request)?;
        request.extensions_mut().insert(additional_headers);

        self.inner.read(request).await
    }

    async fn write(
        &self,
        mut request: Request<WriteParameters>,
        data_future: BoxFuture<Bytes>,
    ) -> Result<BoxStream<WriteResponse>> {
        let additional_headers = self.parse(&request)?;
        request.extensions_mut().insert(additional_headers);

        self.inner.write(request, data_future).await
    }

    async fn delete(&self, mut request: Request<DeleteRequest>) -> Result<DeleteResponse> {
        let additional_headers = self.parse(&request)?;
        request.extensions_mut().insert(additional_headers);

        self.inner.delete(request).await
    }

    async fn abort_multipart_upload(
        &self,
        mut request: Request<AbortMultipartUploadRequest>,
    ) -> Result<AbortMultipartUploadResponse> {
        let additional_headers = self.parse(&request)?;
        request.extensions_mut().insert(additional_headers);

        self.inner.abort_multipart_upload(request).await
    }

    async fn complete_multipart_upload(
        &self,
        mut request: Request<CompleteMultipartUploadRequest>,
    ) -> Result<CompleteMultipartUploadResponse> {
        let additional_headers = self.parse(&request)?;
        request.extensions_mut().insert(additional_headers);

        self.inner.complete_multipart_upload(request).await
    }

    async fn upload_part(&self, mut request: Request<UploadPartRequest>) -> Result<UploadPartResponse> {
        let additional_headers = self.parse(&request)?;
        request.extensions_mut().insert(additional_headers);

        self.inner.upload_part(request).await
    }

    async fn complete_redirect_upload(
        &self,
        mut request: Request<CompleteRedirectUploadRequest>,
    ) -> Result<CompleteRedirectUploadResponse> {
        let additional_headers = self.parse(&request)?;
        request.extensions_mut().insert(additional_headers);

        self.inner.complete_redirect_upload(request).await
    }

    async fn fetch_write_type_info(
        &self,
        mut request: Request<FetchWriteTypeInfoRequest>,
    ) -> Result<FetchWriteTypeInfoResponse> {
        let additional_headers = self.parse(&request)?;
        request.extensions_mut().insert(additional_headers);

        self.inner.fetch_write_type_info(request).await
    }

    async fn enumerate(
        &self,
        mut request: Request<EnumerateRequest>,
        streaming: StreamingOptions,
    ) -> Result<BoxStream<EnumerateResponseWithContinueToken>> {
        let additional_headers = self.parse(&request)?;
        request.extensions_mut().insert(additional_headers);

        self.inner.enumerate(request, streaming).await
    }

    async fn copy(&self, mut request: Request<CopyRequest>) -> Result<CopyResponse> {
        let additional_headers = self.parse(&request)?;
        request.extensions_mut().insert(additional_headers);

        self.inner.copy(request).await
    }

    async fn move_object(&self, mut request: Request<MoveRequest>) -> Result<MoveResponse> {
        let additional_headers = self.parse(&request)?;
        request.extensions_mut().insert(additional_headers);

        self.inner.move_object(request).await
    }
}

#[cfg(test)]
mod tests {
    use std::sync::{Arc, Mutex};

    use storage_core_util::additional_headers::{AdditionalHeaders, RequestType};

    use super::*;
    use crate::additional_headers::Config;

    struct RecordingBackend {
        seen_headers: Arc<Mutex<Vec<String>>>,
    }

    impl RecordingBackend {
        fn record<T>(&self, request: &Request<T>) {
            let request_id = request
                .extensions()
                .get::<AdditionalHeaders>()
                .expect("forwarding layer must attach additional headers")
                .request_headers(RequestType::Api)
                .find(|(name, _)| name == "x-request-id")
                .map(|(_, value)| value)
                .expect("forwarded x-request-id header");
            self.seen_headers.lock().unwrap().push(request_id);
        }
    }

    #[async_trait]
    impl FileObject for RecordingBackend {
        fn inner(&self) -> Option<&dyn FileObject> {
            None
        }

        async fn copy(&self, request: Request<CopyRequest>) -> Result<CopyResponse> {
            self.record(&request);
            Ok(CopyResponse::default())
        }

        async fn move_object(&self, request: Request<MoveRequest>) -> Result<MoveResponse> {
            self.record(&request);
            Ok(MoveResponse::default())
        }
    }

    #[tokio::test]
    async fn address_copy_and_move_forward_required_headers() {
        let seen_headers = Arc::new(Mutex::new(Vec::new()));
        let manager = AdditionalHeaderManager::new(
            RecordingBackend {
                seen_headers: seen_headers.clone(),
            },
            Config::default(),
        );

        let mut copy = Request::new(CopyRequest::default());
        copy.metadata_mut().insert("x-request-id", "copy-id".parse().unwrap());
        manager.copy(copy).await.unwrap();

        let mut move_request = Request::new(MoveRequest::default());
        move_request
            .metadata_mut()
            .insert("x-request-id", "move-id".parse().unwrap());
        manager.move_object(move_request).await.unwrap();

        let seen = seen_headers.lock().unwrap();
        assert_eq!(seen.as_slice(), ["copy-id", "move-id"]);
    }
}
