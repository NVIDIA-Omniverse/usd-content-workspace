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

use std::time::Duration;

use bytes::{Bytes, BytesMut};
use fred::{
    clients::{Pool, SubscriberClient},
    interfaces::{ClientLike, EventInterface, LuaInterface, PubsubInterface},
    types::Message,
};
use futures::{future::try_join_all, stream::BoxStream};
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use snafu::{IntoError, ResultExt};
use storage_service_metrics::{
    future::FutureExt,
    utils::{record_metric, record_metric_value},
};
use tracing::{debug, trace, warn};
use uuid::Uuid;

use crate::{
    backend::metadata::{
        cache::{
            l2::{
                error::{Error, InitError, KeyDecodeError},
                metrics::Status,
            },
            types::{
                AnyKeyRef, Event, GroupKeyRef, InvalidationRef, Namespace, PointReadKeyRef, PointReadValue,
                PointReadValueRef, QueryKeyRef, QueryValue, ValueOrToken,
            },
        },
        location::ResourceLocationRef,
    },
    common::error::PrettyPrintErrorExt as _,
};

pub mod error;

mod metrics;

const KEY_TYPE_PREFIX_POINT_READ: &[u8] = b"p:";
const KEY_TYPE_PREFIX_QUERY: &[u8] = b"q:";
const KEY_TYPE_PREFIX_POINT_READ_GROUP: &[u8] = b"gp:";
const KEY_TYPE_PREFIX_QUERY_GROUP: &[u8] = b"gq:";

const EVENT_BACKLOG: usize = 1024;

/// Reads a value, or claims it with an expiring token if it is missing.
const SCRIPT_GET_OR_CLAIM_PX: &str = r#"
local value = redis.call("GET", KEYS[1])
if value then
    return value
end
redis.call("SET", KEYS[1], ARGV[1], "PX", ARGV[2])
return false
"#;

/// Writes a value if it still holds the claim token.
const SCRIPT_SET_IFEQ_PX: &str = r#"
if redis.call("GET", KEYS[1]) == ARGV[2] then
    redis.call("SET", KEYS[1], ARGV[1], "PX", ARGV[3])
end
return false
"#;

/// Reads a field of a group, or claims it with an expiring token if it is missing. `KEYS[1]` is the hash of the
/// fields of the group. Every field expires on its own, and the server drops the hash with its last field.
const SCRIPT_HGET_OR_CLAIM_PX: &str = r#"
local value = redis.call("HGET", KEYS[1], ARGV[1])
if value then
    return value
end
redis.call("HSET", KEYS[1], ARGV[1], ARGV[2])
redis.call("HPEXPIRE", KEYS[1], ARGV[3], "FIELDS", 1, ARGV[1])
return false
"#;

/// Writes a field of a group if it still holds the claim token, see [`SCRIPT_HGET_OR_CLAIM_PX`].
const SCRIPT_HSET_IFEQ_PX: &str = r#"
if redis.call("HGET", KEYS[1], ARGV[1]) == ARGV[3] then
    redis.call("HSET", KEYS[1], ARGV[1], ARGV[2])
    redis.call("HPEXPIRE", KEYS[1], ARGV[4], "FIELDS", 1, ARGV[1])
end
return false
"#;

/// We want to delete keys and publish events in a single call.
const SCRIPT_INVALIDATE: &str = "local reply = redis.call(\"DEL\", unpack(KEYS)); for _, key in ipairs(KEYS) do redis.call(\"PUBLISH\", ARGV[1], key) end; return reply";

/// Write slot claim token.
#[derive(Debug, Clone, Copy, Eq, PartialEq, Serialize, Deserialize)]
pub struct ClaimToken(Uuid);

impl ClaimToken {
    fn new_random() -> Self {
        Self(Uuid::new_v4())
    }
}

/// The L2 cache. Keys of the locations that share a resource URI are grouped, so that a write invalidates them at once.
#[derive(Debug)]
pub struct Cache {
    pool: Pool,
    key_prefix: String,
    invalidation_channel_name: String,
    cache_entry_ttl_ms: i64,
    claim_ttl_ms: i64,
    metrics: metrics::Metrics,
}

impl Cache {
    /// Fails unless the server expires the fields of a hash (`HPEXPIRE`). It asks the server for the command rather
    /// than for its version, which Valkey reports as that of the Redis it is compatible with.
    pub async fn new(
        pool: Pool,
        key_prefix: impl Into<String>,
        cache_entry_ttl: Duration,
        claim_ttl: Duration,
    ) -> Result<Self, InitError> {
        use error::init_error::{CommandInfo, HashFieldExpiryUnsupported};
        use fred::types::{ClusterHash, CustomCommand, Value};

        let reply: Value = pool
            .next()
            .custom(
                CustomCommand::new_static("COMMAND", ClusterHash::Random, false),
                vec!["INFO", "HPEXPIRE"],
            )
            .await
            .map_err(|source| CommandInfo.into_error(source))?;
        if !is_command_info_of_a_known_command(&reply) {
            return HashFieldExpiryUnsupported.fail();
        }

        let key_prefix = key_prefix.into();

        Ok(Self {
            cache_entry_ttl_ms: cache_entry_ttl.as_millis() as i64,
            claim_ttl_ms: claim_ttl.as_millis() as i64,
            invalidation_channel_name: format!("{key_prefix}invalidate"),
            key_prefix,
            metrics: metrics::Metrics::new(),
            pool,
        })
    }

