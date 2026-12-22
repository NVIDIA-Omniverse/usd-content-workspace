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

use arc_swap::ArcSwap;
use axum::serve::ListenerExt;
use clap::Parser;
use deadpool_postgres::Pool;
use permission_auth::AuthCache;
use permission_db::config_file::{ConfigFileMetadataStorage, ConfigFilePolicyStorage};
use permission_db::postgres::{
    PostgresDatabaseOptions, PostgresMetadataStorage, PostgresPolicyStorage,
};
use permission_db::{ConnectionPool, MetadataStorage, PolicyStorage};
use permission_service::cache::Caches;
use permission_service::config::{DatabaseType, ServiceConfig};
use permission_service::events::consumer::spawn_permission_change_consumer;
use permission_service::events::publisher::wait_for_pending_events;
use permission_service::grpc::start_grpc_service;
use permission_service::http;
use permission_service::metrics;
use permission_service::metrics::Metrics;
use permission_service::pool::{
    InstrumentedMetadataStorage, InstrumentedPolicyStorage, InstrumentedPool,
};
use permission_service::service::authorization::{set_system_metadata, set_system_policies};
use permission_service::shutdown::{self, ServerResult, Shutdown};
use permission_service::state::{load_url_remapper, AppState};
use permission_service::traces;
use permission_service::url_remapper::UrlRemapper;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::net::TcpListener;
use tokio::runtime::Runtime;
use tokio::spawn;

mod database;

fn main() -> ExitCode {
    let config = ServiceConfig::parse();
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(config.service.worker_threads)
        .thread_stack_size(config.service.thread_stack_size)
        .enable_all()
        .build()
        .unwrap();

    let mut database_runtime = None;
    let exit_code = runtime.block_on(run_service(config, &mut database_runtime));

    runtime.shutdown_timeout(RUNTIME_SHUTDOWN_TIMEOUT);
    if let Some(database_runtime) =
        database_runtime.and_then(|runtime| Arc::try_unwrap(runtime).ok())
    {
        database_runtime.shutdown_timeout(RUNTIME_SHUTDOWN_TIMEOUT);
    }
    exit_code
}

/// Runs the service until it has shut down. The dedicated Postgres runtime is
/// handed back through `database_runtime` because a Tokio runtime cannot be
/// dropped from within an asynchronous context.
async fn run_service(
    config: ServiceConfig,
    database_runtime: &mut Option<Arc<Runtime>>,
) -> ExitCode {
    let _tracing = traces::configure_tracing(&config);
    match start_service(config, database_runtime).await {
        Ok(exit_code) => exit_code,
        Err(err) => {
            tracing::error!("{}", err);
            ExitCode::FAILURE
        }
    }
}

