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

use std::borrow::Cow;

use enum_map::Enum;
use serde::{de::Error as _, Deserialize, Deserializer, Serialize, Serializer};
use strum::{EnumString, IntoStaticStr};

#[derive(Clone, Copy, Debug, Enum, EnumString, Eq, IntoStaticStr, PartialEq)]
pub enum Operation {
    #[strum(serialize = "capabilities.list_routes")]
    CapabilitiesListRoutes,
    #[strum(serialize = "capabilities.list_services")]
    CapabilitiesListServices,
    #[strum(serialize = "capabilities.list_top_level_addresses")]
    CapabilitiesListTopLevelAddresses,
    #[strum(serialize = "discovery.list_services")]
    DiscoveryListServices,
    #[strum(serialize = "file_folder.create_folder")]
    FileFolderCreateFolder,
    #[strum(serialize = "file_folder.delete_folder")]
    FileFolderDeleteFolder,
    #[strum(serialize = "file_folder.get_folder_mode")]
    FileFolderGetFolderMode,
    #[strum(serialize = "file_folder.list")]
    FileFolderList,
    #[strum(serialize = "file_folder.list_stat")]
    FileFolderListStat,
    #[strum(serialize = "file_object.abort_multipart_upload")]
    FileObjectAbortMultipartUpload,
    #[strum(serialize = "file_object.complete_multipart_upload")]
    FileObjectCompleteMultipartUpload,
    #[strum(serialize = "file_object.complete_redirect_upload")]
    FileObjectCompleteRedirectUpload,
    #[strum(serialize = "file_object.copy")]
    FileObjectCopy,
    #[strum(serialize = "file_object.delete")]
    FileObjectDelete,
    #[strum(serialize = "file_object.enumerate")]
    FileObjectEnumerate,
    #[strum(serialize = "file_object.fetch_write_type_info")]
    FileObjectFetchWriteTypeInfo,
    #[strum(serialize = "file_object.get_native_metadata_support")]
    FileObjectGetNativeMetadataSupport,
    #[strum(serialize = "file_object.get_optimistic_locking_support")]
    FileObjectGetOptimisticLockingSupport,
    #[strum(serialize = "file_object.is_read_only")]
    FileObjectIsReadOnly,
    #[strum(serialize = "file_object.move")]
    FileObjectMove,
    #[strum(serialize = "file_object.read")]
    FileObjectRead,
    #[strum(serialize = "file_object.read_from_address")]
    FileObjectReadFromAddress,
    #[strum(serialize = "file_object.stat")]
    FileObjectStat,
    #[strum(serialize = "file_object.upload_part")]
    FileObjectUploadPart,
    #[strum(serialize = "file_object.write")]
    FileObjectWrite,
    #[strum(serialize = "metadata.delete_metadata")]
    MetadataDeleteMetadata,
    #[strum(serialize = "metadata.delete_metadata_batch")]
    MetadataDeleteMetadataBatch,
    #[strum(serialize = "metadata.get_metadata")]
    MetadataGetMetadata,
    #[strum(serialize = "metadata.get_metadata_batch")]
    MetadataGetMetadataBatch,
    #[strum(serialize = "metadata.query_metadata")]
    MetadataQueryMetadata,
    #[strum(serialize = "metadata.update_metadata")]
    MetadataUpdateMetadata,
    #[strum(serialize = "metadata.update_metadata_batch")]
    MetadataUpdateMetadataBatch,
    #[strum(serialize = "versioning.enumerate_versions")]
    VersioningEnumerateVersions,
    #[strum(serialize = "versioning.is_versioned")]
    VersioningIsVersioned,
}

impl<'de> Deserialize<'de> for Operation {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let name = Cow::<str>::deserialize(deserializer)?;

        name.parse()
            .map_err(|_| D::Error::custom(format_args!("unknown access log operation {name:?}")))
    }
}

impl Serialize for Operation {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(self.into())
    }
}
