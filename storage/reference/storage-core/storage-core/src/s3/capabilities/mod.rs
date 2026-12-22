// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

pub mod v1alpha;
pub mod v1beta;

use tracing::instrument;

use super::service::Storage;

impl Storage {
    /// The route wildcard patterns this backend serves, shared by every capabilities API version.
    #[instrument(name = "s3::route_patterns_internal", skip_all)]
    pub(crate) async fn route_patterns_internal(&self) -> Vec<String> {
        // When unconfigured endpoints are allowed, start with the broad wildcards that cover
        // all AWS S3 buckets.  When blocked, omit those wildcards so clients only discover
        // the explicitly configured endpoint routes (added below).
        let mut items = if self.config.allow_unconfigured_endpoints {
            vec![
                "https://*.s3.*.amazonaws.com/**".to_string(),
                "https://*.s3-*.amazonaws.com/**".to_string(),
            ]
        } else {
            vec![]
        };

        // Always advertise routes for any configured secret hostnames so that
        // clients can reach them regardless of the allow_unconfigured_endpoints setting.
        let secrets_guard = self.secrets.read().await;
        if let Some(secrets) = &*secrets_guard {
            for key in secrets.keys() {
                items.push(format!("{}/**", key));
            }
        }

        items
    }
}
