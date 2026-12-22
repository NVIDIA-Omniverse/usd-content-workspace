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

use indexmap::IndexMap;
use moka::Equivalent;
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use crate::backend::metadata::{
    location::ResourceLocationRef, ResourceLocation, UserMetadataValue, DEFAULT_NAMESPACE_NAME,
};

pub type QueryValue = IndexMap<String, UserMetadataValue>;

#[derive(Debug, Clone, Copy, Eq, PartialEq)]
pub enum ValueOrToken<V, T> {
    Value(V),
    Token(T),
}

#[cfg(test)]
impl<V, T> ValueOrToken<V, T> {
    #[track_caller]
    pub fn unwrap_token(self) -> T {
        match self {
            Self::Value(_) => panic!("called `ValueOrToken::unwrap_token()` on a `Value` value"),
            Self::Token(t) => t,
        }
    }
}

#[derive(Default, Debug, Clone, Copy, Eq, PartialEq, Hash, get_size2::GetSize)]
pub enum Namespace<T> {
    #[default]
    Default,
    Explicit(T),
}

impl<T> Namespace<T> {
    pub fn from_value(value: T) -> Self
    where
        T: AsRef<str>,
    {
        if value.as_ref() == DEFAULT_NAMESPACE_NAME {
            Self::Default
        } else {
            Self::Explicit(value)
        }
    }

    pub fn from_option(value: Option<T>) -> Self
    where
        T: AsRef<str>,
    {
        value.map(Self::from_value).unwrap_or_else(|| Self::Default)
    }

    pub fn to_ref(&self) -> Namespace<&str>
    where
        T: AsRef<str>,
    {
        match self {
            Self::Default => Namespace::Default,
            Self::Explicit(ref value) => Namespace::Explicit(value.as_ref()),
        }
    }

    pub fn as_str(&self) -> &str
    where
        T: AsRef<str>,
    {
        match self {
            Self::Default => DEFAULT_NAMESPACE_NAME,
            Self::Explicit(ref value) => value.as_ref(),
        }
    }

    pub fn into_owned(self) -> Namespace<String>
    where
        T: Into<String>,
    {
        match self {
            Self::Default => Namespace::Default,
            Self::Explicit(value) => Namespace::Explicit(value.into()),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub enum PointReadValue {
    #[serde(rename = "value")]
    Value(UserMetadataValue),
    #[serde(rename = "missing")]
    Missing,
}

#[derive(Debug, Clone, Serialize)]
pub enum PointReadValueRef<'a> {
    #[serde(rename = "value")]
    Value(&'a UserMetadataValue),
    #[serde(rename = "missing")]
    Missing,
}

/// A key of the L1 cache: the key of a value and the generation of the group of its location, if the location has an
/// legacy resource URI hint. A write of any location of a group replaces the generation of the group, so that the values cached under
/// the previous generation are no longer read.
#[derive(Debug, Clone, Eq, PartialEq, get_size2::GetSize)]
pub struct L1Key {
    pub generation: Option<Generation>,
    pub key: AnyKey,
}

impl L1Key {
    pub fn to_view(&self) -> L1KeyRef<'_> {
        L1KeyRef {
            generation: self.generation,
            key: self.key.to_view(),
        }
    }
}

impl std::hash::Hash for L1Key {
    fn hash<H: std::hash::Hasher>(&self, state: &mut H) {
        self.to_view().hash(state);
    }
}

#[derive(Debug, Clone, Copy, Eq, PartialEq, Hash)]
pub struct L1KeyRef<'a> {
    pub generation: Option<Generation>,
    pub key: AnyKeyRef<'a>,
}

impl L1KeyRef<'_> {
    pub fn to_owned(self) -> L1Key {
        L1Key {
            generation: self.generation,
            key: self.key.to_owned(),
        }
    }
}

impl Equivalent<L1Key> for L1KeyRef<'_> {
    fn equivalent(&self, key: &L1Key) -> bool {
        self == &key.to_view()
    }
}

/// The generation of a group in the L1 cache, see [`L1Key`].
#[derive(Debug, Clone, Copy, Eq, PartialEq, Hash)]
pub struct Generation(Uuid);

impl Generation {
    pub fn new_random() -> Self {
        Self(Uuid::new_v4())
    }
}

impl get_size2::GetSize for Generation {
    fn get_heap_size(&self) -> usize {
        0
    }
}

/// The cached values of the locations of a namespace that share a legacy resource URI hint, which a write or a delete of
/// a key of any of them invalidates at once.
#[derive(Debug, Clone, Eq, PartialEq, get_size2::GetSize)]
pub enum GroupKey {
    /// The values of one key.
    PointRead {
        hint: String,
        namespace: Namespace<String>,
        metadata_key: String,
    },
    /// The query results.
    Query { hint: String, namespace: Namespace<String> },
}

