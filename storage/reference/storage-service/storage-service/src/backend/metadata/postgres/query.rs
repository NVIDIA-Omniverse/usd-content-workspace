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

use std::{future::Future, pin::pin};

use async_stream::try_stream;
use bytesize::ByteSize;
use deadpool_postgres::ClientWrapper;
use futures::{stream::BoxStream, TryStreamExt};
use postgres_protocol::types::{array_to_sql, ArrayDimension};
use snafu::{Location, Snafu};
use tokio_postgres::{
    error::SqlState,
    types::{to_sql_checked, FromSql, IsNull, Kind, ToSql, Type},
    Row, Statement,
};
use tracing::debug;

use crate::{
    backend::metadata::{postgres::error::QueryError, utils::Digest},
    common::error::PrettyPrintErrorExt,
};

/// The table that release 1.2.5 reads and writes metadata in, by resource URI.
pub const TABLE_METADATA: &str = "metadata";
/// The table that holds metadata by encoded resource location.
pub const TABLE_METADATA_V2: &str = "metadata_v2";
/// Records the generation of every row of [`TABLE_METADATA`] that a transaction without the mark of this release
/// changes, see [`ORIGIN_MARKER`].
pub const TABLE_METADATA_STATE: &str = "metadata_state";
/// Tracks the scan of [`TABLE_METADATA`] by the backfill of [`TABLE_METADATA_V2`].
pub const TABLE_METADATA_SCAN: &str = "metadata_scan";

/// The value of `app.origin` that the write and delete routines of migration `0003` set to mark the transactions of
/// this release, so that the trigger on [`TABLE_METADATA`] does not record their changes in [`TABLE_METADATA_STATE`].
pub const ORIGIN_MARKER: &str = "metadata_v2";

pub type RowStream<T> = BoxStream<'static, Result<T, QueryError>>;

/// A visible value of a batch read.
#[derive(Debug)]
pub struct KeyValueRow {
    pub request_index: i64,
    pub metadata_value: Vec<u8>,
    pub etag: String,
}

impl TryFrom<Row> for KeyValueRow {
    type Error = QueryError;

    fn try_from(value: Row) -> Result<Self, Self::Error> {
        Ok(Self {
            request_index: value.try_get(0).map_err(QueryError::row_parse)?,
            metadata_value: value.try_get(1).map_err(QueryError::row_parse)?,
            etag: value.try_get(2).map_err(QueryError::row_parse)?,
        })
    }
}

/// A key of a page of a listing, with its value and etag if it is visible.
#[derive(Debug)]
pub struct PageRow {
    pub metadata_key: String,
    pub metadata_value: Option<Vec<u8>>,
    pub etag: Option<String>,
    pub has_more: bool,
}

impl TryFrom<Row> for PageRow {
    type Error = QueryError;

    fn try_from(value: Row) -> Result<Self, Self::Error> {
        Ok(Self {
            metadata_key: value.try_get(0).map_err(QueryError::row_parse)?,
            metadata_value: value.try_get(1).map_err(QueryError::row_parse)?,
            etag: value.try_get(2).map_err(QueryError::row_parse)?,
            has_more: value.try_get(3).map_err(QueryError::row_parse)?,
        })
    }
}

/// The outcome of a call of a routine that writes or deletes an entry.
#[derive(Debug)]
pub enum EntryOutcome {
    /// The entry was written or deleted, or there was nothing to delete.
    Applied,
    /// The precondition of the entry failed.
    Modified,
    /// The row of the entry is held by another resource URI or location with the same hash.
    Collision,
}

impl TryFrom<Row> for EntryOutcome {
    type Error = QueryError;

    fn try_from(value: Row) -> Result<Self, Self::Error> {
        value.try_get(0).map_err(QueryError::row_parse)
    }
}

impl<'a> FromSql<'a> for EntryOutcome {
    fn from_sql(ty: &Type, raw: &'a [u8]) -> Result<Self, Box<dyn std::error::Error + Sync + Send>> {
        match <&str as FromSql>::from_sql(ty, raw)? {
            "ok" => Ok(Self::Applied),
            "modified" => Ok(Self::Modified),
            "collision" => Ok(Self::Collision),
            _ => Err(entry_outcome_error::Unknown.build().into()),
        }
    }

