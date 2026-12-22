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

use std::{pin::pin, time::Duration};

use deadpool_postgres::{ClientWrapper, Object, Pool};
use futures::future::{self, Either};
use snafu::IntoError;
use tracing::{debug, info};

use crate::backend::metadata::postgres::error::{migration_error, MigrationError};

/// The migration lock of every release. Release 1.2.5 takes it with `pg_advisory_xact_lock(0)` inside the transaction
/// of its migrations, as every transaction of a migration here does.
const MIGRATION_LOCK_KEY: i64 = 0;
const PROGRESS_LOG_INTERVAL: Duration = Duration::from_secs(10);
/// Applies the database migrations up to the baseline of this release, migration `0003`, using a connection of
/// `pool`. The service needs every one of them to serve, so they run before it starts, in the init container of the
/// chart. A migration after the baseline would run in the background while the service serves; there is none yet.
///
/// Each migration runs in a transaction of its own that takes the migration lock, so that instances that bootstrap
/// the database at the same time apply each migration once, and a migration that fails leaves the ones before it
/// applied. Records of migrations after the baseline belong to a later release and are left alone.
///
/// The connection leaves the pool and closes once the migrations end, whether they succeed, fail or are abandoned, so
/// that the transaction of an abandoned migration, and the migration lock with it, ends with the connection rather
/// than stay open on a pooled one.
pub async fn apply_migrations(schema: &str, pool: &Pool) -> Result<(), MigrationError> {
    let mut conn = Object::take(
        pool.get()
            .await
            .map_err(|source| migration_error::ConnectionAcquire.into_error(source))?,
    );
    let migrate_future = Migrator {
        schema,
        conn: &mut conn,
    }
    .apply_all();
    // Announce progress periodically: obtaining the migration lock can block for as long as another instance is
    // migrating, and a schema change can wait for the locks of the metadata table.
    let announce_future = async {
        loop {
            tokio::time::sleep(PROGRESS_LOG_INTERVAL).await;
            info!("database migration is still running");
        }
    };

    // The future borrows the connection, so the result is bound before the connection drops.
    let result = match future::select(pin!(migrate_future), pin!(announce_future)).await {
        Either::Left((result, _)) => result,
        Either::Right(_) => unreachable!("the announce future never finishes"),
    };

    result
}

struct Migrator<'a> {
    schema: &'a str,
    conn: &'a mut ClientWrapper,
}

