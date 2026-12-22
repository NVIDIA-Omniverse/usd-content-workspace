// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

// v1alpha keeps serving the resource identity surface, deprecated in favour of v1beta2.
#[allow(deprecated)]
pub mod v1alpha;
// v1beta keeps serving the resource identity surface, deprecated in favour of v1beta2.
#[allow(deprecated)]
pub mod v1beta;
pub mod v1beta2;

use bytes::Bytes;
use reqwest::Client;
use tonic::Status;
use urlencoding::encode;

use super::{check_status_code, headers_to_header_map, request_with_retries};
use crate::headers::HeadersConfig;

#[derive(Clone)]
pub struct FileFolderRestClient {
    pub client: Client,
    pub port: u16,
    pub headers_config: HeadersConfig,
}

impl FileFolderRestClient {
    pub fn new(port: u16, headers_config: HeadersConfig) -> Self {
        Self {
            client: Client::new(),
            port,
            headers_config,
        }
    }

    pub async fn list(&mut self, path: &str, continuation_handle: Option<&str>) -> Result<Bytes, Status> {
        self.list_page(path, None, continuation_handle).await
    }

    /// Fetches one page of the List at `path`: at most `max_page_size` entries, continuing from
    /// `continuation_handle`. The service picks the page size when `max_page_size` is `None`.
    pub async fn list_page(
        &mut self,
        path: &str,
        max_page_size: Option<u32>,
        continuation_handle: Option<&str>,
    ) -> Result<Bytes, Status> {
        let mut query = Vec::new();
        if let Some(max_page_size) = max_page_size {
            query.push(format!("max_page_size={max_page_size}"));
        }
        if let Some(continuation_handle) = continuation_handle {
            query.push(format!("continuation_handle={}", encode(continuation_handle)));
        }
        let mut url = format!("http://localhost:{}/{}", self.port, path);
        if !query.is_empty() {
            url.push('?');
            url.push_str(&query.join("&"));
        }

        let response = request_with_retries(|| {
            self.client
                .get(url.clone())
                .headers(headers_to_header_map(self.headers_config.get_headers()))
                .send()
        })
        .await
        .map_err(|e| check_status_code(e.status().unwrap()).unwrap_err())?;

        let status = response.status();
        check_status_code(status)?;

        let body = response.bytes().await.unwrap();
        Ok(body)
    }

    pub async fn list_stat(&mut self, path: &str, continuation_handle: Option<&str>) -> Result<Bytes, Status> {
        let mut url = format!("http://localhost:{}/{}", self.port, path);

        if let Some(continuation_handle) = continuation_handle {
            url.push_str(&format!("?continuation_handle={}", encode(continuation_handle)));
        }

        let response = request_with_retries(|| {
            self.client
                .get(url.clone())
                .headers(headers_to_header_map(self.headers_config.get_headers()))
                .send()
        })
        .await
        .map_err(|e| check_status_code(e.status().unwrap()).unwrap_err())?;

        let status = response.status();
        check_status_code(status)?;

        let body = response.bytes().await.unwrap();
        Ok(body)
    }

    pub async fn delete_folder(&mut self, path: &str) -> Result<Bytes, Status> {
        let url = format!("http://localhost:{}/{}", self.port, path);

        let response = request_with_retries(|| {
            self.client
                .delete(url.clone())
                .headers(headers_to_header_map(self.headers_config.get_headers()))
                .send()
        })
        .await
        .map_err(|e| check_status_code(e.status().unwrap()).unwrap_err())?;

        let status = response.status();
        check_status_code(status)?;

        let body = response.bytes().await.unwrap();
        Ok(body)
    }

    pub async fn create_folder(&mut self, path: &str) -> Result<(), Status> {
        let url = format!("http://localhost:{}/{}", self.port, path);

        let response = request_with_retries(|| {
            self.client
                .put(url.clone())
                .headers(headers_to_header_map(self.headers_config.get_headers()))
                .send()
        })
        .await
        .map_err(|e| check_status_code(e.status().unwrap()).unwrap_err())?;

        let status = response.status();
        check_status_code(status)?;

        Ok(())
    }

    pub async fn get_folder_mode(&mut self, path: &str) -> Result<Bytes, Status> {
        let url = format!("http://localhost:{}/{}", self.port, path);

        let response = request_with_retries(|| {
            self.client
                .get(url.clone())
                .headers(headers_to_header_map(self.headers_config.get_headers()))
                .send()
        })
        .await
        .map_err(|e| check_status_code(e.status().unwrap()).unwrap_err())?;

        let status = response.status();
        check_status_code(status)?;

        let body = response.bytes().await.unwrap();
        Ok(body)
    }
}