/// Builds the service from its configuration and runs it until it has shut
/// down. A startup failure is returned as its error message rather than exiting
/// the process, so the caller logs it before the log writer is flushed.
async fn start_service(
    mut config: ServiceConfig,
    database_runtime: &mut Option<Arc<Runtime>>,
) -> Result<ExitCode, String> {
    let access_log = config
        .access_log
        .config(config.tracing.structured)
        .map_err(|e| format!("Invalid access-log configuration: {e}"))?;

    let (meter_provider, meter) = metrics::build_meter(&config);
    let auth_cache = Arc::new(AuthCache::new(
        config.auth.token_cache_size,
        config.auth.token_ttl,
        config.auth.invalid_token_cache_size,
        config.auth.invalid_token_cache_ttl,
    ));
    let caches = Caches::new(&config.cache, auth_cache);
    let metrics = Metrics::new(meter_provider, meter, &caches);

    let client = Arc::new(
        config
            .client_timeouts
            .idp
            .build_client()
            .map_err(|err| format!("Failed to build IdP HTTP client: {err}"))?,
    );
    if config.auth.enabled {
        config
            .auth
            .load(&client)
            .await
            .map_err(|err| format!("Failed to initialize authentication: {err}"))?;
    } else {
        tracing::warn!(
            "!!! AUTHENTICATION IS DISABLED WITH `ENABLE_AUTH` ENVIRONMENT VARIABLE EQUAL TO {} !!! \
            Use only for development.",
            config.auth.enabled
        );
    }

    tracing::info!(
        "Running with the following configuration: \n{:#?}\n",
        config
    );

    let url_remapper = load_url_remapper(&config)?;

    let (policies, metadata): (Arc<dyn PolicyStorage>, Arc<dyn MetadataStorage>) =
        match config.database.database_type {
            DatabaseType::Postgres => {
                let pool = create_database_pool(&config).await?;
                database::spawn_token_refresher(&config, pool.clone());
                let db_pool: Arc<dyn ConnectionPool> =
                    Arc::new(InstrumentedPool::new(pool, &metrics.meter));
                let db_runtime = database_runtime
                    .insert(create_database_runtime(&config))
                    .clone();
                let options = PostgresDatabaseOptions { temporary: false };

                let dbname = config.postgres.dbname.as_deref().unwrap();

                let mut policies = PostgresPolicyStorage::new(
                    db_pool.clone(),
                    db_runtime.clone(),
                    dbname,
                    options.clone(),
                );
                policies
                    .initialize()
                    .await
                    .map_err(|err| format!("Failed to initialize policy storage: {err}"))?;
                set_system_policies(&mut policies, &config, url_remapper.as_deref()).await?;

                let metadata = PostgresMetadataStorage::new(
                    db_pool.clone(),
                    db_runtime.clone(),
                    dbname,
                    options.clone(),
                    config.auth.principal_id_claim.clone(),
                );
                metadata
                    .initialize()
                    .await
                    .map_err(|err| format!("Failed to initialize metadata storage: {err}"))?;
                set_system_metadata(&metadata, &config).await?;

                (Arc::new(policies), Arc::new(metadata))
            }
            DatabaseType::ConfigFile => {
                let metadata_path = PathBuf::from(&config.database.init.metadata_file);

                let policies = create_config_file_policy_storage(&config, url_remapper.clone());
                policies
                    .initialize()
                    .await
                    .map_err(|err| format!("Failed to initialize policy storage: {err}"))?;

                let metadata = ConfigFileMetadataStorage::new(
                    metadata_path,
                    config.auth.principal_id_claim.clone(),
                );
                metadata
                    .initialize()
                    .await
                    .map_err(|err| format!("Failed to initialize metadata storage: {err}"))?;
                set_system_metadata(&metadata, &config).await?;

                (Arc::new(policies), Arc::new(metadata))
            }
        };

    let policies: Arc<dyn PolicyStorage> =
        Arc::new(InstrumentedPolicyStorage::new(policies, &metrics));
    let metadata: Arc<dyn MetadataStorage> =
        Arc::new(InstrumentedMetadataStorage::new(metadata, &metrics));

    let state = AppState::new(
        caches,
        config,
        access_log,
        url_remapper,
        policies,
        metadata,
        metrics,
        client,
    )
    .await;

    let metrics = state.metrics.clone();
    let event_tasks = state.event_tasks.clone();
    let shutdown_args = state.config.shutdown.clone();
    let shutdown = Shutdown::default();

    spawn_permission_change_consumer(state.clone());
    spawn(shutdown::drain_after_signal(
        shutdown::termination_signals(),
        shutdown.clone(),
        shutdown_args.delay,
    ));

    let http = spawn(start_http_service(state.clone(), shutdown.clone()));
    let grpc = spawn(start_grpc_service(state, shutdown.clone()));
    let exit_code = shutdown::run_servers(http, grpc, &shutdown, shutdown_args.timeout).await;
    wait_for_pending_events(&event_tasks, PENDING_EVENTS_TIMEOUT).await;
    metrics.shutdown();
    Ok(exit_code)
}

const PENDING_EVENTS_TIMEOUT: Duration = Duration::from_secs(2);

