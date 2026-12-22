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

use std::{borrow::Cow, future::Future, num::NonZero, sync::Arc};

use async_stream::try_stream;
use async_trait::async_trait;
use bytesize::ByteSize;
use deadpool_postgres::{Object, Pool};
use futures::{
    future::try_join_all,
    stream::{BoxStream, FuturesOrdered},
    StreamExt, TryStreamExt,
};
use prost::Message;
use snafu::IntoError;
use storage_service_metrics::{future::FutureExt, status::result::Status, types::Observe, utils::record_metric_value};
use storage_service_protos::google::protobuf::Value;
use tokio::sync::RwLock;
use tokio_util::sync::DropGuard;
use tracing::{debug, instrument};
use uuid::Uuid;

use crate::{
    backend::metadata::{
        batch::create_batch_error_entry_v1alpha,
        postgres::{
            error::{Error, InitError, QueryError},
            query::{DeleteEntry, EntryKey, EntryOutcome, KeyParams, KeyValueRow, SliceProject, WriteEntry},
        },
        types::{KeyValue, NamedKeyValue},
        utils::{decode_value, Digest},
        *,
    },
    common::error::PrettyPrintErrorExt,
};

pub mod config;
pub mod credentials;
pub mod error;

const DEFAULT_PORT: u16 = 5432;
const DEFAULT_CONNECTION_POOL_SIZE: NonZero<usize> = NonZero::new(30).unwrap();
const DEFAULT_SCHEMA: &str = "public";
const DEFAULT_QUERY_BATCH_SIZE: NonZero<u32> = NonZero::new(100).unwrap();
const DEFAULT_QUERY_BYTE_SIZE_BUDGET: ByteSize = ByteSize::mib(16);
const DEFAULT_WRITE_BATCH_SIZE: NonZero<u32> = NonZero::new(32).unwrap();
const DEFAULT_MAX_METADATA_VALUE_SIZE: ByteSize = ByteSize::mib(2);
/// How many pipelines of a batch write or delete run at once, each on a connection of its own.
const BATCH_PIPELINE_CONCURRENCY: usize = 8;

mod metrics;
mod migrations;
mod query;

pub use query::ORIGIN_MARKER;
pub use query::{TABLE_METADATA, TABLE_METADATA_SCAN, TABLE_METADATA_STATE, TABLE_METADATA_V2};

/// Postgres metadata backend.
///
/// Metadata is keyed by the encoded resource location `L` in `metadata_v2`, and by the resource URI `U` that release
/// 1.2.5 keys it by in `metadata`, see [`ResourceLocation::encode`] and [`LegacyResourceUriHint`]. Every write and delete of a
/// location with a resource URI changes the row of `metadata` that release 1.2.5 reads in the same transaction, a call
/// of a routine of migration `0003` that locks that row before the row of `metadata_v2`, and a trigger records the
/// changes that release 1.2.5 makes, so that a read of `L` returns the row of `metadata` of `U` unless `L` was written
/// since, see [`query::Queries`].
#[derive(Debug)]
pub struct PostgresMetadataBackend {
    inner: Arc<PostgresMetadataBackendInner>,
}

impl PostgresMetadataBackend {
    pub async fn try_from_config(
        backend_id: &str,
        config: config::Config,
        credentials_provider: credentials::ArcCredentialsProvider,
    ) -> Result<Self, InitError> {
        let schema = config.schema.as_deref().unwrap_or(DEFAULT_SCHEMA);

        let (pool, cancel_refresh) = credentials::create_renewable_connection_pool(
            credentials_provider,
            {
                let config = config.pool_config;
                move |credentials| {
                    let pool_or_error = Self::create_pool(config.clone(), credentials);
                    Box::pin(async move { pool_or_error })
                }
            },
            Default::default(),
        )
        .await?;

        debug!("initializing the database");
        migrations::apply_migrations(schema, &*pool.read().await)
            .await
            .map_err(|source| error::init_error::Migrate.into_error(source))?;
        debug!("initialized the database");

        Ok(Self {
            inner: Arc::new(PostgresMetadataBackendInner {
                query_batch_size: config.query_batch_size.unwrap_or(DEFAULT_QUERY_BATCH_SIZE),
                write_batch_size: config.write_batch_size.unwrap_or(DEFAULT_WRITE_BATCH_SIZE),
                query_byte_size_budget: config.query_byte_size_budget.unwrap_or(DEFAULT_QUERY_BYTE_SIZE_BUDGET),
                max_metadata_value_size: config
                    .max_metadata_value_size
                    .unwrap_or(DEFAULT_MAX_METADATA_VALUE_SIZE),
                metrics: metrics::Metrics::new(backend_id),
                pool,
                queries: query::Queries::new(schema),
                _drop_guard: cancel_refresh.drop_guard(),
            }),
        })
    }