    fn accepts(ty: &Type) -> bool {
        <&str as FromSql>::accepts(ty)
    }
}

/// The keys of the entries of a batch read.
pub struct KeyParams<'a> {
    pub location_hashes: &'a (dyn ToSql + Sync),
    pub locations: &'a (dyn ToSql + Sync),
    pub resource_uri_hashes: &'a (dyn ToSql + Sync),
    pub resource_uris: &'a (dyn ToSql + Sync),
    pub namespaces: &'a (dyn ToSql + Sync),
    pub metadata_keys: &'a (dyn ToSql + Sync),
}

/// The key of an entry of a write or a delete: its location and, if it has one, its resource URI.
pub struct EntryKey<'a> {
    pub location_hash: &'a (dyn ToSql + Sync),
    pub location: &'a (dyn ToSql + Sync),
    pub resource_uri_hash: &'a (dyn ToSql + Sync),
    pub resource_uri: &'a (dyn ToSql + Sync),
    pub namespace: &'a (dyn ToSql + Sync),
    pub metadata_key: &'a (dyn ToSql + Sync),
}

/// The statements of the backend.
///
/// The value of a location `L` with the resource URI `U` is the row of [`TABLE_METADATA_V2`] of `L` if it was written
/// under the current generation of `U`, its `state_gen` being the `gen` of the row of [`TABLE_METADATA_STATE`] of `U`,
/// or NULL without one; otherwise it is the row of [`TABLE_METADATA`] of `U`, which release 1.2.5 reads and writes.
/// A location without a resource URI has the row of [`TABLE_METADATA_V2`] only.
///
/// Reads are single statements. Each write and delete of an entry is a call of a routine of migration `0003`, which
/// runs in a transaction of its own: for a location with a resource URI, it locks the row of [`TABLE_METADATA`] of
/// `U`, inserting it if it is missing, reads the generation of `U` and locks the row of [`TABLE_METADATA_V2`] of `L`,
/// so that a precondition compares its etag with the one that a read returns, then changes both rows.
#[derive(Debug)]
pub struct Queries {
    get_key_values: String,
    query_page: String,
    write_entry: String,
    delete_entry: String,
}

