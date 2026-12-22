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

//! A protobuf codec whose message that fails to decode is INVALID_ARGUMENT rather than INTERNAL.

use std::marker::PhantomData;

use prost::Message;
use tonic::{
    codec::{BufferSettings, Codec, DecodeBuf, Decoder},
    Status,
};
use tonic_prost::{ProstCodec, ProstEncoder};

/// The codec of the Metadata API v1beta2. A request that does not decode as the message of its method, such as one
/// of the shape of the draft of the API, is an invalid argument of the client, not an error of the service.
#[derive(Debug, Clone)]
pub struct InvalidArgumentProstCodec<T, U> {
    inner: ProstCodec<T, U>,
}

impl<T, U> Default for InvalidArgumentProstCodec<T, U> {
    fn default() -> Self {
        Self {
            inner: ProstCodec::default(),
        }
    }
}

impl<T, U> Codec for InvalidArgumentProstCodec<T, U>
where
    T: Message + Send + 'static,
    U: Message + Default + Send + 'static,
{
    type Encode = T;
    type Decode = U;
    type Encoder = ProstEncoder<T>;
    type Decoder = InvalidArgumentProstDecoder<U>;

    fn encoder(&mut self) -> Self::Encoder {
        self.inner.encoder()
    }

    fn decoder(&mut self) -> Self::Decoder {
        InvalidArgumentProstDecoder {
            buffer_settings: self.inner.decoder().buffer_settings(),
            _message: PhantomData,
        }
    }
}

#[derive(Debug, Clone)]
pub struct InvalidArgumentProstDecoder<U> {
    buffer_settings: BufferSettings,
    _message: PhantomData<U>,
}

impl<U: Message + Default> Decoder for InvalidArgumentProstDecoder<U> {
    type Item = U;
    type Error = Status;

    fn decode(&mut self, buf: &mut DecodeBuf<'_>) -> Result<Option<Self::Item>, Self::Error> {
        U::decode(buf)
            .map(Some)
            .map_err(|error| Status::invalid_argument(format!("failed to decode Protobuf message: {error}")))
    }

    fn buffer_settings(&self) -> BufferSettings {
        self.buffer_settings
    }
}