    fn create_pool(config: config::PoolConfig, credentials: credentials::Credentials) -> Result<Pool, InitError> {
        use deadpool_postgres::{Config, ManagerConfig, PoolConfig, RecyclingMethod, Runtime, SslMode};
        use native_tls::TlsConnector;
        use postgres_native_tls::MakeTlsConnector;
        use tokio_postgres::NoTls;

        let (user, password) = match credentials {
            credentials::Credentials::Password(password) => (password.user, password.password),
        };

        // Create the connection pool.
        let ssl_mode = config.ssl_mode.unwrap_or(SslMode::Prefer);
        let pool_config = Config {
            host: Some(config.host),
            dbname: Some(config.dbname),
            user: Some(user),
            password: Some(password.into_inner()),
            ssl_mode: Some(ssl_mode),
            port: Some(config.port.unwrap_or(DEFAULT_PORT)),
            pool: Some(PoolConfig::new(
                config
                    .connection_pool_size
                    .unwrap_or(DEFAULT_CONNECTION_POOL_SIZE)
                    .get(),
            )),
            manager: Some(ManagerConfig {
                recycling_method: RecyclingMethod::Fast,
            }),
            ..Default::default()
        };

        let pool = if ssl_mode == SslMode::Disable {
            pool_config
                .create_pool(Some(Runtime::Tokio1), NoTls)
                .map_err(|source| error::init_error::PoolCreate.into_error(source))?
        } else {
            let native_tls = TlsConnector::builder()
                .build()
                .map_err(|source| error::init_error::TlsInit.into_error(source))?;
            let connector = MakeTlsConnector::new(native_tls);

            pool_config
                .create_pool(Some(Runtime::Tokio1), connector)
                .map_err(|source| error::init_error::PoolCreate.into_error(source))?
        };

        Ok(pool)
    }
}

#[async_trait]
impl Metadata for PostgresMetadataBackend {
    fn inner(&self) -> Option<&dyn Metadata> {
        None
    }

    async fn get_metadata_batch(&self, request: Request<GetMetadataBatchRequest>) -> Result<GetMetadataBatchResponse> {
        let request = request.into_inner();

        let queries = (0u32..)
            .zip(request.requests)
            .map(|(request_index, entry)| {
                (
                    request_index,
                    EntryKeys::new(&entry.resource_location, entry.namespace, entry.user_metadata_key),
                )
            })
            .collect::<Vec<_>>();

        let get_results = if !queries.is_empty() {
            self.inner.get_key_values(queries).await?
        } else {
            Default::default()
        };

        let results = get_results
            .into_iter()
            .map(|result| {
                let outcome = match result.result {
                    Ok(value) => get_metadata_batch_response_entry::Outcome::Success(value.into()),
                    Err(error) => get_metadata_batch_response_entry::Outcome::Error(create_error_entry(&error)),
                };

                GetMetadataBatchResponseEntry {
                    request_index: result.request_index,
                    outcome: Some(outcome),
                }
            })
            .collect();

        Ok(GetMetadataBatchResponse { results })
    }

    async fn query_metadata(
        &self,
        request: Request<QueryMetadataRequest>,
        options: StreamingOptions,
    ) -> Result<BoxStream<'static, Result<QueryMetadataResponsePage>>> {
        let request = request.into_inner();