impl GroupKey {
    pub fn to_ref(&self) -> GroupKeyRef<'_> {
        match self {
            Self::PointRead {
                hint,
                namespace,
                metadata_key,
            } => GroupKeyRef::PointRead {
                hint,
                namespace: namespace.to_ref(),
                metadata_key,
            },
            Self::Query { hint, namespace } => GroupKeyRef::Query {
                hint,
                namespace: namespace.to_ref(),
            },
        }
    }
}

impl std::hash::Hash for GroupKey {
    fn hash<H: std::hash::Hasher>(&self, state: &mut H) {
        self.to_ref().hash(state);
    }
}

#[derive(Debug, Clone, Copy, Eq, PartialEq, Hash)]
pub enum GroupKeyRef<'a> {
    PointRead {
        hint: &'a str,
        namespace: Namespace<&'a str>,
        metadata_key: &'a str,
    },
    Query {
        hint: &'a str,
        namespace: Namespace<&'a str>,
    },
}

impl<'a> GroupKeyRef<'a> {
    pub fn to_owned(self) -> GroupKey {
        match self {
            Self::PointRead {
                hint,
                namespace,
                metadata_key,
            } => GroupKey::PointRead {
                hint: hint.into(),
                namespace: namespace.into_owned(),
                metadata_key: metadata_key.into(),
            },
            Self::Query { hint, namespace } => GroupKey::Query {
                hint: hint.into(),
                namespace: namespace.into_owned(),
            },
        }
    }

    /// Returns the group of the query results of the locations of this group.
    pub fn to_query_group(self) -> GroupKeyRef<'a> {
        match self {
            Self::PointRead { hint, namespace, .. } | Self::Query { hint, namespace } => {
                GroupKeyRef::Query { hint, namespace }
            },
        }
    }
}

impl Equivalent<GroupKey> for GroupKeyRef<'_> {
    fn equivalent(&self, key: &GroupKey) -> bool {
        self == &key.to_ref()
    }
}

/// What a write or a delete of a key of a resource location invalidates, see [`InvalidationRef`].
pub enum Invalidation {
    Group(GroupKey),
    Location(PointReadKey),
}

impl Invalidation {
    pub fn new(resource_location: &ResourceLocation, metadata_key: &str, namespace: Option<&str>) -> Self {
        let namespace = Namespace::from_option(namespace).into_owned();
        match resource_location.legacy_resource_uri_hint() {
            Some(hint) => Self::Group(GroupKey::PointRead {
                hint: hint.as_str().to_owned(),
                namespace,
                metadata_key: metadata_key.to_owned(),
            }),
            None => Self::Location(PointReadKey {
                location: ResourceLocationRef::new(resource_location).into(),
                metadata_key: metadata_key.to_owned(),
                namespace,
            }),
        }
    }

    pub fn to_ref(&self) -> InvalidationRef<'_> {
        match self {
            Self::Group(group) => InvalidationRef::Group(group.to_ref()),
            Self::Location(key) => InvalidationRef::Location(key.to_ref()),
        }
    }
}

/// What a write or a delete of a key of a location invalidates: the group of the values of the key and the group of
/// the query results if the location has a legacy resource URI hint, and otherwise the value of the key and the query of the
/// location.
#[derive(Debug, Clone, Copy)]
pub enum InvalidationRef<'a> {
    Group(GroupKeyRef<'a>),
    Location(PointReadKeyRef<'a>),
}

#[derive(Debug, Clone, Eq, PartialEq, get_size2::GetSize)]
pub enum AnyKey {
    PointRead(PointReadKey),
    Query(QueryKey),
}

impl AnyKey {
    pub fn to_view<'a>(&'a self) -> AnyKeyRef<'a> {
        match self {
            Self::PointRead(key) => AnyKeyRef::PointRead(key.to_ref()),
            Self::Query(key) => AnyKeyRef::Query(key.to_ref()),
        }
    }
}

impl std::hash::Hash for AnyKey {
    fn hash<H: std::hash::Hasher>(&self, state: &mut H) {
        self.to_view().hash(state);
    }
}

#[derive(Debug, Clone, Copy, Eq, PartialEq, Hash)]
pub enum AnyKeyRef<'a> {
    PointRead(PointReadKeyRef<'a>),
    Query(QueryKeyRef<'a>),
}

impl AnyKeyRef<'_> {
    pub fn to_owned(self) -> AnyKey {
        match self {
            Self::PointRead(value) => AnyKey::PointRead(value.to_owned()),
            Self::Query(value) => AnyKey::Query(value.to_owned()),
        }
    }
}

impl Equivalent<AnyKey> for AnyKeyRef<'_> {
    fn equivalent(&self, key: &AnyKey) -> bool {
        self == &key.to_view()
    }
}

#[derive(Debug, Clone, Eq, PartialEq, get_size2::GetSize)]
pub struct PointReadKey {
    pub location: ResourceLocationKey,
    pub metadata_key: String,
    pub namespace: Namespace<String>,
}

impl PointReadKey {
    pub fn to_ref<'a>(&'a self) -> PointReadKeyRef<'a> {
        PointReadKeyRef {
            location: self.location.to_ref(),
            metadata_key: &self.metadata_key,
            namespace: self.namespace.to_ref(),
        }
    }
}