impl Queries {
    pub fn new(schema: &str) -> Self {
        let metadata = format!("{schema}.{TABLE_METADATA}");
        let metadata_v2 = format!("{schema}.{TABLE_METADATA_V2}");
        let metadata_state = format!("{schema}.{TABLE_METADATA_STATE}");

        Self {
            // The returned request_index value stores the zero-based index of the corresponding request in the batch.
            get_key_values: format!(
                "WITH input AS (\
                    SELECT ord - 1 AS request_index, location_hash, location, resource_uri_hash, resource_uri, \
                            namespace, metadata_key \
                        FROM UNNEST($1::bytea[], $2::bytea[], $3::bytea[], $4::text[], $5::text[], $6::text[]) \
                            WITH ORDINALITY AS t(location_hash, location, resource_uri_hash, resource_uri, namespace, \
                                metadata_key, ord)\
                ), \
                located AS (\
                    SELECT i.*, v.metadata_value AS location_value, v.etag AS location_etag, \
                            v.etag IS NOT NULL AND (\
                                i.resource_uri IS NULL \
                                OR v.state_gen IS NOT DISTINCT FROM (\
                                    SELECT s.gen FROM {metadata_state} AS s \
                                        WHERE s.resource_uri_hash = i.resource_uri_hash \
                                            AND s.namespace = i.namespace \
                                            AND s.metadata_key = i.metadata_key \
                                            AND s.resource_uri = i.resource_uri\
                                )\
                            ) AS current \
                        FROM input AS i \
                        LEFT JOIN {metadata_v2} AS v \
                            ON v.resource_location_hash = i.location_hash \
                                AND v.namespace = i.namespace \
                                AND v.metadata_key = i.metadata_key \
                                AND v.resource_location = i.location\
                ) \
                SELECT l.request_index, \
                        CASE WHEN l.current THEN l.location_value ELSE m.metadata_value END, \
                        CASE WHEN l.current THEN l.location_etag ELSE m.etag END \
                    FROM located AS l \
                    LEFT JOIN {metadata} AS m \
                        ON NOT l.current \
                            AND m.resource_uri_hash = l.resource_uri_hash \
                            AND m.namespace = l.namespace \
                            AND m.metadata_key = l.metadata_key \
                            AND m.resource_uri = l.resource_uri \
                    WHERE l.current OR m.etag IS NOT NULL"
            ),
            // Merges the keys of the location and of its resource URI in key order, and returns every merged key up to
            // the limit and the byte budget, with a NULL value and etag for a key that is not visible, so that the
            // listing continues after it.
            query_page: format!(
                "WITH location_rows AS (\
                    SELECT metadata_key, metadata_value, etag, state_gen \
                        FROM {metadata_v2} \
                        WHERE resource_location_hash = $1 \
                            AND resource_location = $2 \
                            AND namespace = $5 \
                            AND ($6::text IS NULL OR metadata_key > $6) \
                        ORDER BY metadata_key \
                        LIMIT $7\
                ), \
                resource_rows AS (\
                    SELECT metadata_key, metadata_value, etag \
                        FROM {metadata} \
                        WHERE $4::text IS NOT NULL \
                            AND resource_uri_hash = $3 \
                            AND resource_uri = $4 \
                            AND namespace = $5 \
                            AND ($6::text IS NULL OR metadata_key > $6) \
                        ORDER BY metadata_key \
                        LIMIT $7\
                ), \
                merged AS (\
                    SELECT COALESCE(v.metadata_key, m.metadata_key) AS metadata_key, \
                            v.metadata_key IS NOT NULL AND (\
                                $4::text IS NULL \
                                OR v.state_gen IS NOT DISTINCT FROM (\
                                    SELECT s.gen FROM {metadata_state} AS s \
                                        WHERE s.resource_uri_hash = $3 \
                                            AND s.namespace = $5 \
                                            AND s.metadata_key = COALESCE(v.metadata_key, m.metadata_key) \
                                            AND s.resource_uri = $4\
                                )\
                            ) AS current, \
                            v.metadata_value AS location_value, v.etag AS location_etag, \
                            m.metadata_value AS resource_value, m.etag AS resource_etag \
                        FROM location_rows AS v \
                        FULL JOIN resource_rows AS m ON m.metadata_key = v.metadata_key \
                        ORDER BY 1 \
                        LIMIT $7\
                ), \
                visible AS (\
                    SELECT metadata_key, \
                            CASE WHEN current THEN location_value ELSE resource_value END AS metadata_value, \
                            CASE WHEN current THEN location_etag ELSE resource_etag END AS etag \
                        FROM merged\
                ), \
                sized AS (\
                    SELECT metadata_key, metadata_value, etag, \
                            row_number() OVER (ORDER BY metadata_key) AS row_idx, \
                            sum(COALESCE(octet_length(metadata_key) + octet_length(metadata_value) + octet_length(etag), 0)) \
                                OVER (ORDER BY metadata_key ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) \
                                AS cumulative_row_len \
                        FROM visible\
                ), \
                selected AS MATERIALIZED (\
                    SELECT metadata_key, metadata_value, etag, row_idx \
                        FROM sized \
                        WHERE row_idx = 1 OR cumulative_row_len <= $8\
                ), \
                last_selected AS (\
                    SELECT metadata_key FROM selected ORDER BY row_idx DESC LIMIT 1\
                ), \
                next_page_status AS (\
                    SELECT EXISTS(\
                        SELECT 1 FROM {metadata_v2} AS v CROSS JOIN last_selected AS ls \
                            WHERE v.resource_location_hash = $1 \
                                AND v.resource_location = $2 \
                                AND v.namespace = $5 \
                                AND v.metadata_key > ls.metadata_key\
                    ) OR EXISTS(\
                        SELECT 1 FROM {metadata} AS m CROSS JOIN last_selected AS ls \
                            WHERE $4::text IS NOT NULL \
                                AND m.resource_uri_hash = $3 \
                                AND m.resource_uri = $4 \
                                AND m.namespace = $5 \
                                AND m.metadata_key > ls.metadata_key\
                    ) AS has_more\
                ) \
                SELECT metadata_key, metadata_value, etag, has_more \
                    FROM selected \
                    CROSS JOIN next_page_status \
                    ORDER BY row_idx"
            ),
            write_entry: format!("SELECT {schema}.metadata_v2_write_entry($1, $2, $3, $4, $5, $6, $7, $8, $9)"),
            delete_entry: format!("SELECT {schema}.metadata_v2_delete_entry($1, $2, $3, $4, $5, $6, $7)"),
        }
    }