        let keys = EntryKeys::new(&request.resource_location, request.namespace, String::new());
        let (start_metadata_key, limit) = match options {
            StreamingOptions::Streamed => (None, self.inner.query_batch_size),
            StreamingOptions::Paginated(options) => (
                options.continuation_handle,
                NonZero::new(options.max_page_size.unwrap_or_default()).unwrap_or(self.inner.query_batch_size),
            ),
        };

        let inner = self.inner.clone();
        Ok(Box::pin(try_stream! {
            let mut start_metadata_key = start_metadata_key;
            loop {
                let page = inner.query_metadata_page(&keys, start_metadata_key.as_deref(), limit.get()).await?;
                let results = page
                    .items
                    .into_iter()
                    .map(|nkv| QueryMetadataResponseEntry {
                        user_metadata: Some(nkv.value.into()),
                        user_metadata_key: nkv.key,
                    })
                    .collect::<Vec<_>>();

                yield QueryMetadataResponsePage {
                    response: QueryMetadataResponse { results },
                    next_continuation_handle: page.next_metadata_key.clone(),
                };

                if page.next_metadata_key.is_none() {
                    break;
                }

                start_metadata_key = page.next_metadata_key;
            }
        }))
    }

    async fn update_metadata_batch(
        &self,
        request: Request<UpdateMetadataBatchRequest>,
    ) -> Result<UpdateMetadataBatchResponse> {
        let requests = request.into_inner().requests;

        let mut errors: Vec<UpdateRowResult> = Vec::new();
        let mut rows = Vec::with_capacity(requests.len());
        for (request_index, entry) in (0u32..).zip(requests) {
            match WriteRequestRow::try_from_batch_request_entry(
                request_index,
                entry,
                self.inner.max_metadata_value_size.as_u64() as usize,
            ) {
                Ok(row) => rows.push(row),
                Err(error) => errors.push(UpdateRowResult {
                    request_index,
                    result: Err(error),
                }),
            }
        }

        let update_results = if !rows.is_empty() {
            self.inner.write_rows(rows).await
        } else {
            Default::default()
        };

        Ok(UpdateMetadataBatchResponse {
            results: errors
                .into_iter()
                .chain(update_results)
                .map(|result| UpdateMetadataBatchResponseEntry {
                    outcome: Some(match result.result {
                        Ok(etag) => update_metadata_batch_response_entry::Outcome::Success(
                            UpdateMetadataBatchResponseEntrySuccess { etag },
                        ),
                        Err(error) => update_metadata_batch_response_entry::Outcome::Error(create_error_entry(&error)),
                    }),
                    request_index: result.request_index,
                })
                .collect(),
        })
    }

    async fn delete_metadata_batch(
        &self,
        request: Request<DeleteMetadataBatchRequest>,
    ) -> Result<DeleteMetadataBatchResponse> {
        let requests = request.into_inner().requests;

        let rows = (0u32..)
            .zip(requests)
            .map(|(request_index, entry)| DeleteRequestRow {
                request_index,
                keys: EntryKeys::new(&entry.resource_location, entry.namespace, entry.user_metadata_key),
                expected_etag: entry.expected_etag,
            })
            .collect::<Vec<_>>();

        let delete_results = if !rows.is_empty() {
            self.inner.delete_rows(rows).await
        } else {
            Default::default()
        };

        Ok(DeleteMetadataBatchResponse {
            results: delete_results
                .into_iter()
                .map(|result| DeleteMetadataBatchResponseEntry {
                    outcome: Some(match result.result {
                        Ok(_) => delete_metadata_batch_response_entry::Outcome::Success(
                            DeleteMetadataBatchResponseEntrySuccess {},
                        ),
                        Err(error) => delete_metadata_batch_response_entry::Outcome::Error(create_error_entry(&error)),
                    }),
                    request_index: result.request_index,
                })
                .collect(),
        })
    }
}