    pub async fn invalidate<'a>(&self, items: impl IntoIterator<Item = InvalidationRef<'a>> + 'a) -> Result<(), Error> {
        use error::error::Command;
        use fred::types::Value;

        let prefix = self.key_prefix.as_bytes();
        let mut keys = Vec::new();
        for item in items {
            match item {
                InvalidationRef::Group(group) => {
                    keys.push(encode_group_key(prefix, group));
                    keys.push(encode_group_key(prefix, group.to_query_group()));
                },
                InvalidationRef::Location(key) => {
                    keys.push(encode_any_key(prefix, AnyKeyRef::PointRead(key)));
                    keys.push(encode_any_key(
                        prefix,
                        AnyKeyRef::Query(QueryKeyRef {
                            location: key.location,
                            namespace: key.namespace,
                        }),
                    ));
                },
            }
        }

        if keys.is_empty() {
            trace!("the keyset is empty, nothing to invalidate");
            return Ok(());
        }

        trace!(?keys, channel = ?self.invalidation_channel_name, "invalidating keys");

        let _: Value = self
            .pool
            .eval(
                SCRIPT_INVALIDATE,
                keys,
                Value::from(self.invalidation_channel_name.as_str()),
            )
            .with_latency_metric(&self.metrics.invalidate_operation_latency)
            .await
            .inspect(record_metric_value(
                &self.metrics.invalidate_operation_results,
                Status::Ok,
            ))
            .inspect_err(record_metric(&self.metrics.invalidate_operation_results))
            .map_err(|source| Command.into_error(source))?;