/// Resolves the initial Postgres password and builds the connection pool behind
/// an `ArcSwap` so a rotated token can replace it at runtime. The password is
/// either a static secret/file or a short-lived token read from a token file.
#[tracing::instrument(level = "info", skip(config))]
pub(crate) async fn create_database_pool(
    config: &ServiceConfig,
) -> Result<Arc<ArcSwap<Pool>>, String> {
    let password = resolve_initial_password(config).await?;
    let pool = database::build_postgres_pool(config, &password)
        .map_err(|err| format!("Failed to build Postgres connection pool: {err}"))?;
    Ok(Arc::new(ArcSwap::from_pointee(pool)))
}

/// Resolves the initial Postgres password. A credential file (token or password
/// file) may be mounted by a sidecar a few seconds after the container starts,
/// so file reads are retried for a bounded time before failing closed. Inline
/// passwords and misconfiguration fail immediately since waiting cannot help.
async fn resolve_initial_password(config: &ServiceConfig) -> Result<String, String> {
    let postgres = &config.postgres;
    let waits_for_file = postgres.token_file.is_some() || postgres.password_file.is_some();
    let deadline = Instant::now() + postgres.credential_wait_timeout;

    loop {
        match read_initial_password(config).await {
            Ok(password) => return Ok(password),
            Err(err) if waits_for_file && Instant::now() < deadline => {
                tracing::warn!(
                    "Postgres credential file not ready yet ({}); retrying in {:?}",
                    err,
                    postgres.credential_wait_interval
                );
                tokio::time::sleep(postgres.credential_wait_interval).await;
            }
            Err(err) => {
                return Err(format!("Failed to resolve Postgres password: {err}"));
            }
        }
    }
}

async fn read_initial_password(
    config: &ServiceConfig,
) -> Result<String, Box<dyn std::error::Error>> {
    if let Some(path) = &config.postgres.token_file {
        database::read_postgres_token(path).await
    } else {
        config.postgres.get_password()
    }
}

#[tracing::instrument(level = "info", skip(config))]
pub(crate) fn create_database_runtime(config: &ServiceConfig) -> Arc<tokio::runtime::Runtime> {
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .thread_name("postgres")
        .worker_threads(config.postgres.worker_threads)
        .enable_all()
        .build()
        .expect("Failed to create tokio runtime for PostgresPolicyStorage");
    Arc::new(runtime)
}

/// Builds the config-file policy storage. With `url_remapper`, every policy
/// loaded from the file is remapped with the same rules as request resources.
pub(crate) fn create_config_file_policy_storage(
    config: &ServiceConfig,
    url_remapper: Option<Arc<UrlRemapper>>,
) -> ConfigFilePolicyStorage {
    let storage = ConfigFilePolicyStorage::new(PathBuf::from(&config.database.init.policies_file));
    match url_remapper {
        Some(remapper) => storage.with_policy_rewriter(Arc::new(move |policy: &str| {
            remapper.rewrite_policy_text(policy)
        })),
        None => storage,
    }
}

pub(crate) async fn start_http_service(state: AppState, shutdown: Shutdown) -> ServerResult {
    let listener = TcpListener::bind("0.0.0.0:3000").await?;
    tracing::info!("Listening HTTP on http://0.0.0.0:3000");
    Ok(serve_http(listener, state, shutdown).await?)
}

/// Serves the REST API on `listener` until the service has drained.
pub(crate) async fn serve_http(
    listener: TcpListener,
    state: AppState,
    shutdown: Shutdown,
) -> std::io::Result<()> {
    let router = http::configure_router(state);
    let listener = listener.tap_io(|tcp_stream| {
        if let Err(err) = tcp_stream.set_nodelay(true) {
            tracing::warn!("Failed to set TCP_NODELAY on incoming connection: {}", err);
        }
    });
    axum::serve(listener, router)
        .with_graceful_shutdown(async move { shutdown.draining().await })
        .await
}

const RUNTIME_SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(1);

#[cfg(test)]
mod tests;