#[derive(Debug)]
struct PostgresMetadataBackendInner {
    pool: Arc<RwLock<Pool>>,
    queries: query::Queries,
    query_batch_size: NonZero<u32>,
    write_batch_size: NonZero<u32>,
    query_byte_size_budget: ByteSize,
    max_metadata_value_size: ByteSize,
    metrics: metrics::Metrics,
    _drop_guard: DropGuard,
}

impl PostgresMetadataBackendInner {
    /// Reads the visible value of each key of a batch, in chunks of [`Self::query_batch_size`] keys, each in one
    /// statement.
    #[instrument(skip_all, fields(requests_len = requests.len()))]
    async fn get_key_values(&self, requests: Vec<(u32, EntryKeys)>) -> Result<Vec<GetKeyValueRowResult>, Error> {
        use error::error::{MetadataDecode, MetadataKeyNotFound};

        let chunk_size = self.query_batch_size.get() as usize;
        let chunks = try_join_all(
            requests
                .chunks(chunk_size)
                .map(|requests| self.get_key_values_once(requests)),
        )
        .await?;

        let mut results: Vec<Result<KeyValue, Error>> = requests.iter().map(|_| MetadataKeyNotFound.fail()).collect();
        for (index, chunk) in chunks.into_iter().enumerate() {
            let chunk_offset = index * chunk_size;
            for row in chunk {
                results[chunk_offset + row.request_index as usize] = match decode_value(&row.metadata_value) {
                    Ok(value) => Ok(KeyValue { etag: row.etag, value }),
                    Err(source) => {
                        tracing::error!(error = %source.pretty(), "failed to decode metadata value");
                        Err(MetadataDecode.into_error(source))
                    },
                };
            }
        }

        Ok(requests
            .into_iter()
            .zip(results)
            .map(|((request_index, _), result)| GetKeyValueRowResult { request_index, result })
            .collect())
    }

    #[instrument(skip_all, fields(requests_len = requests.len()))]
    async fn get_key_values_once(&self, requests: &[(u32, EntryKeys)]) -> Result<Vec<KeyValueRow>, Error> {
        debug!(?requests, "querying key values");

        self.metrics
            .query_metadata_batch_batch_size
            .record(requests.len() as u64);

        let conn = self.acquire_connection().await?;
        self.queries
            .get_key_values(
                &conn,
                &KeyParams {
                    location_hashes: &SliceProject::new(requests, |(_, r)| &r.location_hash),
                    locations: &SliceProject::new(requests, |(_, r)| &r.location),
                    resource_uri_hashes: &SliceProject::new(requests, |(_, r)| &r.resource_uri_hash),
                    resource_uris: &SliceProject::new(requests, |(_, r)| &r.resource_uri),
                    namespaces: &SliceProject::new(requests, |(_, r)| &r.namespace),
                    metadata_keys: &SliceProject::new(requests, |(_, r)| &r.metadata_key),
                },
            )
            .with_latency_metric(&self.metrics.query_metadata_batch_latency)
            .await
            .inspect(record_metric_value(
                &self.metrics.query_metadata_batch_count,
                Status::Ok,
            ))
            .inspect_err(record_metric_value(
                &self.metrics.query_metadata_batch_count,
                Status::Err,
            ))
            .map_err(|source| error::error::Query.into_error(source))?
            .try_collect::<Vec<KeyValueRow>>()
            .await
            .inspect(|results| {
                debug!(?results, "query finished");
                self.metrics
                    .query_metadata_batch_response_size
                    .record(results.len() as u64);
            })
            .map_err(|source| error::error::Query.into_error(source))
    }

    /// Writes the entries of a batch, each in a transaction of its own, see [`Self::run_in_pipelines`].
    #[instrument(skip_all, fields(rows_len = rows.len()))]
    async fn write_rows(&self, rows: Vec<WriteRequestRow>) -> Vec<UpdateRowResult> {
        debug!(?rows, "applying batch write");

        let results = self
            .run_in_pipelines(&rows, &self.metrics.write_entry, |conn, rows| async move {
                let conn = &conn;

                rows.iter()
                    .map(|row| async move {
                        let entry = WriteEntry {
                            key: row.keys.db_entry_keys(),
                            value: &row.encoded_value,
                            etag: &row.etag,
                            expected_etag: &row.expected_etag,
                        };

                        entry_result(self.queries.write_entry(conn, &entry).await).map(|()| row.etag.clone())
                    })
                    .collect::<FuturesOrdered<_>>()
                    .collect()
                    .await
            })
            .await;

        rows.iter()
            .zip(results)
            .map(|(row, result)| UpdateRowResult {
                request_index: row.request_index,
                result,
            })
            .collect()
    }