        Ok(())
    }

    pub async fn read_point_read_values<'a>(
        &self,
        keys: impl IntoIterator<Item = (Option<GroupKeyRef<'a>>, PointReadKeyRef<'a>)> + 'a,
    ) -> Result<Vec<ValueOrToken<PointReadValue, ClaimToken>>, Error> {
        // todo: use a batch operation or a batching script.
        // todo: individual errors shouldn't fail the entire batch.

        let results = try_join_all(
            keys.into_iter()
                .map(|(group, key)| self.read_value(group, AnyKeyRef::PointRead(key))),
        )
        .await?;

        Ok(results)
    }

    pub async fn read_query_value(
        &self,
        group: Option<GroupKeyRef<'_>>,
        key: QueryKeyRef<'_>,
    ) -> Result<ValueOrToken<QueryValue, ClaimToken>, Error> {
        trace!(?group, ?key, "reading a query value");

        self.read_value(group, AnyKeyRef::Query(key)).await
    }

    pub async fn write_point_read_values<'a>(
        &self,
        key_values: impl IntoIterator<
                Item = (
                    Option<GroupKeyRef<'a>>,
                    PointReadKeyRef<'a>,
                    PointReadValueRef<'a>,
                    ClaimToken,
                ),
            > + 'a,
    ) -> Result<(), Error> {
        // todo: a single write must not fail the entire batch
        // todo: we could use request batching

        try_join_all(key_values.into_iter().map(|(group, key, value, token)| {
            trace!(?group, ?key, ?value, ?token, "writing a point-read value");
            self.write_with_token(self.encode_key(group, AnyKeyRef::PointRead(key)), value, token)
        }))
        .await?;
        Ok(())
    }

    pub async fn write_query_value(
        &self,
        group: Option<GroupKeyRef<'_>>,
        key: QueryKeyRef<'_>,
        value: &QueryValue,
        token: ClaimToken,
    ) -> Result<(), Error> {
        trace!(?group, ?key, ?value, ?token, "writing a query value");

        self.write_with_token(self.encode_key(group, AnyKeyRef::Query(key)), value, token)
            .await
    }

    pub async fn event_stream(&self) -> Result<BoxStream<'static, Event>, Error> {
        use async_stream::stream;
        use error::error::{Command, SubscriberInit};
        use tokio::sync::{broadcast::error::RecvError, mpsc::channel};
        use tokio_util::sync::CancellationToken;

        let client = SubscriberClient::new(
            self.pool.client_config().clone(),
            Some(self.pool.perf_config().clone()),
            Some(self.pool.connection_config().clone()),
            self.pool.client_reconnect_policy(),
        );

        debug!("initializing a subscriber client");
        client
            .init()
            .await
            .map_err(|source| SubscriberInit.into_error(source))?;

        #[allow(clippy::let_underscore_future)]
        let _ = client.manage_subscriptions();

        debug!(channel = ?self.invalidation_channel_name, "subscribing to keyspace events");
        client
            .subscribe(&self.invalidation_channel_name)
            .await
            .map_err(|source| Command.into_error(source))?;

        let (event_tx, mut event_rx) = channel(EVENT_BACKLOG);

        let cancel = CancellationToken::new();
        let guard = cancel.clone().drop_guard();
        tokio::spawn(cancel.clone().run_until_cancelled_owned({
            let client = client.clone();
            let event_tx = event_tx.clone();
            async move {
                let mut reconnect_rx = client.reconnect_rx();
                loop {
                    let maybe_server = reconnect_rx.recv().await;
                    let event = match maybe_server {
                        Ok(server) => {
                            debug!(?server, "reconnect event received");
                            Event::Reconnect
                        },
                        Err(RecvError::Lagged(skipped)) => {
                            warn!(?skipped, "reconnect event receiver lagged");
                            Event::Reconnect
                        },
                        Err(RecvError::Closed) => {
                            debug!("reconnect event sender closed");
                            return;
                        },
                    };

                    let _ = event_tx.send(event).await;
                }
            }
        }));

        tokio::spawn(cancel.run_until_cancelled_owned({
            let key_prefix = self.key_prefix.clone();
            async move {
                let mut message_rx = client.message_rx();
                loop {
                    let event = match message_rx.recv().await {
                        Ok(message) => {
                            let Ok(event) = decode_message(key_prefix.as_bytes(), message)
                                .inspect_err(|error| warn!(error = %error.pretty(), "failed to decode an event"))
                            else {
                                continue;
                            };

                            event
                        },
                        Err(RecvError::Lagged(skipped)) => {
                            warn!(?skipped, "message receiver lagged");
                            Event::Reconnect
                        },
                        Err(RecvError::Closed) => {
                            debug!("message sender closed");
                            return;
                        },
                    };

                    let _ = event_tx.send(event).await;
                }
            }
        }));

        Ok(Box::pin(stream! {
            while let Some(event) = event_rx.recv().await {
                yield event;
            }

            drop(guard);
        }))
    }

    fn encode_key(&self, group: Option<GroupKeyRef<'_>>, key: AnyKeyRef<'_>) -> EncodedKey {
        let prefix = self.key_prefix.as_bytes();
        match group {
            Some(group) => {
                let location = match key {
                    AnyKeyRef::PointRead(key) => key.location,
                    AnyKeyRef::Query(key) => key.location,
                };

                EncodedKey::Field {
                    key: encode_group_key(prefix, group),
                    field: Bytes::from(location.encode()),
                }
            },
            None => EncodedKey::Key(encode_any_key(prefix, key)),
        }
    }

    /// Reads a value, or claims its slot with a new token if it is missing.
    async fn read_value<T: DeserializeOwned>(
        &self,
        group: Option<GroupKeyRef<'_>>,
        key: AnyKeyRef<'_>,
    ) -> Result<ValueOrToken<T, ClaimToken>, Error> {
        use error::error::{Command, UnexpectedValueKind, ValueDecode};
        use fred::types::{Key, Value};

        trace!(?group, ?key, "reading a value");

        let token = ClaimToken::new_random();
        let encoded_claim = encode_as_claimed(token);

        let result: Result<Value, _> = match self.encode_key(group, key) {
            EncodedKey::Key(key) => {
                self.pool
                    .eval(
                        SCRIPT_GET_OR_CLAIM_PX,
                        Key::from(key),
                        [Value::Bytes(encoded_claim), Value::Integer(self.claim_ttl_ms)],
                    )
                    .with_latency_metric(&self.metrics.get_or_claim_operation_latency)
                    .await
            },
            EncodedKey::Field { key, field } => {
                self.pool
                    .eval(
                        SCRIPT_HGET_OR_CLAIM_PX,
                        Key::from(key),
                        [
                            Value::Bytes(field),
                            Value::Bytes(encoded_claim),
                            Value::Integer(self.claim_ttl_ms),
                        ],
                    )
                    .with_latency_metric(&self.metrics.get_or_claim_operation_latency)
                    .await
            },
        };
        let result = result
            .inspect(record_metric_value(
                &self.metrics.get_or_claim_operation_results,
                Status::Ok,
            ))
            .inspect_err(record_metric(&self.metrics.get_or_claim_operation_results))
            .map_err(|source| Command.into_error(source))?;

        let bytes = match result {
            Value::Null => return Ok(ValueOrToken::Token(token)),
            Value::Bytes(value) => value,
            Value::String(value) => value.into_inner(),
            v => return UnexpectedValueKind { kind: v.kind() }.fail(),
        };

        self.metrics.cache_access.add(1);

        let cache_entry: CacheValue<T> =
            serde_json::de::from_slice(&bytes).map_err(|source| ValueDecode.into_error(source))?;
        match cache_entry {
            CacheValue::Value(value) => Ok(ValueOrToken::Value(value)),
            CacheValue::Claimed(token) => {
                self.metrics.cache_miss.add(1);
                Ok(ValueOrToken::Token(token))
            },
        }
    }

    async fn write_with_token(
        &self,
        encoded_key: EncodedKey,
        value: impl Serialize,
        token: ClaimToken,
    ) -> Result<(), Error> {
        use error::error::{Command, ValueEncode};
        use fred::types::{Key, Value};

        let encoded_claim = encode_as_claimed(token);
        let encoded_value =
            serde_json::ser::to_vec(&CacheValueRef::Value(&value)).map_err(|source| ValueEncode.into_error(source))?;

        let (script, keys, args) = match encoded_key {
            EncodedKey::Key(key) => (
                SCRIPT_SET_IFEQ_PX,
                vec![Key::from(key)],
                vec![
                    Value::Bytes(Bytes::from(encoded_value)),
                    Value::Bytes(encoded_claim),
                    Value::Integer(self.cache_entry_ttl_ms),
                ],
            ),
            EncodedKey::Field { key, field } => (
                SCRIPT_HSET_IFEQ_PX,
                vec![Key::from(key)],
                vec![
                    Value::Bytes(field),
                    Value::Bytes(Bytes::from(encoded_value)),
                    Value::Bytes(encoded_claim),
                    Value::Integer(self.cache_entry_ttl_ms),
                ],
            ),
        };

        let _result: Value = self
            .pool
            .eval(script, keys, args)
            .with_latency_metric(&self.metrics.write_operation_latency)
            .await
            .inspect(record_metric_value(&self.metrics.write_operation_results, Status::Ok))
            .inspect_err(record_metric(&self.metrics.write_operation_results))
            .map_err(|source| Command.into_error(source))?;

        Ok(())
    }
}