#[derive(Debug, Clone, Eq, PartialEq, get_size2::GetSize)]
pub struct QueryKey {
    pub location: ResourceLocationKey,
    pub namespace: Namespace<String>,
}

impl QueryKey {
    pub fn to_ref<'a>(&'a self) -> QueryKeyRef<'a> {
        QueryKeyRef {
            location: self.location.to_ref(),
            namespace: self.namespace.to_ref(),
        }
    }
}

/// A key of a point read with the resource location it reads, which keeps the legacy resource URI hint for the
/// backend.
#[derive(Debug, Clone, Copy)]
pub struct ExpandedPointReadKeyRef<'a> {
    pub resource_location: &'a ResourceLocation,
    pub metadata_key: &'a str,
    pub namespace: Namespace<&'a str>,
}

impl<'a> ExpandedPointReadKeyRef<'a> {
    pub fn to_point_read_key_ref(self) -> PointReadKeyRef<'a> {
        PointReadKeyRef {
            location: ResourceLocationRef::new(self.resource_location),
            metadata_key: self.metadata_key,
            namespace: self.namespace,
        }
    }

    pub fn group(self) -> Option<GroupKeyRef<'a>> {
        self.resource_location
            .legacy_resource_uri_hint()
            .map(|hint| GroupKeyRef::PointRead {
                hint: hint.as_str(),
                namespace: self.namespace,
                metadata_key: self.metadata_key,
            })
    }
}

#[derive(Debug, Clone, Copy, Eq, PartialEq, Hash)]
pub struct PointReadKeyRef<'a> {
    pub location: ResourceLocationRef<'a>,
    pub metadata_key: &'a str,
    pub namespace: Namespace<&'a str>,
}

impl PointReadKeyRef<'_> {
    pub fn to_owned(self) -> PointReadKey {
        PointReadKey {
            location: self.location.into(),
            metadata_key: self.metadata_key.into(),
            namespace: self.namespace.into_owned(),
        }
    }
}

/// A key of a query with the resource location it queries, see [`ExpandedPointReadKeyRef`].
#[derive(Debug, Clone, Copy)]
pub struct ExpandedQueryKeyRef<'a> {
    pub resource_location: &'a ResourceLocation,
    pub namespace: Namespace<&'a str>,
}

impl<'a> ExpandedQueryKeyRef<'a> {
    pub fn to_query_key_ref(self) -> QueryKeyRef<'a> {
        QueryKeyRef {
            location: ResourceLocationRef::new(self.resource_location),
            namespace: self.namespace,
        }
    }

    pub fn group(self) -> Option<GroupKeyRef<'a>> {
        self.resource_location
            .legacy_resource_uri_hint()
            .map(|hint| GroupKeyRef::Query {
                hint: hint.as_str(),
                namespace: self.namespace,
            })
    }
}

#[derive(Debug, Clone, Copy, Eq, PartialEq, Hash)]
pub struct QueryKeyRef<'a> {
    pub location: ResourceLocationRef<'a>,
    pub namespace: Namespace<&'a str>,
}

impl QueryKeyRef<'_> {
    pub fn to_owned(self) -> QueryKey {
        QueryKey {
            location: self.location.into(),
            namespace: self.namespace.into_owned(),
        }
    }
}

#[derive(Debug, Clone, Eq, PartialEq, get_size2::GetSize)]
#[allow(clippy::enum_variant_names)]
pub enum ResourceLocationKey {
    ResourceAddress(String),
    ContentAtResourceAddress {
        resource_address: String,
        resource_etag: String,
    },
    FolderAddress(String),
}

impl ResourceLocationKey {
    pub fn to_ref(&self) -> ResourceLocationRef<'_> {
        match self {
            Self::ResourceAddress(address) => ResourceLocationRef::ResourceAddress(address),
            Self::ContentAtResourceAddress {
                resource_address,
                resource_etag,
            } => ResourceLocationRef::ContentAtResourceAddress {
                resource_address,
                resource_etag,
            },
            Self::FolderAddress(address) => ResourceLocationRef::FolderAddress(address),
        }
    }
}

impl From<ResourceLocationRef<'_>> for ResourceLocationKey {
    fn from(location: ResourceLocationRef<'_>) -> Self {
        match location {
            ResourceLocationRef::ResourceAddress(address) => Self::ResourceAddress(address.into()),
            ResourceLocationRef::ContentAtResourceAddress {
                resource_address,
                resource_etag,
            } => Self::ContentAtResourceAddress {
                resource_address: resource_address.into(),
                resource_etag: resource_etag.into(),
            },
            ResourceLocationRef::FolderAddress(address) => Self::FolderAddress(address.into()),
        }
    }
}

#[derive(Debug, Clone)]
pub enum Event {
    Reconnect,
    PointReadKeyInvalidate(PointReadKey),
    QueryKeyInvalidate(QueryKey),
    GroupInvalidate(GroupKey),
}