    /// Deletes the entries of a batch, each in a transaction of its own, see [`Self::run_in_pipelines`]. A location
    /// with a resource URI deletes the row of `metadata` of the resource URI as well.
    #[instrument(skip_all, fields(rows_len = rows.len()))]
    async fn delete_rows(&self, rows: Vec<DeleteRequestRow>) -> Vec<DeleteRowResult> {
        debug!(?rows, "applying batch delete");

        let results = self
            .run_in_pipelines(&rows, &self.metrics.delete_entry, |conn, rows| async move {
                let conn = &conn;

                rows.iter()
                    .map(|row| async move {
                        let entry = DeleteEntry {
                            key: row.keys.db_entry_keys(),
                            expected_etag: &row.expected_etag,
                        };

                        entry_result(self.queries.delete_entry(conn, &entry).await)
                    })
                    .collect::<FuturesOrdered<_>>()
                    .collect()
                    .await
            })
            .await;

        rows.iter()
            .zip(results)
            .map(|(row, result)| DeleteRowResult {
                request_index: row.request_index,
                result,
            })
            .collect()
    }

    /// Runs `run` on the entries of a batch in pipelines of up to [`Self::write_batch_size`] consecutive entries, each
    /// on a connection of its own, up to [`BATCH_PIPELINE_CONCURRENCY`] at once, and returns their results in batch
    /// order. `run` pipelines the statements of its entries by running them concurrently on the connection, as the
    /// client sends the request of a statement when its future is first polled.
    ///
    /// Entries run in no particular order. They cannot interlock, as every routine of [`query::Queries`] runs in a
    /// transaction of its own and locks at most one row of `metadata` before at most one row of `metadata_v2`.
    async fn run_in_pipelines<'a, T, R, F, Fut>(
        &'a self,
        rows: &'a [T],
        metrics: &'a metrics::PipelineMetrics,
        run: F,
    ) -> Vec<Result<R, Error>>
    where
        F: Fn(Object, &'a [T]) -> Fut,
        Fut: Future<Output = Vec<Result<R, Error>>>,
    {
        let chunk_len = self.write_batch_size.get() as usize;

        futures::stream::iter((0..rows.len()).step_by(chunk_len))
            .map(|start| self.run_pipeline(&rows[start..rows.len().min(start + chunk_len)], metrics, &run))
            .buffered(BATCH_PIPELINE_CONCURRENCY)
            .flat_map(futures::stream::iter)
            .collect()
            .await
    }

    /// The entries of a pipeline share its connection, so every entry fails with the same error if none can be
    /// acquired.
    async fn run_pipeline<'a, T, R, F, Fut>(
        &self,
        rows: &'a [T],
        metrics: &metrics::PipelineMetrics,
        run: &F,
    ) -> Vec<Result<R, Error>>
    where
        F: Fn(Object, &'a [T]) -> Fut,
        Fut: Future<Output = Vec<Result<R, Error>>>,
    {
        let rows_len = rows.len();
        metrics.batch_size.record(rows_len as u64);

        let results = match self.acquire_connection().await {
            Ok(conn) => run(conn, rows).with_latency_metric(&metrics.latency).await,
            Err(error) => {
                let error: Arc<dyn std::error::Error + Send + Sync> = Arc::new(error);

                (0..rows_len)
                    .map(|_| Err(error::error::PipelineSubmit.into_error(error.clone())))
                    .collect()
            },
        };
        for result in &results {
            metrics.count.observe(if is_unexpected_error(result) {
                &Status::Err
            } else {
                &Status::Ok
            });
        }

        results
    }

    #[instrument(skip_all, fields(start_metadata_key, limit))]
    async fn query_metadata_page(
        &self,
        keys: &EntryKeys,
        start_metadata_key: Option<&str>,
        limit: u32,
    ) -> Result<QueryMetadataPage, Error> {
        use error::error::{MetadataDecode, Query};

        debug!(
            resource_uri = ?keys.resource_uri,
            namespace = ?keys.namespace,
            ?start_metadata_key,
            ?limit,
            budget = ?self.query_byte_size_budget,
            "querying key-value pairs for a resource location"
        );

        let conn = self.acquire_connection().await?;
        let rows = self
            .queries
            .query_page(
                &conn,
                &keys.location_hash,
                &keys.location,
                keys.resource_uri_hash.as_ref(),
                keys.resource_uri.as_deref(),
                &keys.namespace,
                start_metadata_key,
                limit,
                self.query_byte_size_budget,
            )
            .with_latency_metric(&self.metrics.query_all_metadata_for_resource_latency)
            .await
            .inspect(record_metric_value(
                &self.metrics.query_all_metadata_for_resource_count,
                Status::Ok,
            ))
            .inspect_err(record_metric_value(
                &self.metrics.query_all_metadata_for_resource_count,
                Status::Err,
            ))
            .map_err(|source| Query.into_error(source))?
            .try_collect::<Vec<_>>()
            .await
            .map_err(|source| Query.into_error(source))?;

        // A key whose value is not visible still advances the listing past it.
        let next_metadata_key = rows
            .last()
            .filter(|row| row.has_more)
            .map(|row| row.metadata_key.clone());
        let items = rows
            .into_iter()
            .filter_map(|row| Some((row.metadata_key, row.metadata_value?, row.etag?)))
            .map(|(key, value, etag)| {
                Ok(NamedKeyValue {
                    key,
                    value: KeyValue {
                        etag,
                        value: decode_value(&value).map_err(|source| MetadataDecode.into_error(source))?,
                    },
                })
            })
            .collect::<Result<Vec<_>, Error>>()?;
        debug!(items_len = ?items.len(), ?next_metadata_key, "query finished");
        self.metrics
            .query_all_metadata_for_resource_response_size
            .record(items.len() as u64);

        Ok(QueryMetadataPage {
            items,
            next_metadata_key,
        })
    }

    #[instrument(skip_all)]
    async fn acquire_connection(&self) -> Result<Object, Error> {
        async { self.pool.read().await.get().await }
            .with_latency_metric(&self.metrics.connection_acquire_latency)
            .await
            .inspect(record_metric_value(&self.metrics.connection_acquire_count, Status::Ok))
            .inspect_err(record_metric_value(&self.metrics.connection_acquire_count, Status::Err))
            .map_err(|source| error::error::ConnectionAcquire.into_error(source))
    }
}