/// The key of a value without a group, or the key of the hash of its group and its field there.
#[derive(Debug)]
enum EncodedKey {
    Key(Bytes),
    Field { key: Bytes, field: Bytes },
}

/// A key that an invalidation message names.
#[derive(Debug, PartialEq)]
enum DecodedKey<'a> {
    Key(AnyKeyRef<'a>),
    Group(GroupKeyRef<'a>),
}

#[derive(Deserialize, Debug)]
enum CacheValue<T> {
    #[serde(rename = "claimed")]
    Claimed(ClaimToken),
    #[serde(rename = "value")]
    Value(T),
}

#[derive(Serialize, Debug)]
enum CacheValueRef<'a, T> {
    #[serde(rename = "claimed")]
    _Claimed(&'a ClaimToken),
    #[serde(rename = "value")]
    Value(&'a T),
}

fn encode_as_claimed(value: ClaimToken) -> Bytes {
    let value = format!(r#"{{"claimed":"{}"}}"#, value.0);
    Bytes::from(value)
}

fn encode_any_key(prefix: &[u8], key: AnyKeyRef<'_>) -> Bytes {
    let mut buffer = BytesMut::new();
    buffer.extend_from_slice(prefix);
    match key {
        AnyKeyRef::PointRead(key) => {
            buffer.extend_from_slice(KEY_TYPE_PREFIX_POINT_READ);
            key.location.encode_into(&mut buffer);
            append_str(&mut buffer, key.namespace.as_str());
            append_str(&mut buffer, key.metadata_key);
        },
        AnyKeyRef::Query(key) => {
            buffer.extend_from_slice(KEY_TYPE_PREFIX_QUERY);
            key.location.encode_into(&mut buffer);
            append_str(&mut buffer, key.namespace.as_str());
        },
    }

    buffer.freeze()
}

/// Returns the key of the hash of a group, whose fields are the locations of its values.
fn encode_group_key(prefix: &[u8], group: GroupKeyRef<'_>) -> Bytes {
    let mut buffer = BytesMut::new();
    buffer.extend_from_slice(prefix);
    match group {
        GroupKeyRef::PointRead {
            hint,
            namespace,
            metadata_key,
        } => {
            buffer.extend_from_slice(KEY_TYPE_PREFIX_POINT_READ_GROUP);
            append_str(&mut buffer, hint);
            append_str(&mut buffer, namespace.as_str());
            append_str(&mut buffer, metadata_key);
        },
        GroupKeyRef::Query { hint, namespace } => {
            buffer.extend_from_slice(KEY_TYPE_PREFIX_QUERY_GROUP);
            append_str(&mut buffer, hint);
            append_str(&mut buffer, namespace.as_str());
        },
    }

    buffer.freeze()
}

fn append_str(buffer: &mut BytesMut, value: &str) {
    buffer.extend_from_slice(&(value.len() as u32).to_le_bytes());
    buffer.extend_from_slice(value.as_bytes());
}

fn decode_key<'a>(prefix: &[u8], value: &'a [u8]) -> Result<DecodedKey<'a>, KeyDecodeError> {
    use error::key_decode_error::{BufferNotExhausted, UnexpectedPrefix};

    let Some(suffix) = value.strip_prefix(prefix) else {
        return UnexpectedPrefix.fail();
    };

    let (key, suffix) = if let Some(suffix) = suffix.strip_prefix(KEY_TYPE_PREFIX_POINT_READ) {
        let (location, suffix) = decode_location(suffix)?;
        let (namespace, suffix) = decode_str(suffix)?;
        let (metadata_key, suffix) = decode_str(suffix)?;
        let key = DecodedKey::Key(AnyKeyRef::PointRead(PointReadKeyRef {
            location,
            metadata_key,
            namespace: Namespace::from_value(namespace),
        }));

        (key, suffix)
    } else if let Some(suffix) = suffix.strip_prefix(KEY_TYPE_PREFIX_QUERY) {
        let (location, suffix) = decode_location(suffix)?;
        let (namespace, suffix) = decode_str(suffix)?;
        let key = DecodedKey::Key(AnyKeyRef::Query(QueryKeyRef {
            location,
            namespace: Namespace::from_value(namespace),
        }));

        (key, suffix)
    } else if let Some(suffix) = suffix.strip_prefix(KEY_TYPE_PREFIX_POINT_READ_GROUP) {
        let (hint, suffix) = decode_str(suffix)?;
        let (namespace, suffix) = decode_str(suffix)?;
        let (metadata_key, suffix) = decode_str(suffix)?;
        let key = DecodedKey::Group(GroupKeyRef::PointRead {
            hint,
            namespace: Namespace::from_value(namespace),
            metadata_key,
        });

        (key, suffix)
    } else if let Some(suffix) = suffix.strip_prefix(KEY_TYPE_PREFIX_QUERY_GROUP) {
        let (hint, suffix) = decode_str(suffix)?;
        let (namespace, suffix) = decode_str(suffix)?;
        let key = DecodedKey::Group(GroupKeyRef::Query {
            hint,
            namespace: Namespace::from_value(namespace),
        });

        (key, suffix)
    } else {
        return UnexpectedPrefix.fail();
    };

    if !suffix.is_empty() {
        return BufferNotExhausted.fail();
    }

    Ok(key)
}

fn decode_location(value: &[u8]) -> Result<(ResourceLocationRef<'_>, &[u8]), KeyDecodeError> {
    use error::key_decode_error::LocationInvalid;

    ResourceLocationRef::decode(value).context(LocationInvalid)
}

fn decode_str(value: &[u8]) -> Result<(&str, &[u8]), KeyDecodeError> {
    use error::key_decode_error::{BufferTooShort, Utf8Decode};

    let Some((prefix, suffix)) = value.split_at_checked(4) else {
        return BufferTooShort.fail();
    };

    let string_len = u32::from_le_bytes([prefix[0], prefix[1], prefix[2], prefix[3]]);
    let Some((string, suffix)) = suffix.split_at_checked(string_len as usize) else {
        return BufferTooShort.fail();
    };

    let value = str::from_utf8(string).map_err(|source| Utf8Decode.into_error(source))?;

    Ok((value, suffix))
}

/// Returns whether a reply to `COMMAND INFO <command>` describes the command; the reply of an unknown one is null.
fn is_command_info_of_a_known_command(reply: &fred::types::Value) -> bool {
    use fred::types::Value;

    matches!(reply, Value::Array(values) if values.first().is_some_and(|value| !value.is_null()))
}

fn decode_message(key_prefix: &[u8], message: Message) -> Result<Event, Error> {
    use error::error::{KeyDecode, UnexpectedValueKind};
    use fred::types::Value;

    let bytes = match message.value {
        Value::String(v) => v.into_inner(),
        Value::Bytes(v) => v,
        v => return UnexpectedValueKind { kind: v.kind() }.fail(),
    };

    let key = decode_key(key_prefix, &bytes).map_err(|source| KeyDecode.into_error(source))?;
    trace!(?key, "keyspace event decoded");

    Ok(match key {
        DecodedKey::Key(AnyKeyRef::PointRead(key)) => Event::PointReadKeyInvalidate(key.to_owned()),
        DecodedKey::Key(AnyKeyRef::Query(key)) => Event::QueryKeyInvalidate(key.to_owned()),
        DecodedKey::Group(group) => Event::GroupInvalidate(group.to_owned()),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    use assert_matches::assert_matches;
    use rstest::rstest;

    async fn create_cache() -> Cache {
        create_cache_with_ttls(Duration::from_hours(1), Duration::from_hours(1)).await
    }

    async fn create_cache_with_ttls(cache_entry_ttl: Duration, claim_ttl: Duration) -> Cache {
        use fred::{
            clients::Pool,
            types::config::{Config, ServerConfig},
        };
        use std::env::var;

        let redis_host = var("REDIS_HOST").unwrap();
        let redis_port = var("REDIS_PORT").unwrap();

        let pool = Pool::new(
            Config {
                server: ServerConfig::new_centralized(redis_host, redis_port.parse().unwrap()),
                ..Default::default()
            },
            None,
            None,
            None,
            1,
        )
        .unwrap();
        pool.init().await.unwrap();

        Cache::new(pool, uuid::Uuid::new_v4().to_string(), cache_entry_ttl, claim_ttl)
            .await
            .unwrap()
    }

    #[test_log::test(tokio::test)]
    async fn test_new_accepts_a_server_with_hash_field_expiry() {
        let result = create_cache().await.claim_ttl_ms;

        assert_eq!(result, Duration::from_hours(1).as_millis() as i64);
    }

    #[rstest]
    #[case::known(fred::types::Value::Array(vec![fred::types::Value::Array(vec![fred::types::Value::from("hpexpire")])]), true)]
    #[case::unknown(fred::types::Value::Array(vec![fred::types::Value::Null]), false)]
    #[case::empty(fred::types::Value::Array(Vec::new()), false)]
    #[case::null(fred::types::Value::Null, false)]
    fn test_is_command_info_of_a_known_command(#[case] reply: fred::types::Value, #[case] expected: bool) {
        assert_eq!(is_command_info_of_a_known_command(&reply), expected);
    }

    #[test]
    fn test_encode_as_claimed_deserializes_as_cache_entry() {
        use storage_service_protos::nvidia::omniverse::storage::metadata::v1alpha::UserMetadataValue;

        let token = ClaimToken::new_random();
        let encoded_token = encode_as_claimed(token);

        let decoded_message: CacheValue<UserMetadataValue> = serde_json::de::from_slice(&encoded_token).unwrap();

        assert_matches!(decoded_message, CacheValue::Claimed(t) if t == token);
    }

    #[rstest]
    #[case(
        Namespace::Default,
        b"bytes:p:\x00\x02\x00\x00\x00aa\x07\x00\x00\x00default\x04\x00\x00\x00cccc"
    )]
    #[case(
        Namespace::Explicit("bbb"),
        b"bytes:p:\x00\x02\x00\x00\x00aa\x03\x00\x00\x00bbb\x04\x00\x00\x00cccc"
    )]
    fn test_encode_point_read_key(#[case] namespace: Namespace<&str>, #[case] expected: &[u8]) {
        let encoded = encode_any_key(
            b"bytes:",
            AnyKeyRef::PointRead(PointReadKeyRef {
                location: ResourceLocationRef::ResourceAddress("aa"),
                metadata_key: "cccc",
                namespace,
            }),
        );
        assert_eq!(encoded, expected);
    }

    #[rstest]
    #[case(Namespace::Default, b"bytes:q:\x00\x02\x00\x00\x00aa\x07\x00\x00\x00default")]
    #[case(Namespace::Explicit("bbb"), b"bytes:q:\x00\x02\x00\x00\x00aa\x03\x00\x00\x00bbb")]
    fn test_encode_query_key(#[case] namespace: Namespace<&str>, #[case] expected: &[u8]) {
        let encoded = encode_any_key(
            b"bytes:",
            AnyKeyRef::Query(QueryKeyRef {
                location: ResourceLocationRef::ResourceAddress("aa"),
                namespace,
            }),
        );
        assert_eq!(encoded, expected);
    }

    #[rstest]
    #[case(
        GroupKeyRef::PointRead { hint: "hh", namespace: Namespace::Default, metadata_key: "cccc" },
        b"bytes:gp:\x02\x00\x00\x00hh\x07\x00\x00\x00default\x04\x00\x00\x00cccc"
    )]
    #[case(
        GroupKeyRef::PointRead { hint: "hh", namespace: Namespace::Explicit("bbb"), metadata_key: "cccc" },
        b"bytes:gp:\x02\x00\x00\x00hh\x03\x00\x00\x00bbb\x04\x00\x00\x00cccc"
    )]
    #[case(
        GroupKeyRef::Query { hint: "hh", namespace: Namespace::Default },
        b"bytes:gq:\x02\x00\x00\x00hh\x07\x00\x00\x00default"
    )]
    #[case(
        GroupKeyRef::Query { hint: "hh", namespace: Namespace::Explicit("bbb") },
        b"bytes:gq:\x02\x00\x00\x00hh\x03\x00\x00\x00bbb"
    )]
    fn test_encode_group_key(#[case] group: GroupKeyRef<'_>, #[case] expected: &[u8]) {
        let encoded = encode_group_key(b"bytes:", group);

        assert_eq!(encoded, expected);
    }

    #[test]
    fn test_decode_point_read_key() {
        let decoded = decode_key(
            b"prefix:",
            b"prefix:p:\x00\x02\x00\x00\x00aa\x01\x00\x00\x00b\x03\x00\x00\x00cde",
        )
        .unwrap();
        assert_eq!(
            decoded,
            DecodedKey::Key(AnyKeyRef::PointRead(PointReadKeyRef {
                location: ResourceLocationRef::ResourceAddress("aa"),
                namespace: Namespace::Explicit("b"),
                metadata_key: "cde",
            }))
        );
    }

    #[test]
    fn test_decode_query_key() {
        let decoded = decode_key(b"prefix:", b"prefix:q:\x00\x02\x00\x00\x00aa\x01\x00\x00\x00b").unwrap();
        assert_eq!(
            decoded,
            DecodedKey::Key(AnyKeyRef::Query(QueryKeyRef {
                location: ResourceLocationRef::ResourceAddress("aa"),
                namespace: Namespace::Explicit("b")
            }))
        );
    }

    #[rstest]
    #[case(
        b"prefix:gp:\x02\x00\x00\x00hh\x07\x00\x00\x00default\x01\x00\x00\x00k",
        GroupKeyRef::PointRead { hint: "hh", namespace: Namespace::Default, metadata_key: "k" }
    )]
    #[case(
        b"prefix:gq:\x02\x00\x00\x00hh\x07\x00\x00\x00default",
        GroupKeyRef::Query { hint: "hh", namespace: Namespace::Default }
    )]
    fn test_decode_group_key(#[case] value: &[u8], #[case] expected: GroupKeyRef<'_>) {
        let decoded = decode_key(b"prefix:", value).unwrap();

        assert_eq!(decoded, DecodedKey::Group(expected));
    }

    #[rstest]
    #[case(b"prefix:c:\x01\x00\x00\x00a\x02\x00\x00\x00bb\x03\x00\x00\x00cc")]
    #[case(b"prefix:p:\x00\x01\x00\x00\x00a\xff\xff\xff\x00abgd")]
    #[case(b"prefix:p:\x00\x01\x00\x00\x00a\x02\x00\x00\x00bb\x03\x00\x00\x00cc")]
    #[case(b"prefix:p:\x00\x01\x00\x00\x01a\x02\x00\x00\x00bb\x03\x00\x00\x00ccc\x00")]
    #[case(b"prefixp:\x01\x00\x00\x00a\x02\x00\x00\x00bb\x03\x00\x00\x00ccc")]
    #[case(b"prefix:q:\x00\x01\x00\x00\x00a\x02\x00\x00\x00bb\x03\x00\x00\x00ccc")]
    #[case(b"prefix:q:\x00\x01\x00\x00\x00a\x02\x00\x00\x00\xff\xff")]
    #[case(b"prefix:gq:\x01\x00\x00\x00a\x02\x00\x00\x00bb\x00")]
    #[case(b"prefix:gp:\x01\x00\x00\x00a\x02\x00\x00\x00bb")]
    #[case(b"prefix:p:\x03\x01\x00\x00\x00a\x01\x00\x00\x00b\x01\x00\x00\x00c")]
    #[case(b"prefix:q:\x01\x01\x00\x00\x00a\x01\x00\x00\x00b")]
    fn test_decode_key_error(#[case] value: &[u8]) {
        assert_matches!(decode_key(b"prefix:", value), Err(_));
    }

    #[test_log::test(tokio::test)]
    async fn test_read_point_read_values_claims_a_slot() {
        let cache = create_cache().await;
        let key = PointReadKeyRef {
            metadata_key: "key",
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("https://myhost.mydomain/resource-0001"),
        };

        let results = cache.read_point_read_values([(None, key)]).await.unwrap();

        assert_eq!(results.len(), 1);
        assert_matches!(results[0], ValueOrToken::Token(_));
    }

    #[test_log::test(tokio::test)]
    async fn test_read_point_read_values_returns_existing_token() {
        let cache = create_cache().await;
        let key = PointReadKeyRef {
            metadata_key: "key",
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("https://myhost.mydomain/resource-0002"),
        };

        let results_1 = cache.read_point_read_values([(None, key)]).await.unwrap();

        assert_eq!(results_1.len(), 1);
        assert_matches!(results_1[0], ValueOrToken::Token(_));

        let results_2 = cache.read_point_read_values([(None, key)]).await.unwrap();

        assert_eq!(results_2.len(), 1);
        assert_matches!((&results_1[0], &results_2[0]), (ValueOrToken::Token(t1), ValueOrToken::Token(t2)) if t1 == t2);
    }

    #[test_log::test(tokio::test)]
    async fn test_read_query_value_claims_a_slot() {
        let cache = create_cache().await;
        let key = QueryKeyRef {
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("https://myhost.mydomain/resource-0003"),
        };

        let result = cache.read_query_value(None, key).await.unwrap();

        assert_matches!(result, ValueOrToken::Token(_));
    }

    #[test_log::test(tokio::test)]
    async fn test_read_query_value_returns_existing_token() {
        let cache = create_cache().await;
        let key = QueryKeyRef {
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("https://myhost.mydomain/resource-0004"),
        };

        let result_1 = cache.read_query_value(None, key).await.unwrap();

        assert_matches!(result_1, ValueOrToken::Token(_));

        let result_2 = cache.read_query_value(None, key).await.unwrap();

        assert_matches!((result_1, result_2), (ValueOrToken::Token(t1), ValueOrToken::Token(t2)) if t1 == t2);
    }

    #[test_log::test(tokio::test)]
    async fn test_write_query_value() {
        let cache = create_cache().await;
        let value = QueryValue::default();
        let key = QueryKeyRef {
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("https://myhost.mydomain/resource-0005"),
        };

        let token = cache.read_query_value(None, key).await.unwrap().unwrap_token();

        cache.write_query_value(None, key, &value, token).await.unwrap();

        let read_result = cache.read_query_value(None, key).await.unwrap();

        assert_matches!(read_result, ValueOrToken::Value(v) if v == value);
    }

    #[test_log::test(tokio::test)]
    async fn test_write_query_value_after_invalidate() {
        let cache = create_cache().await;
        let value = QueryValue::default();
        let key = QueryKeyRef {
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("https://myhost.mydomain/resource-0006"),
        };

        let token = cache.read_query_value(None, key).await.unwrap().unwrap_token();

        cache
            .invalidate([InvalidationRef::Location(PointReadKeyRef {
                location: key.location,
                metadata_key: "key",
                namespace: key.namespace,
            })])
            .await
            .unwrap();

        cache.write_query_value(None, key, &value, token).await.unwrap();

        let read_result = cache.read_query_value(None, key).await.unwrap();

        assert_matches!(read_result, ValueOrToken::Token(t) if t != token);
    }

    #[test_log::test(tokio::test)]
    async fn test_write_point_read_value() {
        let cache = create_cache().await;
        let key = PointReadKeyRef {
            metadata_key: "key",
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("https://myhost.mydomain/resource-0007"),
        };

        let token = cache
            .read_point_read_values([(None, key)])
            .await
            .unwrap()
            .remove(0)
            .unwrap_token();

        cache
            .write_point_read_values([(None, key, PointReadValueRef::Missing, token)])
            .await
            .unwrap();

        let read_result = cache.read_point_read_values([(None, key)]).await.unwrap().remove(0);

        assert_matches!(read_result, ValueOrToken::Value(PointReadValue::Missing));
    }

    #[test_log::test(tokio::test)]
    async fn test_write_point_read_value_after_invalidate() {
        let cache = create_cache().await;
        let key = PointReadKeyRef {
            metadata_key: "key",
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("https://myhost.mydomain/resource-0008"),
        };

        let token = cache
            .read_point_read_values([(None, key)])
            .await
            .unwrap()
            .remove(0)
            .unwrap_token();

        cache.invalidate([InvalidationRef::Location(key)]).await.unwrap();

        cache
            .write_point_read_values([(None, key, PointReadValueRef::Missing, token)])
            .await
            .unwrap();

        let read_result = cache.read_point_read_values([(None, key)]).await.unwrap().remove(0);

        assert_matches!(read_result, ValueOrToken::Token(t) if t != token);
    }

    #[test_log::test(tokio::test)]
    async fn test_write_grouped_point_read_value() {
        let cache = create_cache().await;
        let group = GroupKeyRef::PointRead {
            hint: "https://myhost.mydomain/resource-0009",
            namespace: Namespace::Default,
            metadata_key: "key",
        };
        let key = PointReadKeyRef {
            metadata_key: "key",
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("location-0009"),
        };

        let token = cache
            .read_point_read_values([(Some(group), key)])
            .await
            .unwrap()
            .remove(0)
            .unwrap_token();
        let claimed = cache
            .read_point_read_values([(Some(group), key)])
            .await
            .unwrap()
            .remove(0);
        cache
            .write_point_read_values([(Some(group), key, PointReadValueRef::Missing, token)])
            .await
            .unwrap();
        let ungrouped = cache.read_point_read_values([(None, key)]).await.unwrap().remove(0);
        let read_result = cache
            .read_point_read_values([(Some(group), key)])
            .await
            .unwrap()
            .remove(0);

        assert_eq!(claimed, ValueOrToken::Token(token));
        assert_matches!(ungrouped, ValueOrToken::Token(_));
        assert_matches!(read_result, ValueOrToken::Value(PointReadValue::Missing));
    }

    #[test_log::test(tokio::test)]
    async fn test_invalidate_group_drops_every_value_of_the_group() {
        let cache = create_cache().await;
        let group = GroupKeyRef::PointRead {
            hint: "https://myhost.mydomain/resource-0010",
            namespace: Namespace::Default,
            metadata_key: "key",
        };
        let point_read = PointReadKeyRef {
            metadata_key: "key",
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("location-0010-a"),
        };
        let query = QueryKeyRef {
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("location-0010-b"),
        };
        let value = QueryValue::default();

        let point_read_token = cache
            .read_point_read_values([(Some(group), point_read)])
            .await
            .unwrap()
            .remove(0)
            .unwrap_token();
        let query_token = cache
            .read_query_value(Some(group.to_query_group()), query)
            .await
            .unwrap()
            .unwrap_token();
        cache
            .write_point_read_values([(Some(group), point_read, PointReadValueRef::Missing, point_read_token)])
            .await
            .unwrap();
        cache
            .write_query_value(Some(group.to_query_group()), query, &value, query_token)
            .await
            .unwrap();
        cache.invalidate([InvalidationRef::Group(group)]).await.unwrap();
        let point_read_result = cache
            .read_point_read_values([(Some(group), point_read)])
            .await
            .unwrap()
            .remove(0);
        let query_result = cache
            .read_query_value(Some(group.to_query_group()), query)
            .await
            .unwrap();

        assert_matches!(point_read_result, ValueOrToken::Token(t) if t != point_read_token);
        assert_matches!(query_result, ValueOrToken::Token(t) if t != query_token);
    }

    #[test_log::test(tokio::test)]
    async fn test_expired_field_of_a_group_is_a_miss_while_its_siblings_stay_valid() {
        use fred::interfaces::HashesInterface;

        let cache = create_cache_with_ttls(Duration::from_millis(1500), Duration::from_millis(1500)).await;
        let group = GroupKeyRef::PointRead {
            hint: "https://myhost.mydomain/resource-0011",
            namespace: Namespace::Default,
            metadata_key: "key",
        };
        let first = PointReadKeyRef {
            metadata_key: "key",
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("location-0011-a"),
        };
        let second = PointReadKeyRef {
            location: ResourceLocationRef::ResourceAddress("location-0011-b"),
            ..first
        };
        let hash = encode_group_key(cache.key_prefix.as_bytes(), group);

        let first_token = cache
            .read_point_read_values([(Some(group), first)])
            .await
            .unwrap()
            .remove(0)
            .unwrap_token();
        cache
            .write_point_read_values([(Some(group), first, PointReadValueRef::Missing, first_token)])
            .await
            .unwrap();
        tokio::time::sleep(Duration::from_millis(1000)).await;
        let second_token = cache
            .read_point_read_values([(Some(group), second)])
            .await
            .unwrap()
            .remove(0)
            .unwrap_token();
        cache
            .write_point_read_values([(Some(group), second, PointReadValueRef::Missing, second_token)])
            .await
            .unwrap();
        tokio::time::sleep(Duration::from_millis(1000)).await;
        let second_result = cache
            .read_point_read_values([(Some(group), second)])
            .await
            .unwrap()
            .remove(0);
        let first_in_hash: bool = cache
            .pool
            .hexists(hash.clone(), Bytes::from(first.location.encode()))
            .await
            .unwrap();
        let first_result = cache
            .read_point_read_values([(Some(group), first)])
            .await
            .unwrap()
            .remove(0);

        assert_eq!(second_result, ValueOrToken::Value(PointReadValue::Missing));
        assert!(!first_in_hash);
        assert_matches!(first_result, ValueOrToken::Token(t) if t != first_token);
    }

    #[test_log::test(tokio::test)]
    async fn test_write_of_a_group_field_with_an_expired_claim_is_ignored() {
        let cache = create_cache_with_ttls(Duration::from_hours(1), Duration::from_millis(200)).await;
        let group = GroupKeyRef::PointRead {
            hint: "https://myhost.mydomain/resource-0012",
            namespace: Namespace::Default,
            metadata_key: "key",
        };
        let key = PointReadKeyRef {
            metadata_key: "key",
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("location-0012"),
        };

        let token = cache
            .read_point_read_values([(Some(group), key)])
            .await
            .unwrap()
            .remove(0)
            .unwrap_token();
        tokio::time::sleep(Duration::from_millis(400)).await;
        cache
            .write_point_read_values([(Some(group), key, PointReadValueRef::Missing, token)])
            .await
            .unwrap();
        let read_result = cache
            .read_point_read_values([(Some(group), key)])
            .await
            .unwrap()
            .remove(0);

        assert_matches!(read_result, ValueOrToken::Token(t) if t != token);
    }

    #[test_log::test(tokio::test)]
    async fn test_write_of_a_value_with_an_expired_claim_is_ignored() {
        let cache = create_cache_with_ttls(Duration::from_hours(1), Duration::from_millis(200)).await;
        let key = PointReadKeyRef {
            metadata_key: "key",
            namespace: Namespace::Default,
            location: ResourceLocationRef::ResourceAddress("https://myhost.mydomain/resource-0013"),
        };

        let token = cache
            .read_point_read_values([(None, key)])
            .await
            .unwrap()
            .remove(0)
            .unwrap_token();
        tokio::time::sleep(Duration::from_millis(400)).await;
        cache
            .write_point_read_values([(None, key, PointReadValueRef::Missing, token)])
            .await
            .unwrap();
        let read_result = cache.read_point_read_values([(None, key)]).await.unwrap().remove(0);

        assert_matches!(read_result, ValueOrToken::Token(t) if t != token);
    }
}