impl Migrator<'_> {
    async fn apply_all(mut self) -> Result<(), MigrationError> {
        self.try_create_migrations_table_if_needed().await?;
        self.try_apply_migration_0001().await?;
        self.try_apply_migration_0002().await?;
        self.try_apply_migration_0003().await?;

        Ok(())
    }

    async fn try_create_migrations_table_if_needed(&mut self) -> Result<(), MigrationError> {
        debug!("creating the migrations table");
        let schema = self.schema;
        let transaction = self.locked_transaction().await?;
        transaction
            .execute(
                &format!("CREATE TABLE IF NOT EXISTS {schema}.migrations(name TEXT PRIMARY KEY)"),
                &[],
            )
            .await
            .map_err(MigrationError::query_execute)?;
        transaction
            .commit()
            .await
            .map_err(|source| migration_error::TransactionCommit.into_error(source))?;

        Ok(())
    }

    /// Starts a transaction and takes the migration lock in it, which the transaction holds until it ends.
    async fn locked_transaction(&mut self) -> Result<deadpool_postgres::Transaction<'_>, MigrationError> {
        let transaction = self
            .conn
            .transaction()
            .await
            .map_err(|source| migration_error::TransactionStart.into_error(source))?;
        debug!("obtaining the migration lock");
        transaction
            .execute("SELECT pg_advisory_xact_lock($1)", &[&MIGRATION_LOCK_KEY])
            .await
            .map_err(MigrationError::query_execute)?;

        Ok(transaction)
    }

    /// Creates the metadata table.
    async fn try_apply_migration_0001(&mut self) -> Result<(), MigrationError> {
        let schema = self.schema;
        self.try_apply_migration(
            None,
            "0001",
            &[format!(
                "CREATE TABLE IF NOT EXISTS {schema}.metadata(\
                        resource_uri_hash BYTEA NOT NULL, \
                        resource_uri TEXT NOT NULL, \
                        metadata_key TEXT NOT NULL, \
                        metadata_value BYTEA NOT NULL, \
                        etag TEXT NOT NULL, \
                        PRIMARY KEY (resource_uri_hash, metadata_key)\
                    )"
            )],
        )
        .await
    }

    /// Adds the namespace to the key of the metadata table.
    async fn try_apply_migration_0002(&mut self) -> Result<(), MigrationError> {
        let schema = self.schema;
        self.try_apply_migration(
            Some("0001"),
            "0002",
            &[
                format!(
                    "ALTER TABLE {schema}.metadata ADD COLUMN namespace TEXT NOT NULL DEFAULT 'default'"
                ),
                format!(
                    "ALTER TABLE {schema}.metadata \
                        ADD CONSTRAINT metadata_unique_resource_namespace_key UNIQUE (resource_uri_hash, namespace, metadata_key)"
                ),
                format!(
                    "ALTER TABLE {schema}.metadata DROP CONSTRAINT metadata_pkey"
                ),
            ],
        )
        .await
    }

    /// Keeps metadata by encoded resource location alongside the metadata table, which replicas of release 1.2.5 keep
    /// reading and writing, and records their changes to it.
    async fn try_apply_migration_0003(&mut self) -> Result<(), MigrationError> {
        let schema = self.schema;
        self.try_apply_migration(
            Some("0002"),
            "0003",
            &[
                // Metadata by encoded resource location.
                format!(
                    "CREATE TABLE {schema}.metadata_v2(\
                        resource_location_hash BYTEA NOT NULL, \
                        resource_location BYTEA NOT NULL, \
                        namespace TEXT NOT NULL, \
                        metadata_key TEXT NOT NULL, \
                        metadata_value BYTEA NOT NULL, \
                        etag TEXT NOT NULL, \
                        state_gen XID8 NULL, \
                        PRIMARY KEY (resource_location_hash, namespace, metadata_key)\
                    )"
                ),
                // The changes of release 1.2.5 to the metadata table, which the trigger below records.
                format!(
                    "CREATE TABLE {schema}.metadata_state(\
                        resource_uri_hash BYTEA NOT NULL, \
                        resource_uri TEXT NOT NULL, \
                        namespace TEXT NOT NULL, \
                        metadata_key TEXT NOT NULL, \
                        gen XID8 NOT NULL, \
                        deleted BOOLEAN NOT NULL DEFAULT FALSE, \
                        migrated BOOLEAN NOT NULL DEFAULT FALSE, \
                        PRIMARY KEY (resource_uri_hash, namespace, metadata_key)\
                    )"
                ),
                format!(
                    "CREATE INDEX metadata_state_pending \
                        ON {schema}.metadata_state(resource_uri_hash, namespace, metadata_key) WHERE NOT migrated"
                ),
                // The progress of the scan of the metadata table.
                format!(
                    "CREATE TABLE {schema}.metadata_scan(\
                        range_start BYTEA NOT NULL, \
                        range_end BYTEA NULL, \
                        scan_cursor BYTEA NULL, \
                        done BOOLEAN NOT NULL DEFAULT FALSE, \
                        PRIMARY KEY (range_start)\
                    )"
                ),
                // Records every change of a row of the metadata table that a transaction without the mark of this release,
                // `app.origin` set to [`ORIGIN_MARKER`](crate::backend::metadata::postgres::query::ORIGIN_MARKER), makes, with
                // the ID of that transaction as the generation of the row. A change of the key of a row, which no release
                // makes, records the old key as deleted. Every name in it is schema-qualified, as it runs with the search
                // path of the calling session.
                format!(
                    "CREATE FUNCTION {schema}.metadata_record_state() RETURNS trigger LANGUAGE plpgsql AS $function$ \
                    BEGIN \
                        IF pg_catalog.current_setting('app.origin', true) = 'metadata_v2' THEN \
                            RETURN NULL; \
                        END IF; \
                        IF TG_OP = 'DELETE' OR (TG_OP = 'UPDATE' AND (OLD.resource_uri_hash, OLD.namespace, OLD.metadata_key) \
                            IS DISTINCT FROM (NEW.resource_uri_hash, NEW.namespace, NEW.metadata_key)) THEN \
                            INSERT INTO {schema}.metadata_state AS s \
                                    (resource_uri_hash, resource_uri, namespace, metadata_key, gen, deleted, migrated) \
                                VALUES (OLD.resource_uri_hash, OLD.resource_uri, OLD.namespace, OLD.metadata_key, \
                                    pg_catalog.pg_current_xact_id(), TRUE, FALSE) \
                                ON CONFLICT (resource_uri_hash, namespace, metadata_key) DO UPDATE \
                                    SET resource_uri = EXCLUDED.resource_uri, gen = EXCLUDED.gen, deleted = EXCLUDED.deleted, \
                                        migrated = FALSE; \
                        END IF; \
                        IF TG_OP <> 'DELETE' THEN \
                            INSERT INTO {schema}.metadata_state AS s \
                                    (resource_uri_hash, resource_uri, namespace, metadata_key, gen, deleted, migrated) \
                                VALUES (NEW.resource_uri_hash, NEW.resource_uri, NEW.namespace, NEW.metadata_key, \
                                    pg_catalog.pg_current_xact_id(), FALSE, FALSE) \
                                ON CONFLICT (resource_uri_hash, namespace, metadata_key) DO UPDATE \
                                    SET resource_uri = EXCLUDED.resource_uri, gen = EXCLUDED.gen, deleted = EXCLUDED.deleted, \
                                        migrated = FALSE; \
                        END IF; \
                        RETURN NULL; \
                    END \
                    $function$"
                ),
                format!(
                    "CREATE TRIGGER metadata_record_state AFTER INSERT OR UPDATE OR DELETE ON {schema}.metadata \
                        FOR EACH ROW EXECUTE FUNCTION {schema}.metadata_record_state()"
                ),
                // Writes an entry, see [`Queries`](crate::backend::metadata::postgres::query::Queries). Each call runs in a
                // transaction of its own and returns `ok`, `modified` if the precondition failed, or `collision` if the row of
                // the entry is held by another resource URI or location with the same hash. A failed call raises `MV2RB`
                // inside its block, which undoes its changes as a rollback of the transaction would. Every name in it is
                // schema-qualified, as it runs with the search path of the calling session.
                format!(
                    "CREATE FUNCTION {schema}.metadata_v2_write_entry(\
                            p_location_hash BYTEA, p_location BYTEA, p_resource_uri_hash BYTEA, p_resource_uri TEXT, \
                            p_namespace TEXT, p_metadata_key TEXT, p_metadata_value BYTEA, p_etag TEXT, \
                            p_expected_etag TEXT\
                        ) RETURNS TEXT LANGUAGE plpgsql AS $function$ \
                    DECLARE \
                        locked_resource_uri TEXT; \
                        previous_etag TEXT; \
                        inserted BOOLEAN NOT NULL := FALSE; \
                        current_gen XID8; \
                        location_etag TEXT; \
                        location_gen XID8; \
                        location_found BOOLEAN; \
                        outcome TEXT; \
                    BEGIN \
                        PERFORM pg_catalog.set_config('app.origin', 'metadata_v2', true); \
                        BEGIN \
                            IF p_resource_uri IS NOT NULL THEN \
                                INSERT INTO {schema}.metadata AS m \
                                        (resource_uri_hash, resource_uri, namespace, metadata_key, metadata_value, etag) \
                                    VALUES (p_resource_uri_hash, p_resource_uri, p_namespace, p_metadata_key, \
                                        p_metadata_value, p_etag) \
                                    ON CONFLICT (resource_uri_hash, namespace, metadata_key) DO UPDATE SET etag = m.etag \
                                    RETURNING m.resource_uri, m.etag INTO locked_resource_uri, previous_etag; \
                                IF locked_resource_uri <> p_resource_uri THEN \
                                    outcome := 'collision'; \
                                    RAISE SQLSTATE 'MV2RB'; \
                                END IF; \
                                IF previous_etag = p_etag THEN \
                                    inserted := TRUE; \
                                    previous_etag := NULL; \
                                END IF; \
                                SELECT s.gen INTO current_gen FROM {schema}.metadata_state AS s \
                                    WHERE s.resource_uri_hash = p_resource_uri_hash AND s.resource_uri = p_resource_uri \
                                        AND s.namespace = p_namespace AND s.metadata_key = p_metadata_key; \
                            END IF; \
                            SELECT v.etag, v.state_gen INTO location_etag, location_gen FROM {schema}.metadata_v2 AS v \
                                WHERE v.resource_location_hash = p_location_hash AND v.resource_location = p_location \
                                    AND v.namespace = p_namespace AND v.metadata_key = p_metadata_key \
                                FOR UPDATE; \
                            location_found := FOUND; \
                            IF p_expected_etag IS NOT NULL AND p_expected_etag IS DISTINCT FROM (CASE \
                                    WHEN location_found AND (p_resource_uri IS NULL \
                                        OR location_gen IS NOT DISTINCT FROM current_gen) THEN location_etag \
                                    ELSE previous_etag \
                                END) THEN \
                                outcome := 'modified'; \
                                RAISE SQLSTATE 'MV2RB'; \
                            END IF; \
                            IF p_resource_uri IS NOT NULL AND NOT inserted THEN \
                                UPDATE {schema}.metadata SET metadata_value = p_metadata_value, etag = p_etag \
                                    WHERE resource_uri_hash = p_resource_uri_hash AND resource_uri = p_resource_uri \
                                        AND namespace = p_namespace AND metadata_key = p_metadata_key; \
                            END IF; \
                            INSERT INTO {schema}.metadata_v2 AS v (\
                                    resource_location_hash, resource_location, namespace, metadata_key, metadata_value, \
                                    etag, state_gen\
                                ) \
                                VALUES (p_location_hash, p_location, p_namespace, p_metadata_key, p_metadata_value, \
                                    p_etag, current_gen) \
                                ON CONFLICT (resource_location_hash, namespace, metadata_key) DO UPDATE \
                                    SET metadata_value = EXCLUDED.metadata_value, etag = EXCLUDED.etag, \
                                        state_gen = EXCLUDED.state_gen \
                                    WHERE v.resource_location = EXCLUDED.resource_location; \
                            IF NOT FOUND THEN \
                                outcome := 'collision'; \
                                RAISE SQLSTATE 'MV2RB'; \
                            END IF; \
                        EXCEPTION WHEN SQLSTATE 'MV2RB' THEN \
                            RETURN outcome; \
                        END; \
                        RETURN 'ok'; \
                    END \
                    $function$"
                ),
                // Deletes an entry, with the outcomes and the rollback of `metadata_v2_write_entry`.
                format!(
                    "CREATE FUNCTION {schema}.metadata_v2_delete_entry(\
                            p_location_hash BYTEA, p_location BYTEA, p_resource_uri_hash BYTEA, p_resource_uri TEXT, \
                            p_namespace TEXT, p_metadata_key TEXT, p_expected_etag TEXT\
                        ) RETURNS TEXT LANGUAGE plpgsql AS $function$ \
                    DECLARE \
                        placeholder_etag TEXT := '\"' || pg_catalog.gen_random_uuid()::TEXT || '\"'; \
                        locked_resource_uri TEXT; \
                        previous_etag TEXT; \
                        inserted BOOLEAN NOT NULL := FALSE; \
                        current_gen XID8; \
                        location_etag TEXT; \
                        location_gen XID8; \
                        location_found BOOLEAN; \
                        outcome TEXT; \
                    BEGIN \
                        PERFORM pg_catalog.set_config('app.origin', 'metadata_v2', true); \
                        BEGIN \
                            IF p_resource_uri IS NOT NULL THEN \
                                INSERT INTO {schema}.metadata AS m \
                                        (resource_uri_hash, resource_uri, namespace, metadata_key, metadata_value, etag) \
                                    VALUES (p_resource_uri_hash, p_resource_uri, p_namespace, p_metadata_key, \
                                        ''::BYTEA, placeholder_etag) \
                                    ON CONFLICT (resource_uri_hash, namespace, metadata_key) DO UPDATE SET etag = m.etag \
                                    RETURNING m.resource_uri, m.etag INTO locked_resource_uri, previous_etag; \
                                IF locked_resource_uri <> p_resource_uri THEN \
                                    outcome := 'collision'; \
                                    RAISE SQLSTATE 'MV2RB'; \
                                END IF; \
                                IF previous_etag = placeholder_etag THEN \
                                    inserted := TRUE; \
                                    previous_etag := NULL; \
                                END IF; \
                                SELECT s.gen INTO current_gen FROM {schema}.metadata_state AS s \
                                    WHERE s.resource_uri_hash = p_resource_uri_hash AND s.resource_uri = p_resource_uri \
                                        AND s.namespace = p_namespace AND s.metadata_key = p_metadata_key; \
                            END IF; \
                            SELECT v.etag, v.state_gen INTO location_etag, location_gen FROM {schema}.metadata_v2 AS v \
                                WHERE v.resource_location_hash = p_location_hash AND v.resource_location = p_location \
                                    AND v.namespace = p_namespace AND v.metadata_key = p_metadata_key \
                                FOR UPDATE; \
                            location_found := FOUND; \
                            IF p_expected_etag IS NOT NULL AND p_expected_etag IS DISTINCT FROM (CASE \
                                    WHEN location_found AND (p_resource_uri IS NULL \
                                        OR location_gen IS NOT DISTINCT FROM current_gen) THEN location_etag \
                                    ELSE previous_etag \
                                END) THEN \
                                outcome := 'modified'; \
                                RAISE SQLSTATE 'MV2RB'; \
                            END IF; \
                            IF inserted AND NOT location_found THEN \
                                outcome := 'ok'; \
                                RAISE SQLSTATE 'MV2RB'; \
                            END IF; \
                            DELETE FROM {schema}.metadata \
                                WHERE p_resource_uri IS NOT NULL AND resource_uri_hash = p_resource_uri_hash \
                                    AND resource_uri = p_resource_uri AND namespace = p_namespace \
                                    AND metadata_key = p_metadata_key; \
                            DELETE FROM {schema}.metadata_v2 \
                                WHERE resource_location_hash = p_location_hash AND resource_location = p_location \
                                    AND namespace = p_namespace AND metadata_key = p_metadata_key; \
                        EXCEPTION WHEN SQLSTATE 'MV2RB' THEN \
                            RETURN outcome; \
                        END; \
                        RETURN 'ok'; \
                    END \
                    $function$"
                ),
            ],
        )
        .await
    }

    /// Applies migration `name` unless it is recorded: in a transaction that holds the migration lock, runs each of
    /// its statements on its own and records it. Fails if `previous`, the migration before it, is not recorded.
    async fn try_apply_migration(
        &mut self,
        previous: Option<&'static str>,
        name: &'static str,
        statements: &[String],
    ) -> Result<(), MigrationError> {
        let schema = self.schema;
        let transaction = self.locked_transaction().await?;
        let recorded = transaction
            .query(
                &format!("SELECT name FROM {schema}.migrations WHERE name = ANY($1)"),
                &[&[previous.unwrap_or(name), name].as_slice()],
            )
            .await
            .map_err(MigrationError::query_execute)?
            .into_iter()
            .map(|row| row.try_get(0).map_err(MigrationError::row_fetch))
            .collect::<Result<Vec<String>, _>>()?;
        if recorded.iter().any(|recorded| recorded == name) {
            debug!(?name, "migration is already applied");
            return Ok(());
        }

        if let Some(previous) = previous {
            let previous_recorded = recorded.iter().any(|recorded| recorded == previous);
            if !previous_recorded {
                return migration_error::PreviousMigrationMissing { name, previous }.fail();
            }
        }

        info!(?name, "applying a migration");
        for statement in statements {
            transaction.batch_execute(statement).await.map_err(|source| {
                migration_error::StatementExecute {
                    statement: statement.clone(),
                }
                .into_error(source)
            })?;
        }
        transaction
            .execute(&format!("INSERT INTO {schema}.migrations(name) VALUES ($1)"), &[&name])
            .await
            .map_err(MigrationError::query_execute)?;
        transaction
            .commit()
            .await
            .map_err(|source| migration_error::TransactionCommit.into_error(source))?;
        info!(?name, "migration has been applied");

        Ok(())
    }
}
