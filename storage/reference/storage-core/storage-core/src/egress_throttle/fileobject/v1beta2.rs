// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use async_trait::async_trait;

use storage_core_builder::traits::{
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

use crate::egress_throttle::EgressThrottle;

#[async_trait]
impl<S> FileObject for EgressThrottle<S>
where
    S: FileObject,
{
    fn inner(&self) -> Option<&dyn FileObject> {
        Some(&self.inner)
    }

    async fn stat(&self, request: Request<StatRequest>) -> Result<StatResponse> {
        let _permit = self.semaphore.acquire().await;
        self.inner.stat(request).await
    }

    async fn read(&self, request: Request<ReadRequest>) -> Result<BoxStream<ReadResponse>> {
        let _permit = self.semaphore.acquire().await;
        self.inner.read(request).await
    }

    async fn write(
        &self,
        request: Request<WriteParameters>,
        data_future: BoxFuture<Bytes>,
    ) -> Result<BoxStream<WriteResponse>> {
        let _permit = self.semaphore.acquire().await;
        self.inner.write(request, data_future).await
    }

    async fn delete(&self, request: Request<DeleteRequest>) -> Result<DeleteResponse> {
        let _permit = self.semaphore.acquire().await;
        self.inner.delete(request).await
    }

    async fn abort_multipart_upload(
        &self,
        request: Request<AbortMultipartUploadRequest>,
    ) -> Result<AbortMultipartUploadResponse> {
        let _permit = self.semaphore.acquire().await;
        self.inner.abort_multipart_upload(request).await
    }

    async fn complete_multipart_upload(
        &self,
        request: Request<CompleteMultipartUploadRequest>,
    ) -> Result<CompleteMultipartUploadResponse> {
        let _permit = self.semaphore.acquire().await;
        self.inner.complete_multipart_upload(request).await
    }

    async fn upload_part(&self, request: Request<UploadPartRequest>) -> Result<UploadPartResponse> {
        let _permit = self.semaphore.acquire().await;
        self.inner.upload_part(request).await
    }

    async fn complete_redirect_upload(
        &self,
        request: Request<CompleteRedirectUploadRequest>,
    ) -> Result<CompleteRedirectUploadResponse> {
        let _permit = self.semaphore.acquire().await;
        self.inner.complete_redirect_upload(request).await
    }

    async fn fetch_write_type_info(
        &self,
        request: Request<FetchWriteTypeInfoRequest>,
    ) -> Result<FetchWriteTypeInfoResponse> {
        let _permit = self.semaphore.acquire().await;
        self.inner.fetch_write_type_info(request).await
    }

    async fn enumerate(
        &self,
        request: Request<EnumerateRequest>,
        streaming: StreamingOptions,
    ) -> Result<BoxStream<EnumerateResponseWithContinueToken>> {
        let _permit = self.semaphore.acquire().await;
        self.inner.enumerate(request, streaming).await
    }

    async fn copy(&self, request: Request<CopyRequest>) -> Result<CopyResponse> {
        let _permit = self.semaphore.acquire().await;
        self.inner.copy(request).await
    }

    async fn move_object(&self, request: Request<MoveRequest>) -> Result<MoveResponse> {
        let _permit = self.semaphore.acquire().await;
        self.inner.move_object(request).await
    }
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;

    use storage_core_util::semaphore::Semaphore;
    use tokio::sync::Notify;

    use super::*;

    /// Holds every call open until released, recording the peak number of concurrent calls.
    struct CountingBackend {
        release: Arc<Notify>,
        inside: Arc<AtomicUsize>,
        max_inside: Arc<AtomicUsize>,
    }

    impl CountingBackend {
        async fn record_call(&self) {
            let now = self.inside.fetch_add(1, Ordering::SeqCst) + 1;
            self.max_inside.fetch_max(now, Ordering::SeqCst);
            self.release.notified().await;
            self.inside.fetch_sub(1, Ordering::SeqCst);
        }
    }

    #[async_trait]
    impl FileObject for CountingBackend {
        fn inner(&self) -> Option<&dyn FileObject> {
            None
        }

        async fn copy(&self, _request: Request<CopyRequest>) -> Result<CopyResponse> {
            self.record_call().await;
            Ok(CopyResponse::default())
        }

        async fn move_object(&self, _request: Request<MoveRequest>) -> Result<MoveResponse> {
            self.record_call().await;
            Ok(MoveResponse::default())
        }
    }

    #[tokio::test]
    async fn address_copy_and_move_share_the_egress_permit() {
        let release = Arc::new(Notify::new());
        let inside = Arc::new(AtomicUsize::new(0));
        let max_inside = Arc::new(AtomicUsize::new(0));
        let throttle = Arc::new(EgressThrottle::new(
            CountingBackend {
                release: release.clone(),
                inside: inside.clone(),
                max_inside: max_inside.clone(),
            },
            Arc::new(Semaphore::new(1, "egress_v1beta2_address_copy_move_test")),
        ));

        let copy = {
            let throttle = throttle.clone();
            tokio::spawn(async move { throttle.copy(Request::new(CopyRequest::default())).await })
        };
        let move_object = {
            let throttle = throttle.clone();
            tokio::spawn(async move { throttle.move_object(Request::new(MoveRequest::default())).await })
        };

        for _ in 0..8 {
            tokio::task::yield_now().await;
        }
        assert_eq!(inside.load(Ordering::SeqCst), 1);
        assert_eq!(max_inside.load(Ordering::SeqCst), 1);

        release.notify_one();
        release.notify_one();
        let (copy_result, move_result) = tokio::join!(copy, move_object);
        copy_result.unwrap().unwrap();
        move_result.unwrap().unwrap();
        assert_eq!(max_inside.load(Ordering::SeqCst), 1);
    }
}