/// The keys of an entry: its encoded location and, if it has one, its [`LegacyResourceUriHint`].
#[derive(Debug)]
struct EntryKeys {
    location_hash: Digest,
    location: Vec<u8>,
    resource_uri_hash: Option<Digest>,
    resource_uri: Option<String>,
    namespace: Cow<'static, str>,
    metadata_key: String,
}

impl EntryKeys {
    fn new(resource_location: &ResourceLocation, namespace: Option<String>, metadata_key: String) -> Self {
        let location = resource_location.encode();
        let resource_uri = resource_location
            .legacy_resource_uri_hint()
            .map(|hint| hint.as_str().to_owned());

        Self {
            location_hash: Digest::compute(&location),
            location,
            resource_uri_hash: resource_uri.as_ref().map(Digest::compute),
            resource_uri,
            namespace: unwrap_namespace_or_default(namespace),
            metadata_key,
        }
    }

    fn db_entry_keys(&self) -> EntryKey<'_> {
        EntryKey {
            location_hash: &self.location_hash,
            location: &self.location,
            resource_uri_hash: &self.resource_uri_hash,
            resource_uri: &self.resource_uri,
            namespace: &self.namespace,
            metadata_key: &self.metadata_key,
        }
    }
}

#[derive(Debug)]
struct WriteRequestRow {
    request_index: u32,
    keys: EntryKeys,
    encoded_value: Vec<u8>,
    expected_etag: Option<String>,
    etag: String,
}

