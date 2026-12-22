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

pub mod access_layer;
pub mod capabilities;
pub mod service;

/// Generated protobuf and gRPC types for the UserInfo API.
pub mod proto {
    pub mod v1beta {
        tonic::include_proto!("nvidia.omniverse.userinfo.v1beta");
    }

    pub mod v1alpha {
        tonic::include_proto!("nvidia.omniverse.userinfo.v1alpha");
    }

    pub const USER_INFO_SERVICE_NAMES: [&str; 2] = [
        v1beta::user_info_service_server::SERVICE_NAME,
        v1alpha::user_info_service_server::SERVICE_NAME,
    ];

    pub const FILE_DESCRIPTOR_SET: &[u8] =
        tonic::include_file_descriptor_set!("userinfo_descriptor");
}