    /// Reads the visible value of each key of a batch.
    pub async fn get_key_values(
        &self,
        conn: &ClientWrapper,
        keys: &KeyParams<'_>,
    ) -> Result<RowStream<KeyValueRow>, QueryError> {
        query_all(
            conn,
            &self.get_key_values,
            &[
                keys.location_hashes,
                keys.locations,
                keys.resource_uri_hashes,
                keys.resource_uris,
                keys.namespaces,
                keys.metadata_keys,
            ],
        )
        .await
    }

    #[allow(clippy::too_many_arguments)]
    pub async fn query_page(
        &self,
        conn: &ClientWrapper,
        location_hash: &Digest,
        location: &[u8],
        resource_uri_hash: Option<&Digest>,
        resource_uri: Option<&str>,
        namespace: &str,
        start_metadata_key: Option<&str>,
        page_len_limit: u32,
        page_size_budget: ByteSize,
    ) -> Result<RowStream<PageRow>, QueryError> {
        query_all(
            conn,
            &self.query_page,
            &[
                location_hash,
                &location,
                &resource_uri_hash,
                &resource_uri,
                &namespace,
                &start_metadata_key,
                &(page_len_limit as i64),
                &(page_size_budget.as_u64() as i64),
            ],
        )
        .await
    }

    pub async fn write_entry(&self, conn: &ClientWrapper, entry: &WriteEntry<'_>) -> Result<EntryOutcome, QueryError> {
        query_one(
            conn,
            &self.write_entry,
            &[
                entry.key.location_hash,
                entry.key.location,
                entry.key.resource_uri_hash,
                entry.key.resource_uri,
                entry.key.namespace,
                entry.key.metadata_key,
                entry.value,
                entry.etag,
                entry.expected_etag,
            ],
        )
        .await?
        .try_into()
    }

    pub async fn delete_entry(
        &self,
        conn: &ClientWrapper,
        entry: &DeleteEntry<'_>,
    ) -> Result<EntryOutcome, QueryError> {
        query_one(
            conn,
            &self.delete_entry,
            &[
                entry.key.location_hash,
                entry.key.location,
                entry.key.resource_uri_hash,
                entry.key.resource_uri,
                entry.key.namespace,
                entry.key.metadata_key,
                entry.expected_etag,
            ],
        )
        .await?
        .try_into()
    }
}

/// A write of `value` with `etag` to the entry of `key` if its visible etag is `expected_etag` when given.
pub struct WriteEntry<'a> {
    pub key: EntryKey<'a>,
    pub value: &'a (dyn ToSql + Sync),
    pub etag: &'a (dyn ToSql + Sync),
    pub expected_etag: &'a (dyn ToSql + Sync),
}

/// A delete of the entry of `key` if its visible etag is `expected_etag` when given.
pub struct DeleteEntry<'a> {
    pub key: EntryKey<'a>,
    pub expected_etag: &'a (dyn ToSql + Sync),
}

pub struct SliceProject<'a, T, P> {
    slice: &'a [T],
    project: P,
}

impl<'a, T, P, V> SliceProject<'a, T, P>
where
    P: for<'b> Fn(&'b T) -> &'b V,
{
    pub fn new(slice: &'a [T], project: P) -> Self {
        Self { slice, project }
    }
}

