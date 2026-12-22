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

//! The migrations of the PostgreSQL metadata backend: migration `0003` applies to a database of release 1.2.5.

mod common;

use storage_service_protos::google::protobuf::{value::Kind, Value};

use crate::common::{random::get_random_alphanumeric_string, service::Service};

/// Migration `0003` applies to a database that release 1.2.5 used: it adds its tables and the trigger of the metadata
/// table, keeps the columns of the metadata table and its rows readable by release 1.2.5, and records no state.
#[test_log::test(tokio::test)]
async fn test_migration_0003_applies_to_a_database_of_release_1_2_5() {
    let schema = Schema::create("release_1_2_5");
    let address = format!("http://localhost:1/bucket/{}", get_random_alphanumeric_string(16));
    schema.create_tables_of_release_1_2_5();
    let etag = schema.write_as_release_1_2_5(&address, "key", "1.2.5");

    let _service = schema.start_service();

    assert_eq!(
        schema.query_strings("SELECT name FROM {schema}.migrations ORDER BY name"),
        ["0001", "0002", "0003"]
    );
    assert_eq!(
        schema.query_strings(
            "SELECT table_name::text FROM information_schema.tables WHERE table_schema = '{schema}' ORDER BY 1"
        ),
        [
            "metadata",
            "metadata_scan",
            "metadata_state",
            "metadata_v2",
            "migrations"
        ]
    );
    assert_eq!(
        schema.query_strings(
            "SELECT column_name::text FROM information_schema.columns \
                WHERE table_schema = '{schema}' AND table_name = 'metadata' ORDER BY 1"
        ),
        [
            "etag",
            "metadata_key",
            "metadata_value",
            "namespace",
            "resource_uri",
            "resource_uri_hash"
        ]
    );
    assert_eq!(
        schema.query_strings(
            "SELECT tgname::text FROM pg_catalog.pg_trigger \
                WHERE tgrelid = '{schema}.metadata'::regclass AND NOT tgisinternal"
        ),
        ["metadata_record_state"]
    );
    assert_eq!(
        schema.read_as_release_1_2_5(&address, "key"),
        Some(("1.2.5".to_owned(), etag))
    );
    assert_eq!(
        schema.query_strings("SELECT count(*)::text FROM {schema}.metadata_state"),
        ["0"]
    );
}

/// A schema of its own for a test, which is dropped with everything in it once the test passed.
struct Schema {
    name: String,
}

impl Schema {
    fn create(prefix: &str) -> Self {
        let name = format!("{prefix}_{}", get_random_alphanumeric_string(16).to_lowercase());
        common::env::get_env().unwrap_postgres().create_schema(&name);

        Self { name }
    }

    /// Starts a service whose metadata backend keeps its tables in this schema, which waits for the migrations.
    fn start_service(&self) -> Service {
        Service::builder()
            .enable_s3(true)
            .enable_postgres_metadata_in_schema(&self.name)
            .start()
    }

    /// Creates the tables that release 1.2.5 leaves after its migrations `0001` and `0002`.
    fn create_tables_of_release_1_2_5(&self) {
        self.execute_batch(
            "CREATE TABLE {schema}.migrations(name TEXT PRIMARY KEY); \
            INSERT INTO {schema}.migrations(name) VALUES ('0001'), ('0002'); \
            CREATE TABLE {schema}.metadata(\
                resource_uri_hash BYTEA NOT NULL, \
                resource_uri TEXT NOT NULL, \
                metadata_key TEXT NOT NULL, \
                metadata_value BYTEA NOT NULL, \
                etag TEXT NOT NULL, \
                namespace TEXT NOT NULL DEFAULT 'default', \
                CONSTRAINT metadata_unique_resource_namespace_key UNIQUE (resource_uri_hash, namespace, metadata_key)\
            )",
        );
    }

    /// Writes `value` to `key` of the resource URI `uri` as release 1.2.5 does and returns the etag of the write.
    fn write_as_release_1_2_5(&self, uri: &str, key: &str, value: &str) -> String {
        use storage_service::backend::metadata::utils::Digest;

        let etag = format!("\"{}\"", uuid::Uuid::new_v4());
        let statement = format!(
            "INSERT INTO {}.metadata(resource_uri_hash, resource_uri, namespace, metadata_key, metadata_value, etag) \
                VALUES ($1, $2, 'default', $3, $4, $5)",
            self.name
        );
        let (uri, key, value) = (uri.to_owned(), key.to_owned(), encoded(value));
        common::env::get_env().unwrap_postgres().with_client({
            let etag = etag.clone();
            move |client| {
                client
                    .execute(&statement, &[&Digest::compute(&uri), &uri, &key, &value, &etag])
                    .expect("failed to write as release 1.2.5")
            }
        });

        etag
    }

    /// Reads `key` of the resource URI `uri` as release 1.2.5 does, as its value and etag.
    fn read_as_release_1_2_5(&self, uri: &str, key: &str) -> Option<(String, String)> {
        use storage_service::backend::metadata::utils::{decode_value, Digest};

        let statement = format!(
            "SELECT metadata_value, etag FROM {}.metadata \
                WHERE resource_uri_hash = $1 AND resource_uri = $2 AND namespace = 'default' AND metadata_key = $3",
            self.name
        );
        let (uri, key) = (uri.to_owned(), key.to_owned());
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .query_opt(&statement, &[&Digest::compute(&uri), &uri, &key])
                .expect("failed to read as release 1.2.5")
                .map(|row| {
                    let value: Vec<u8> = row.get(0);
                    let Some(Kind::StringValue(value)) = decode_value(&value).expect("value is invalid").kind else {
                        panic!("value is not a string");
                    };

                    (value, row.get(1))
                })
        })
    }

    /// Runs `statements`, with `{schema}` replaced by the name of the schema.
    fn execute_batch(&self, statements: &str) {
        let statements = statements.replace("{schema}", &self.name);
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .batch_execute(&statements)
                .expect("failed to execute the statements")
        });
    }

    /// Runs a query whose rows hold a single text column, with `{schema}` replaced by the name of the schema.
    fn query_strings(&self, query: &str) -> Vec<String> {
        let query = query.replace("{schema}", &self.name);
        common::env::get_env().unwrap_postgres().with_client(move |client| {
            client
                .query(&query, &[])
                .expect("failed to run the query")
                .into_iter()
                .map(|row| row.get(0))
                .collect()
        })
    }
}

impl Drop for Schema {
    fn drop(&mut self) {
        if std::thread::panicking() {
            return;
        }

        let statement = format!("DROP SCHEMA {} CASCADE", self.name);
        common::env::get_env()
            .unwrap_postgres()
            .with_client(move |client| client.batch_execute(&statement).expect("failed to drop the schema"));
    }
}

fn encoded(value: &str) -> Vec<u8> {
    use storage_service::backend::metadata::utils::encode_value;

    encode_value(&Value {
        kind: Some(Kind::StringValue(value.to_owned())),
    })
    .expect("value is invalid")
    .to_vec()
}
