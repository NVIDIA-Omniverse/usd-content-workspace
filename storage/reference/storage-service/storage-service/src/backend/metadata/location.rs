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

use bytes::BufMut;
use snafu::{Location, OptionExt, ResultExt, Snafu};

use crate::backend::metadata::ResourceLocation;

#[derive(Debug, Snafu)]
#[snafu(visibility(pub), module, context(suffix(false)))]
pub enum LocationDecodeError {
    #[snafu(display("buffer is too short"))]
    BufferTooShort {
        #[snafu(provide, implicit)]
        location: Location,
    },

    #[snafu(display("unknown location tag {tag}"))]
    UnknownTag {
        tag: u8,
        #[snafu(provide, implicit)]
        location: Location,
    },

    #[snafu(display("component is not a utf-8 encoded string"))]
    Utf8Decode {
        source: std::str::Utf8Error,
        #[snafu(provide, implicit)]
        location: Location,
    },
}

/// A view of a resource location below the canonicalization layer, which never passes on a resource identity. It
/// carries the fields of the location rather than a reference to it, so that a key can be built from string slices
/// without allocating a location.
#[derive(Debug, Clone, Copy, Eq, PartialEq, Hash)]
pub enum ResourceLocationRef<'a> {
    ResourceAddress(&'a str),
    ContentAtResourceAddress {
        resource_address: &'a str,
        resource_etag: &'a str,
    },
    FolderAddress(&'a str),
}

impl<'a> ResourceLocationRef<'a> {
    const TAG_ADDRESS: u8 = 0;
    const TAG_CONTENT: u8 = 1;
    const TAG_FOLDER: u8 = 2;

    /// # Panics
    ///
    /// Panics on a resource identity, which `UriCanonicalization` rewrites into the content at its resource address.
    pub fn new(location: &'a ResourceLocation) -> Self {
        match location {
            ResourceLocation::ResourceAddress(address, _) => Self::ResourceAddress(address),
            ResourceLocation::ContentAtResourceAddress(content, _) => Self::ContentAtResourceAddress {
                resource_address: &content.resource_address,
                resource_etag: content.resource_etag.as_str(),
            },
            ResourceLocation::FolderAddress(address, _) => Self::FolderAddress(address),
            ResourceLocation::ResourceIdentity(_) => {
                unreachable!("resource identity reached a layer below the canonicalization")
            },
        }
    }

    /// Returns the key of the location in `metadata_v2`: a tag of its kind followed by its length-prefixed components.
    pub fn encode(self) -> Vec<u8> {
        let mut buffer = Vec::with_capacity(1 + self.components().map(|value| 4 + value.len()).sum::<usize>());
        self.encode_into(&mut buffer);

        buffer
    }

    /// Appends the encoded location, see [`Self::encode`].
    pub fn encode_into(self, buffer: &mut impl BufMut) {
        buffer.put_u8(self.tag());
        for component in self.components() {
            buffer.put_u32_le(component.len() as u32);
            buffer.put_slice(component.as_bytes());
        }
    }

    /// Reads an encoded location from the start of a buffer and returns it with the rest of the buffer.
    pub fn decode(value: &'a [u8]) -> Result<(Self, &'a [u8]), LocationDecodeError> {
        use location_decode_error::{BufferTooShort, UnknownTag};

        let (&tag, value) = value.split_first().context(BufferTooShort)?;
        let (first, value) = decode_component(value)?;
        match tag {
            Self::TAG_ADDRESS => Ok((Self::ResourceAddress(first), value)),
            Self::TAG_CONTENT => {
                let (resource_etag, value) = decode_component(value)?;
                let location = Self::ContentAtResourceAddress {
                    resource_address: first,
                    resource_etag,
                };

                Ok((location, value))
            },
            Self::TAG_FOLDER => Ok((Self::FolderAddress(first), value)),
            tag => UnknownTag { tag }.fail(),
        }
    }

    fn tag(self) -> u8 {
        match self {
            Self::ResourceAddress(_) => Self::TAG_ADDRESS,
            Self::ContentAtResourceAddress { .. } => Self::TAG_CONTENT,
            Self::FolderAddress(_) => Self::TAG_FOLDER,
        }
    }

    fn components(self) -> impl Iterator<Item = &'a str> {
        let (first, second) = match self {
            Self::ResourceAddress(address) | Self::FolderAddress(address) => (address, None),
            Self::ContentAtResourceAddress {
                resource_address,
                resource_etag,
            } => (resource_address, Some(resource_etag)),
        };

        std::iter::once(first).chain(second)
    }
}

/// Reads a length-prefixed string, see [`ResourceLocationRef::encode`].
fn decode_component(value: &[u8]) -> Result<(&str, &[u8]), LocationDecodeError> {
    use location_decode_error::{BufferTooShort, Utf8Decode};

    let (length, value) = value.split_first_chunk::<4>().context(BufferTooShort)?;
    let (component, value) = value
        .split_at_checked(u32::from_le_bytes(*length) as usize)
        .context(BufferTooShort)?;

    Ok((str::from_utf8(component).context(Utf8Decode)?, value))
}