impl<'a, T, P> std::fmt::Debug for SliceProject<'a, T, P> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("SliceProject").finish_non_exhaustive()
    }
}

impl<'a, V: ToSql, T, P> ToSql for SliceProject<'a, T, P>
where
    P: for<'b> Fn(&'b T) -> &'b V,
{
    fn to_sql(
        &self,
        ty: &tokio_postgres::types::Type,
        out: &mut bytes::BytesMut,
    ) -> Result<IsNull, Box<dyn std::error::Error + Sync + Send>>
    where
        Self: Sized,
    {
        let member_type = match *ty.kind() {
            Kind::Array(ref member) => member,
            _ => return Err(Box::new(SliceProjectError::ArrayTypeExpected)),
        };

        let lower_bound = match *ty {
            Type::OID_VECTOR | Type::INT2_VECTOR => 0,
            _ => 1,
        };

        let dimension = ArrayDimension {
            len: self
                .slice
                .len()
                .try_into()
                .map_err(|_| Box::new(SliceProjectError::SliceIsTooLong))?,
            lower_bound,
        };

        array_to_sql(
            Some(dimension),
            member_type.oid(),
            self.slice.iter().map(|item| (self.project)(item)),
            |e, out| match e.to_sql(member_type, out)? {
                IsNull::No => Ok(postgres_protocol::IsNull::No),
                IsNull::Yes => Ok(postgres_protocol::IsNull::Yes),
            },
            out,
        )?;

        Ok(IsNull::No)
    }

    fn accepts(ty: &tokio_postgres::types::Type) -> bool
    where
        Self: Sized,
    {
        match *ty.kind() {
            Kind::Array(ref member) => V::accepts(member),
            _ => false,
        }
    }

    to_sql_checked!();
}

impl ToSql for Digest {
    fn to_sql(
        &self,
        ty: &tokio_postgres::types::Type,
        out: &mut bytes::BytesMut,
    ) -> Result<tokio_postgres::types::IsNull, Box<dyn std::error::Error + Sync + Send>> {
        self.to_digest_byte_string().as_slice().to_sql(ty, out)
    }

    fn accepts(ty: &tokio_postgres::types::Type) -> bool {
        matches!(ty, &tokio_postgres::types::Type::BYTEA)
    }

    to_sql_checked!();
}

#[derive(Snafu, Debug)]
#[snafu(module, context(suffix(false)))]
enum EntryOutcomeError {
    #[snafu(display("unknown outcome of a routine"))]
    Unknown {
        #[snafu(provide, implicit)]
        location: Location,
    },
}

#[derive(Snafu, Debug)]
#[snafu(module, context(suffix(false)))]
enum SliceProjectError {
    #[snafu(display("array type expected"))]
    ArrayTypeExpected,

    #[snafu(display("slice is too long"))]
    SliceIsTooLong,
}

/// A cached statement outlives the schema it was prepared against, so a stale one is evicted and prepared again once.
async fn run_cached<R, F, Fut>(conn: &ClientWrapper, query: &str, run: F) -> Result<R, QueryError>
where
    F: Fn(Statement) -> Fut,
    Fut: Future<Output = Result<R, tokio_postgres::Error>>,
{
    let statement = conn.prepare_cached(query).await.map_err(QueryError::prepare)?;
    match run(statement).await {
        Err(error) if is_stale_statement(&error) => {
            debug!(error = %error.pretty(), "evicting a stale cached statement");
            conn.statement_cache.remove(query, &[]);

            let statement = conn.prepare_cached(query).await.map_err(QueryError::prepare)?;

            run(statement).await.map_err(QueryError::execute)
        },
        result => result.map_err(QueryError::execute),
    }
}

async fn query_one(conn: &ClientWrapper, query: &str, params: &[&(dyn ToSql + Sync)]) -> Result<Row, QueryError> {
    run_cached(conn, query, |statement| async move {
        conn.query_one(&statement, params).await
    })
    .await
}