impl WriteRequestRow {
    fn try_from_batch_request_entry(
        request_index: u32,
        entry: UpdateMetadataBatchRequestEntry,
        max_encoded_value_len: usize,
    ) -> Result<Self, Error> {
        let encoded_value = encode_value(&entry.user_metadata, max_encoded_value_len)?;

        Ok(Self {
            keys: EntryKeys::new(&entry.resource_location, entry.namespace, entry.user_metadata_key),
            expected_etag: entry.expected_etag,
            etag: create_random_etag(),
            request_index,
            encoded_value,
        })
    }
}

#[derive(Debug)]
struct DeleteRequestRow {
    request_index: u32,
    keys: EntryKeys,
    expected_etag: Option<String>,
}

struct UpdateRowResult {
    request_index: u32,
    result: Result<String, Error>,
}

struct DeleteRowResult {
    request_index: u32,
    result: Result<(), Error>,
}

struct GetKeyValueRowResult {
    request_index: u32,
    result: Result<KeyValue, Error>,
}

struct QueryMetadataPage {
    items: Vec<NamedKeyValue>,
    /// The key that the next page starts after, if there is a next page.
    next_metadata_key: Option<String>,
}

fn create_error_entry(error: &Error) -> BatchErrorEntry {
    use crate::backend::metadata::batch_error_entry::Code;

    match error {
        Error::ConnectionAcquire { .. }
        | Error::Query { .. }
        | Error::PipelineSubmit { .. }
        | Error::MetadataEncode { .. }
        | Error::MetadataDecode { .. }
        | Error::Collision { .. } => create_batch_error_entry_v1alpha(Code::Internal, "unexpected error"),
        Error::MetadataModified { .. } => create_batch_error_entry_v1alpha(Code::FailedPrecondition, error.to_string()),
        Error::UserMetadataValueTooLarge { .. } => {
            create_batch_error_entry_v1alpha(Code::InvalidArgument, error.to_string())
        },
        Error::MetadataKeyNotFound { .. } => create_batch_error_entry_v1alpha(Code::NotFound, error.to_string()),
    }
}

/// Returns whether a result of an entry failed for a reason other than the request.
fn is_unexpected_error<T>(result: &Result<T, Error>) -> bool {
    matches!(
        result,
        Err(Error::ConnectionAcquire { .. }
            | Error::Query { .. }
            | Error::PipelineSubmit { .. }
            | Error::Collision { .. })
    )
}

fn entry_result(outcome: Result<EntryOutcome, QueryError>) -> Result<(), Error> {
    use error::error::*;

    match outcome.map_err(|source| Query.into_error(source))? {
        EntryOutcome::Applied => Ok(()),
        EntryOutcome::Modified => MetadataModified.fail(),
        EntryOutcome::Collision => Collision.fail(),
    }
}

#[track_caller]
fn encode_value(value: &Value, max_len: usize) -> Result<Vec<u8>, Error> {
    let encoded_len = value.encoded_len();
    if encoded_len > max_len {
        return error::error::UserMetadataValueTooLarge {
            actual_len: encoded_len,
            max_len,
        }
        .fail();
    }

    let mut buffer = Vec::with_capacity(encoded_len);
    value
        .encode(&mut buffer)
        .map_err(|source| error::error::MetadataEncode.into_error(source))?;

    Ok(buffer)
}

fn create_random_etag() -> String {
    format!(r#""{}""#, Uuid::new_v4())
}

fn unwrap_namespace_or_default(value: Option<String>) -> Cow<'static, str> {
    if let Some(namespace) = value {
        Cow::Owned(namespace)
    } else {
        Cow::Borrowed(DEFAULT_NAMESPACE_NAME)
    }
}