async fn query_all<T>(
    conn: &ClientWrapper,
    query: &str,
    params: &[&(dyn ToSql + Sync)],
) -> Result<RowStream<T>, QueryError>
where
    T: TryFrom<Row, Error = QueryError>,
    T: Send + 'static,
{
    let rows = run_cached(conn, query, |statement| async move {
        conn.query_raw(&statement, slice_iter(params)).await
    })
    .await?;

    Ok(Box::pin(try_stream! {
        let mut rows = pin!(rows);
        while let Some(row) = rows.try_next().await.map_err(QueryError::row_read)? {
            yield T::try_from(row)?;
        }
    }))
}

/// Postgres rejects a cached statement whose result type a schema change altered, or that the session deallocated.
/// Both errors are raised before the statement runs, so it is safe to prepare the statement again and retry.
///
/// The SQL states alone are too broad, as a routine may raise them for other reasons, and the messages are localized,
/// so the errors are told apart by the server routine that raises them.
fn is_stale_statement(error: &tokio_postgres::Error) -> bool {
    error.as_db_error().is_some_and(|error| {
        let routine = error.routine();

        match *error.code() {
            SqlState::FEATURE_NOT_SUPPORTED => routine == Some("RevalidateCachedQuery"),
            SqlState::INVALID_SQL_STATEMENT_NAME => routine == Some("FetchPreparedStatement"),
            _ => false,
        }
    })
}

fn slice_iter<'a>(s: &'a [&'a (dyn ToSql + Sync)]) -> impl ExactSizeIterator<Item = &'a dyn ToSql> + Send + Sync + 'a {
    s.iter().map(|s| *s as _)
}

#[cfg(test)]
mod tests {
    use std::sync::atomic::{AtomicUsize, Ordering};

    use deadpool_postgres::{Pool, Runtime};

    use super::run_cached;

    /// A pool of the database of the test environment, which `scripts/env.sh` describes in `PG_*`.
    fn env_pool() -> Pool {
        let env = |name: &str| std::env::var(name).unwrap_or_else(|_| panic!("{name} is missing"));
        let config = deadpool_postgres::Config {
            host: Some(env("PG_HOST")),
            port: Some(env("PG_PORT").parse().expect("PG_PORT is not a port")),
            user: Some(env("PG_USER")),
            password: Some(env("PG_PASSWORD")),
            dbname: Some(env("PG_DBNAME")),
            pool: Some(deadpool_postgres::PoolConfig::new(4)),
            ..Default::default()
        };

        config
            .create_pool(Some(Runtime::Tokio1), tokio_postgres::NoTls)
            .expect("failed to create a pool")
    }

    /// A cached statement whose result type a schema change altered fails its first run, and `run_cached` runs it
    /// again once it is prepared anew.
    #[tokio::test]
    async fn test_run_cached_stale_statement_is_prepared_again() {
        let pool = env_pool();
        let conn = pool.get().await.expect("failed to get a connection");
        // An unquoted identifier cannot start with a digit.
        let schema = format!("_{}", uuid::Uuid::new_v4().simple());
        conn.batch_execute(&format!(
            "CREATE SCHEMA {schema}; \
            CREATE TABLE {schema}.entries(key INT); \
            INSERT INTO {schema}.entries(key) VALUES (1)"
        ))
        .await
        .expect("failed to prepare the schema");
        let query = format!("SELECT * FROM {schema}.entries");
        conn.prepare_cached(&query)
            .await
            .expect("failed to prepare the statement");
        conn.batch_execute(&format!("ALTER TABLE {schema}.entries ADD COLUMN value INT"))
            .await
            .expect("failed to alter the table");

        let calls = AtomicUsize::new(0);
        let result = run_cached(&conn, &query, |statement| {
            calls.fetch_add(1, Ordering::Relaxed);
            let conn = &conn;

            async move { conn.query(&statement, &[]).await }
        })
        .await;
        conn.batch_execute(&format!("DROP SCHEMA {schema} CASCADE"))
            .await
            .expect("failed to drop the schema");

        let rows = result.expect("failed to run the statement");
        assert_eq!(calls.load(Ordering::Relaxed), 2);
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].columns().len(), 2);
    }
}
