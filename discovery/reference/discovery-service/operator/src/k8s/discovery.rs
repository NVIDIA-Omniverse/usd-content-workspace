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

use crate::client::{capabilities, rest_capabilities};
use crate::config::Config;
use crate::k8s::httpproxy::HTTPProxy;
use crate::k8s::namespaces::select_services;
use crate::state::{CapabilityEntry, CapabilitySource, ServiceInfo, SharedState};
use futures_util::StreamExt;
use k8s_openapi::api::core::v1::{Pod, Service};
use k8s_openapi::apimachinery::pkg::util::intstr::IntOrString;
use kube::api::ListParams;
use kube::runtime::watcher;
use kube::{Api, Client, ResourceExt};
use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

pub async fn run_discovery(
    client: Client,
    config: Arc<Config>,
    internal_state: SharedState,
    external_state: SharedState,
) {
    let (notify_tx, mut notify_rx) = tokio::sync::mpsc::channel::<()>(16);

    let namespaces = config.watched_namespaces();
    if namespaces.is_empty() {
        tracing::info!("watching all namespaces");
    } else {
        tracing::info!(namespaces = %namespaces.join(","), "watching namespaces");
    }

    for svc_api in scoped_apis::<Service>(&client, &namespaces) {
        spawn_watcher(svc_api, notify_tx.clone(), "service", false);
    }

    let http_proxy_apis = scoped_apis::<HTTPProxy>(&client, &namespaces);

    // HTTPProxy support is optional. Probe it once before starting a watcher:
    // a missing CRD returns 404 immediately and otherwise causes the watcher
    // to retry in a tight loop, starving service reconciliation. The CRD is
    // cluster-wide, so one probe covers every watched namespace.
    let http_proxy_enabled = match http_proxy_apis[0]
        .list(&ListParams::default().limit(1))
        .await
    {
        Ok(_) => true,
        Err(e) => {
            tracing::info!(error = %e, "HTTPProxy discovery disabled");
            false
        }
    };

    if http_proxy_enabled {
        for http_proxy_api in http_proxy_apis {
            spawn_watcher(http_proxy_api, notify_tx.clone(), "HTTPProxy", true);
        }
    }

    let periodic_notify = notify_tx.clone();
    let interval_secs = config.reconcile_interval_secs;
    tokio::spawn(async move {
        let mut interval = tokio::time::interval(Duration::from_secs(interval_secs));
        loop {
            interval.tick().await;
            let _ = periodic_notify.try_send(());
        }
    });

    let _ = notify_tx.try_send(());

    while notify_rx.recv().await.is_some() {
        while notify_rx.try_recv().is_ok() {}
        tokio::time::sleep(Duration::from_millis(500)).await;
        while notify_rx.try_recv().is_ok() {}

        if let Err(e) = reconcile(
            &client,
            &config,
            &internal_state,
            &external_state,
            http_proxy_enabled,
        )
        .await
        {
            tracing::error!(error = %e, "reconciliation failed");
        }
    }
}

/// One `Api` per watched namespace, or a single cluster-wide `Api` when no
/// namespaces are listed. Never empty.
fn scoped_apis<K>(client: &Client, namespaces: &[String]) -> Vec<Api<K>>
where
    K: kube::Resource<Scope = k8s_openapi::NamespaceResourceScope>,
    <K as kube::Resource>::DynamicType: Default,
{
    if namespaces.is_empty() {
        vec![Api::all(client.clone())]
    } else {
        namespaces
            .iter()
            .map(|ns| Api::namespaced(client.clone(), ns))
            .collect()
    }
}

/// Nudges the reconcile loop on every change the watcher sees. A Service
/// watcher keeps going after an error (the watcher retries on its own); an
/// HTTPProxy watcher stops, as it always has.
fn spawn_watcher<K>(
    api: Api<K>,
    notify: tokio::sync::mpsc::Sender<()>,
    label: &'static str,
    stop_on_error: bool,
) where
    K: kube::Resource + Clone + serde::de::DeserializeOwned + std::fmt::Debug + Send + 'static,
    <K as kube::Resource>::DynamicType: Default + Clone + std::hash::Hash + Eq,
{
    tokio::spawn(async move {
        let stream = watcher::watcher(api, watcher::Config::default());
        futures_util::pin_mut!(stream);
        while let Some(result) = stream.next().await {
            match result {
                Ok(_) => {
                    let _ = notify.try_send(());
                }
                Err(e) if stop_on_error => {
                    tracing::warn!(error = %e, "{label} watcher stopped");
                    break;
                }
                Err(e) => {
                    tracing::warn!(error = %e, "{label} watcher error");
                }
            }
        }
    });
}

async fn reconcile(
    client: &Client,
    config: &Config,
    internal_state: &SharedState,
    external_state: &SharedState,
    http_proxy_enabled: bool,
) -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    let namespaces = config.watched_namespaces();

    // Any failure listing Services aborts the cycle, so a transient error in one
    // namespace never drops that namespace's services from the catalog.
    let mut services = Vec::new();
    for svc_api in scoped_apis::<Service>(client, &namespaces) {
        services.extend(svc_api.list(&ListParams::default()).await?.items);
    }
    let (services, collisions) =
        select_services(services, &namespaces, &config.annotations.discovery_enabled);
    for collision in &collisions {
        tracing::warn!(
            service = %collision.name,
            used_namespace = %collision.winner_namespace,
            ignored_namespace = %collision.ignored_namespace,
            "annotated Service name exists in more than one watched namespace; \
             using the first-listed namespace and ignoring the other"
        );
    }

    let mut http_proxies = Vec::new();
    if http_proxy_enabled {
        for http_proxy_api in scoped_apis::<HTTPProxy>(client, &namespaces) {
            match http_proxy_api.list(&ListParams::default()).await {
                Ok(list) => http_proxies.extend(list.items),
                Err(e) => tracing::warn!(error = %e, "failed to list HTTPProxies"),
            }
        }
    }

    let proxy_map = build_proxy_map(&http_proxies, &config.annotations.base_path);
    let mut new_internal: HashMap<String, ServiceInfo> = HashMap::new();
    let mut new_external: HashMap<String, ServiceInfo> = HashMap::new();

    for svc in &services {
        let annotations = match svc.metadata.annotations.as_ref() {
            Some(a) => a,
            None => continue,
        };

        let enabled = annotations.get(&config.annotations.discovery_enabled);
        if !matches!(enabled, Some(value) if value == "true") {
            continue;
        }

        let visibility = annotations
            .get(&config.annotations.visibility)
            .map(|v| v.as_str())
            .unwrap_or("both");
        let expose_internal = matches!(visibility, "internal" | "both");
        let expose_external = matches!(visibility, "external" | "both");

        if !expose_internal && !expose_external {
            tracing::warn!(
                service = %svc.name_any(),
                visibility = %visibility,
                "unknown visibility value, expected 'internal', 'external', or 'both'; skipping"
            );
            continue;
        }

        let svc_name = svc.name_any();
        let namespace = svc.namespace().unwrap_or_default();
        let grpc_annotation = annotation_port(svc, &config.annotations.grpc_port);
        let rest_annotation = annotation_port(svc, &config.annotations.rest_port);
        for (annotation, result) in [
            (&config.annotations.grpc_port, &grpc_annotation),
            (&config.annotations.rest_port, &rest_annotation),
        ] {
            if let Err(value) = result {
                tracing::warn!(
                    service = %svc_name,
                    annotation = %annotation,
                    value = %value,
                    "ignoring annotation: not a valid port number"
                );
            }
        }
        let grpc_port = resolve_port(&grpc_annotation, svc, GRPC_PORT_NAMES);
        let rest_port = resolve_port(&rest_annotation, svc, REST_PORT_NAMES);

        let (source, capabilities_port) =
            match select_transport(grpc_port, rest_port, grpc_annotation.is_err()) {
                Ok(transport) => transport,
                Err(reason) => {
                    tracing::warn!("detected discovery annotation for {svc_name} but {reason}");
                    continue;
                }
            };

        let capabilities = if config.use_kube_portforward {
            query_via_portforward(
                client,
                &namespace,
                svc,
                &svc_name,
                source,
                capabilities_port,
            )
            .await
        } else {
            let internal_endpoint = format!(
                "http://{}.{}.svc.cluster.local:{}",
                svc_name, namespace, capabilities_port
            );
            match source {
                CapabilitySource::Grpc => {
                    capabilities::query_capabilities(&internal_endpoint).await
                }
                CapabilitySource::OpenApi => {
                    rest_capabilities::query_rest_capabilities(&internal_endpoint).await
                }
            }
        };

        let capabilities = match capabilities {
            Ok(capabilities) => capabilities,
            Err(e) => {
                tracing::warn!(
                    service = %svc_name,
                    error = %e,
                    "failed to query capabilities"
                );
                if expose_internal {
                    retain_previous(&svc_name, internal_state, &mut new_internal).await;
                }
                if expose_external {
                    retain_previous(&svc_name, external_state, &mut new_external).await;
                }
                continue;
            }
        };

        let version = service_version(svc, &config.labels.service_version);

        if expose_internal {
            let internal_rest = rest_port.map(|port| {
                format!(
                    "http://{}.{}.svc.cluster.local:{}",
                    svc_name, namespace, port
                )
            });
            let internal_grpc = grpc_port.map(|port| {
                format!(
                    "http://{}.{}.svc.cluster.local:{}",
                    svc_name, namespace, port
                )
            });

            new_internal.insert(
                svc_name.clone(),
                ServiceInfo::from_capabilities(
                    svc_name.clone(),
                    internal_rest,
                    internal_grpc,
                    capabilities.clone(),
                )
                .with_version(version.clone())
                .with_capability_source(source),
            );
        }

        if expose_external {
            let (proxy_rest, proxy_grpc) = proxy_map
                .get(&(namespace.clone(), svc_name.clone()))
                .map(|entries| resolve_proxy_urls(entries, rest_port, grpc_port))
                .unwrap_or((None, None));

            let ext_rest = annotations
                .get(&config.annotations.external_rest_endpoint)
                .cloned()
                .or(proxy_rest);
            let ext_grpc = annotations
                .get(&config.annotations.external_grpc_endpoint)
                .cloned()
                .or(proxy_grpc);

            if ext_rest.is_some() || ext_grpc.is_some() {
                let info = ServiceInfo::from_capabilities(
                    svc_name.clone(),
                    ext_rest,
                    ext_grpc,
                    capabilities,
                )
                .with_version(version)
                .with_capability_source(source);
                if info.rest.is_some() || info.grpc.is_some() {
                    new_external.insert(svc_name.clone(), info);
                }
            }
        }
    }

    apply_state(internal_state, new_internal, "internal").await;
    apply_state(external_state, new_external, "external").await;
    Ok(())
}

async fn apply_state(state: &SharedState, new_state: HashMap<String, ServiceInfo>, label: &str) {
    let mut state_lock = state.write().await;
    if *state_lock != new_state {
        for (name, info) in &new_state {
            let event = if !state_lock.contains_key(name) {
                "discovered"
            } else if state_lock.get(name) != Some(info) {
                "updated"
            } else {
                continue;
            };
            tracing::info!("{event} {label} service:\n{}", format_service_yaml(info));
        }
        for name in state_lock.keys() {
            if !new_state.contains_key(name) {
                tracing::info!("removed {label} service:\n  name: {name}");
            }
        }
        tracing::info!(total = new_state.len(), "{label} reconciliation complete");

        *state_lock = new_state;
    } else {
        tracing::debug!(total = state_lock.len(), "{label} reconciled (unchanged)");
    }
}

async fn query_via_portforward(
    client: &Client,
    namespace: &str,
    svc: &Service,
    svc_name: &str,
    source: CapabilitySource,
    port: u16,
) -> Result<Vec<CapabilityEntry>, Box<dyn std::error::Error + Send + Sync>> {
    let pod_api: Api<Pod> = Api::namespaced(client.clone(), namespace);

    let selector = svc
        .spec
        .as_ref()
        .and_then(|s| s.selector.as_ref())
        .map(|labels| {
            labels
                .iter()
                .map(|(k, v)| format!("{k}={v}"))
                .collect::<Vec<_>>()
                .join(",")
        })
        .filter(|selector| !selector.is_empty())
        .ok_or_else(|| format!("service {svc_name} has no pod selector"))?;

    let pods = pod_api
        .list(&ListParams::default().labels(&selector))
        .await?;

    let (pod_name, pod_port) =
        forward_target(svc, &pods.items, port).map_err(|e| format!("service {svc_name}: {e}"))?;

    tracing::debug!(
        service = %svc_name,
        pod = %pod_name,
        port,
        pod_port,
        "creating portforward"
    );

    let mut pf = pod_api.portforward(pod_name, &[pod_port]).await?;
    let stream = pf
        .take_stream(pod_port)
        .ok_or_else(|| format!("failed to get portforward stream for {svc_name}"))?;

    let pf_driver = tokio::spawn(async move {
        let _ = pf.join().await;
    });

    let result = match source {
        CapabilitySource::Grpc => {
            capabilities::query_capabilities_via_stream(stream, svc_name).await
        }
        CapabilitySource::OpenApi => {
            rest_capabilities::query_rest_capabilities_via_stream(stream, svc_name).await
        }
    };

    pf_driver.abort();

    result
}

/// The running Pod to port-forward to and the Pod port behind Service port `port`.
fn forward_target<'a>(svc: &Service, pods: &'a [Pod], port: u16) -> Result<(&'a str, u16), String> {
    let (pod, pod_name) = pods
        .iter()
        .filter(|p| p.status.as_ref().and_then(|s| s.phase.as_deref()) == Some("Running"))
        .find_map(|p| p.metadata.name.as_deref().map(|name| (p, name)))
        .ok_or("no running pods found")?;
    let pod_port = pod_target_port(svc, pod, port).map_err(|e| format!("port {port}: {e}"))?;
    Ok((pod_name, pod_port))
}

/// The Pod port behind Service port `port`. A port-forward connects to the Pod
/// directly, so it must use the `targetPort`, not the Service port. A numeric
/// target is used as is and a named one is looked up in the Pod's container
/// ports. A port with no target, or one missing from the Service spec (an
/// annotation can name any port), is forwarded unchanged.
fn pod_target_port(svc: &Service, pod: &Pod, port: u16) -> Result<u16, String> {
    let target = svc
        .spec
        .as_ref()
        .and_then(|spec| spec.ports.as_deref())
        .and_then(|ports| ports.iter().find(|p| p.port == i32::from(port)))
        .and_then(|p| p.target_port.as_ref());

    match target {
        None => Ok(port),
        Some(IntOrString::Int(target)) => {
            u16::try_from(*target).map_err(|_| format!("targetPort {target} is not a valid port"))
        }
        Some(IntOrString::String(name)) => pod
            .spec
            .iter()
            .flat_map(|spec| &spec.containers)
            .flat_map(|container| container.ports.iter().flatten())
            .find(|p| p.name.as_deref() == Some(name.as_str()))
            .and_then(|p| u16::try_from(p.container_port).ok())
            .ok_or_else(|| format!("pod has no container port named {name}")),
    }
}

struct ProxyEntry {
    url: String,
    port: i32,
    is_h2: bool,
    base_path: String,
}

/// Routes by (namespace, Service name). An HTTPProxy route can only reference a
/// Service in the proxy's own namespace, so the proxy's namespace is part of the
/// key: otherwise a proxy in one watched namespace would also be applied to a
/// same-named Service in another.
type ProxyMap = HashMap<(String, String), Vec<ProxyEntry>>;

fn build_proxy_map(proxies: &[HTTPProxy], base_path_annotation: &str) -> ProxyMap {
    let mut map: ProxyMap = HashMap::new();

    for proxy in proxies {
        let fqdn = match proxy.spec.virtualhost.as_ref().map(|v| &v.fqdn) {
            Some(f) => f.clone(),
            None => continue,
        };

        let tls = proxy
            .spec
            .virtualhost
            .as_ref()
            .and_then(|v| v.tls.as_ref())
            .is_some();

        let scheme = if tls { "https" } else { "http" };
        let proxy_namespace = proxy.namespace().unwrap_or_default();

        let base_path = proxy
            .metadata
            .annotations
            .as_ref()
            .and_then(|a| a.get(base_path_annotation))
            .cloned()
            .unwrap_or_default();

        for route in &proxy.spec.routes {
            for route_svc in &route.services {
                let url = format!("{}://{}", scheme, fqdn);
                map.entry((proxy_namespace.clone(), route_svc.name.clone()))
                    .or_default()
                    .push(ProxyEntry {
                        url,
                        port: route_svc.port,
                        is_h2: route_svc.protocol.as_deref() == Some("h2"),
                        base_path: base_path.clone(),
                    });
            }
        }
    }

    map
}

fn resolve_proxy_urls(
    entries: &[ProxyEntry],
    rest_port: Option<u16>,
    grpc_port: Option<u16>,
) -> (Option<String>, Option<String>) {
    // A route on the gRPC port wins; otherwise an h2 route is taken as gRPC
    // unless it is on the REST port, where it carries REST over HTTP/2.
    // Without a gRPC port there is no gRPC backend at all.
    let grpc_url = grpc_port.and_then(|grpc_port| {
        entries
            .iter()
            .find(|e| e.port as u16 == grpc_port)
            .or_else(|| {
                entries
                    .iter()
                    .find(|e| e.is_h2 && Some(e.port as u16) != rest_port)
            })
            .map(|e| e.url.clone())
    });

    // An h2 route on the REST port is REST unless that port is also the gRPC port.
    let rest_url = rest_port.and_then(|port| {
        entries
            .iter()
            .find(|e| e.port as u16 == port && (!e.is_h2 || grpc_port != Some(port)))
            .map(|e| format!("{}{}", e.url, e.base_path))
    });
    (rest_url, grpc_url)
}

/// Chooses the Capabilities API to query and the port to query it on, or why
/// the Service is skipped. gRPC is preferred; REST is used only when the
/// Service has no gRPC port. An invalid gRPC-port annotation shows the Service
/// is meant to be queried over gRPC, so it never falls back to REST.
fn select_transport(
    grpc_port: Option<u16>,
    rest_port: Option<u16>,
    invalid_grpc_annotation: bool,
) -> Result<(CapabilitySource, u16), &'static str> {
    match (grpc_port, rest_port) {
        (Some(port), _) => Ok((CapabilitySource::Grpc, port)),
        (None, _) if invalid_grpc_annotation => {
            Err("its gRPC port annotation is invalid and no port is named grpc")
        }
        (None, Some(port)) => Ok((CapabilitySource::OpenApi, port)),
        (None, None) => Err("no gRPC or REST port is defined in the service"),
    }
}

const GRPC_PORT_NAMES: &[&str] = &["grpc"];
const REST_PORT_NAMES: &[&str] = &["http", "rest"];

/// Port from the `annotation_key` annotation: `Ok(None)` when it is absent,
/// `Err` with the value when it is set but not a valid port number.
fn annotation_port(svc: &Service, annotation_key: &str) -> Result<Option<u16>, String> {
    let Some(value) = svc
        .metadata
        .annotations
        .as_ref()
        .and_then(|annotations| annotations.get(annotation_key))
    else {
        return Ok(None);
    };
    match value.trim().parse::<u16>() {
        Ok(port) if port != 0 => Ok(Some(port)),
        _ => Err(value.clone()),
    }
}

/// A transport's port: a valid annotation, then the first Service port whose
/// name is in `names`.
fn resolve_port(
    annotation: &Result<Option<u16>, String>,
    svc: &Service,
    names: &[&str],
) -> Option<u16> {
    annotation
        .as_ref()
        .ok()
        .copied()
        .flatten()
        .or_else(|| named_port(svc, names))
}

/// The first Service port whose name is in `names`.
fn named_port(svc: &Service, names: &[&str]) -> Option<u16> {
    svc.spec
        .as_ref()?
        .ports
        .as_deref()?
        .iter()
        .find(|p| p.name.as_deref().is_some_and(|name| names.contains(&name)))
        .map(|p| p.port as u16)
}

fn format_service_yaml(info: &ServiceInfo) -> String {
    let mut out = format!("  name: {}", info.name);
    if let Some(version) = &info.version {
        out.push_str(&format!("\n  version: {version}"));
    }
    out.push_str(&format!(
        "\n  capability_source: {}",
        match info.capability_source {
            crate::state::CapabilitySource::Grpc => "grpc",
            crate::state::CapabilitySource::OpenApi => "openapi",
        }
    ));

    if let Some(rest) = &info.rest {
        out.push_str(&format!("\n  rest:\n    url: {}", rest.url));
        if !rest.endpoints.is_empty() {
            out.push_str("\n    endpoints:");
            append_endpoints_yaml(&mut out, &rest.endpoints);
        }
    }

    if let Some(grpc) = &info.grpc {
        out.push_str(&format!("\n  grpc:\n    url: {}", grpc.url));
        if !grpc.endpoints.is_empty() {
            out.push_str("\n    endpoints:");
            for endpoint in &grpc.endpoints {
                out.push_str(&format!("\n      - service: {}", endpoint.service));
            }
        }
    }

    out
}

fn append_endpoints_yaml(out: &mut String, endpoints: &[crate::state::RestEndpoint]) {
    for endpoint in endpoints {
        out.push_str(&format!("\n      - name: {}", endpoint.name));
        if !endpoint.versions.is_empty() {
            out.push_str("\n        versions:");
            for (version, detail) in &endpoint.versions {
                out.push_str(&format!("\n          {version}:"));
                if let Some(path) = &detail.path {
                    out.push_str(&format!("\n            path: {path}"));
                }
            }
        }
    }
}

/// Version of a discovered Service, read from its `label` (normally
/// `app.kubernetes.io/version`, which Helm charts set from `appVersion`).
/// A missing or blank label means the version is unknown.
fn service_version(svc: &Service, label: &str) -> Option<String> {
    svc.metadata
        .labels
        .as_ref()?
        .get(label)
        .map(|value| value.trim())
        .filter(|value| !value.is_empty())
        .map(str::to_string)
}

async fn retain_previous(
    svc_name: &str,
    state: &SharedState,
    target: &mut HashMap<String, ServiceInfo>,
) {
    let prev = state.read().await;
    if let Some(existing) = prev.get(svc_name) {
        target.insert(svc_name.to_string(), existing.clone());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const BASE_PATH_KEY: &str = "discovery.omniverse.nvidia.com/base-path";

    fn proxy(namespace: &str, fqdn: &str, route_service: &str, port: i32) -> HTTPProxy {
        serde_json::from_value(serde_json::json!({
            "apiVersion": "projectcontour.io/v1",
            "kind": "HTTPProxy",
            "metadata": {"name": format!("{namespace}-proxy"), "namespace": namespace},
            "spec": {
                "virtualhost": {"fqdn": fqdn},
                "routes": [{"services": [{"name": route_service, "port": port}]}]
            }
        }))
        .expect("valid HTTPProxy")
    }

    fn key(namespace: &str, name: &str) -> (String, String) {
        (namespace.to_string(), name.to_string())
    }

    #[test]
    fn proxy_routes_are_scoped_to_the_proxys_namespace() {
        let proxies = vec![
            proxy("ns-a", "a.example.test", "shared", 80),
            proxy("ns-b", "b.example.test", "shared", 80),
        ];
        let map = build_proxy_map(&proxies, BASE_PATH_KEY);

        assert_eq!(map[&key("ns-a", "shared")][0].url, "http://a.example.test");
        assert_eq!(map[&key("ns-b", "shared")][0].url, "http://b.example.test");
        assert_eq!(map.len(), 2);
    }

    const VERSION_LABEL: &str = "app.kubernetes.io/version";

    fn service_with(labels: serde_json::Value, annotations: serde_json::Value) -> Service {
        serde_json::from_value(serde_json::json!({
            "metadata": {"name": "svc", "labels": labels, "annotations": annotations},
        }))
        .expect("valid Service")
    }

    #[test]
    fn service_version_reads_the_label() {
        let svc = service_with(
            serde_json::json!({ VERSION_LABEL: "1.2.5-hf.5" }),
            serde_json::json!({}),
        );
        assert_eq!(
            service_version(&svc, VERSION_LABEL).as_deref(),
            Some("1.2.5-hf.5")
        );
    }

    #[test]
    fn service_version_ignores_annotations() {
        let svc = service_with(
            serde_json::json!({}),
            serde_json::json!({ VERSION_LABEL: "1.2.5" }),
        );
        assert_eq!(service_version(&svc, VERSION_LABEL), None);
    }

    #[test]
    fn service_version_treats_blank_label_as_unknown() {
        let svc = service_with(
            serde_json::json!({ VERSION_LABEL: " " }),
            serde_json::json!({}),
        );
        assert_eq!(service_version(&svc, VERSION_LABEL), None);
        let svc = service_with(serde_json::json!({}), serde_json::json!({}));
        assert_eq!(service_version(&svc, VERSION_LABEL), None);
    }

    #[test]
    fn a_proxy_does_not_route_to_a_same_named_service_elsewhere() {
        let proxies = vec![proxy("ns-a", "a.example.test", "only-in-a", 80)];
        let map = build_proxy_map(&proxies, BASE_PATH_KEY);

        assert!(map.contains_key(&key("ns-a", "only-in-a")));
        assert!(!map.contains_key(&key("ns-b", "only-in-a")));
    }

    const REST_PORT_KEY: &str = "discovery.omniverse.nvidia.com/rest-port";

    fn service(annotations: serde_json::Value, ports: serde_json::Value) -> Service {
        serde_json::from_value(serde_json::json!({
            "metadata": {"name": "svc", "namespace": "ns", "annotations": annotations},
            "spec": {"ports": ports}
        }))
        .expect("valid Service")
    }

    fn rest_port(svc: &Service) -> Option<u16> {
        resolve_port(&annotation_port(svc, REST_PORT_KEY), svc, REST_PORT_NAMES)
    }

    fn grpc_port(svc: &Service) -> Option<u16> {
        resolve_port(&annotation_port(svc, GRPC_PORT_KEY), svc, GRPC_PORT_NAMES)
    }

    #[test]
    fn rest_port_annotation_overrides_port_name() {
        let svc = service(
            serde_json::json!({REST_PORT_KEY: "9000"}),
            serde_json::json!([{"name": "http", "port": 8080}]),
        );
        assert_eq!(rest_port(&svc), Some(9000));
    }

    #[test]
    fn rest_port_falls_back_to_named_port() {
        let svc = service(
            serde_json::json!({REST_PORT_KEY: "not-a-port"}),
            serde_json::json!([{"name": "rest", "port": 8080}]),
        );
        assert_eq!(rest_port(&svc), Some(8080));
    }

    #[test]
    fn rest_only_service_resolves_rest_proxy_url() {
        let proxies = vec![proxy("ns", "svc.example.test", "svc", 8080)];
        let map = build_proxy_map(&proxies, BASE_PATH_KEY);

        let (rest, grpc) = resolve_proxy_urls(&map[&key("ns", "svc")], Some(8080), None);

        assert_eq!(rest.as_deref(), Some("http://svc.example.test"));
        assert_eq!(grpc, None);
    }

    fn h2_proxy(namespace: &str, fqdn: &str, route_service: &str, port: i32) -> HTTPProxy {
        serde_json::from_value(serde_json::json!({
            "apiVersion": "projectcontour.io/v1",
            "kind": "HTTPProxy",
            "metadata": {"name": format!("{namespace}-proxy"), "namespace": namespace},
            "spec": {
                "virtualhost": {"fqdn": fqdn},
                "routes": [{"services": [{"name": route_service, "port": port, "protocol": "h2"}]}]
            }
        }))
        .expect("valid HTTPProxy")
    }

    #[test]
    fn rest_only_service_behind_an_h2_route_resolves_rest_url() {
        let proxies = vec![h2_proxy("ns", "svc.example.test", "svc", 8080)];
        let map = build_proxy_map(&proxies, BASE_PATH_KEY);

        let (rest, grpc) = resolve_proxy_urls(&map[&key("ns", "svc")], Some(8080), None);

        assert_eq!(rest.as_deref(), Some("http://svc.example.test"));
        assert_eq!(grpc, None);
    }

    #[test]
    fn grpc_service_behind_an_h2_route_resolves_grpc_url() {
        let proxies = vec![h2_proxy("ns", "svc.example.test", "svc", 50051)];
        let map = build_proxy_map(&proxies, BASE_PATH_KEY);

        let (rest, grpc) = resolve_proxy_urls(&map[&key("ns", "svc")], None, Some(50051));

        assert_eq!(rest, None);
        assert_eq!(grpc.as_deref(), Some("http://svc.example.test"));
    }

    fn entry(url: &str, port: i32, is_h2: bool) -> ProxyEntry {
        ProxyEntry {
            url: url.to_string(),
            port,
            is_h2,
            base_path: String::new(),
        }
    }

    #[test]
    fn h2_rest_route_listed_first_is_not_taken_as_grpc() {
        let entries = [
            entry("http://rest.example.test", 8080, true),
            entry("http://grpc.example.test", 50051, true),
        ];

        let (rest, grpc) = resolve_proxy_urls(&entries, Some(8080), Some(50051));

        assert_eq!(rest.as_deref(), Some("http://rest.example.test"));
        assert_eq!(grpc.as_deref(), Some("http://grpc.example.test"));
    }

    #[test]
    fn h2_route_on_the_rest_port_is_not_grpc_without_a_grpc_route() {
        let entries = [entry("http://rest.example.test", 8080, true)];

        let (rest, grpc) = resolve_proxy_urls(&entries, Some(8080), Some(50051));

        assert_eq!(rest.as_deref(), Some("http://rest.example.test"));
        assert_eq!(grpc, None);
    }

    #[test]
    fn route_on_the_grpc_port_wins_over_an_earlier_h2_route() {
        let entries = [
            entry("http://other.example.test", 9000, true),
            entry("http://grpc.example.test", 50051, false),
        ];

        let (_, grpc) = resolve_proxy_urls(&entries, None, Some(50051));

        assert_eq!(grpc.as_deref(), Some("http://grpc.example.test"));
    }

    #[test]
    fn h2_route_on_another_port_is_still_grpc() {
        let entries = [
            entry("http://rest.example.test", 8080, false),
            entry("http://grpc.example.test", 9000, true),
        ];

        let (rest, grpc) = resolve_proxy_urls(&entries, Some(8080), Some(50051));

        assert_eq!(rest.as_deref(), Some("http://rest.example.test"));
        assert_eq!(grpc.as_deref(), Some("http://grpc.example.test"));
    }

    #[test]
    fn h2_route_on_a_shared_port_is_grpc_not_rest() {
        let entries = [entry("http://svc.example.test", 8080, true)];

        let (rest, grpc) = resolve_proxy_urls(&entries, Some(8080), Some(8080));

        assert_eq!(rest, None);
        assert_eq!(grpc.as_deref(), Some("http://svc.example.test"));
    }

    #[test]
    fn transport_prefers_grpc_and_falls_back_to_rest() {
        use CapabilitySource::{Grpc, OpenApi};
        let cases = [
            (Some(50051), Some(8080), false, Some((Grpc, 50051))),
            (Some(50051), None, false, Some((Grpc, 50051))),
            (None, Some(8080), false, Some((OpenApi, 8080))),
            (None, None, false, None),
            // An invalid gRPC-port annotation falls back to a port named grpc,
            // never to REST.
            (Some(50051), Some(8080), true, Some((Grpc, 50051))),
            (None, Some(8080), true, None),
            (None, None, true, None),
        ];
        for (grpc_port, rest_port, invalid, expected) in cases {
            assert_eq!(
                select_transport(grpc_port, rest_port, invalid).ok(),
                expected,
                "grpc={grpc_port:?} rest={rest_port:?} invalid={invalid}"
            );
        }
    }

    const GRPC_PORT_KEY: &str = "discovery.omniverse.nvidia.com/grpc-port";

    #[test]
    fn annotation_port_parses_trims_and_rejects_invalid_values() {
        let port_for = |value: &str| {
            let svc = service(
                serde_json::json!({GRPC_PORT_KEY: value}),
                serde_json::json!([]),
            );
            annotation_port(&svc, GRPC_PORT_KEY)
        };
        assert_eq!(port_for("9000"), Ok(Some(9000)));
        assert_eq!(port_for(" 9000 "), Ok(Some(9000)));
        for value in ["5005l", "0", "70000", "", "not-a-port"] {
            assert_eq!(port_for(value), Err(value.to_string()), "{value:?}");
        }
        let unannotated = service(serde_json::json!({}), serde_json::json!([]));
        assert_eq!(annotation_port(&unannotated, GRPC_PORT_KEY), Ok(None));
    }

    #[test]
    fn invalid_port_annotations_fall_back_to_named_ports() {
        for value in ["not-a-port", "0", "70000", ""] {
            let svc = service(
                serde_json::json!({GRPC_PORT_KEY: value}),
                serde_json::json!([{"name": "grpc", "port": 50051}]),
            );
            assert_eq!(grpc_port(&svc), Some(50051), "{value:?}");
        }
    }

    #[test]
    fn invalid_grpc_port_annotation_without_named_port_skips_the_service() {
        let svc = service(
            serde_json::json!({GRPC_PORT_KEY: "5005l"}),
            serde_json::json!([{"name": "http", "port": 8080}]),
        );
        let grpc_annotation = annotation_port(&svc, GRPC_PORT_KEY);

        assert_eq!(grpc_port(&svc), None);
        assert!(
            select_transport(grpc_port(&svc), rest_port(&svc), grpc_annotation.is_err()).is_err()
        );
    }

    fn pod(container_ports: serde_json::Value) -> Pod {
        serde_json::from_value(serde_json::json!({
            "metadata": {"name": "pod"},
            "spec": {"containers": [{"name": "app", "ports": container_ports}]}
        }))
        .expect("valid Pod")
    }

    #[test]
    fn port_forward_uses_the_target_port() {
        let svc = service(
            serde_json::json!({}),
            serde_json::json!([
                {"name": "numeric", "port": 80, "targetPort": 8080},
                {"name": "named", "port": 81, "targetPort": "web"},
                {"name": "same", "port": 82}
            ]),
        );
        let pod = pod(serde_json::json!([{"name": "web", "containerPort": 9090}]));

        assert_eq!(pod_target_port(&svc, &pod, 80), Ok(8080));
        assert_eq!(pod_target_port(&svc, &pod, 81), Ok(9090));
        assert_eq!(pod_target_port(&svc, &pod, 82), Ok(82));
        // An annotated port that is not in the Service spec is forwarded as is.
        assert_eq!(pod_target_port(&svc, &pod, 9999), Ok(9999));
    }

    fn pod_named(name: &str, phase: &str, container_ports: serde_json::Value) -> Pod {
        serde_json::from_value(serde_json::json!({
            "metadata": {"name": name},
            "spec": {"containers": [{"name": "app", "ports": container_ports}]},
            "status": {"phase": phase}
        }))
        .expect("valid Pod")
    }

    #[test]
    fn port_forward_targets_a_running_pod_on_its_target_port() {
        let svc = service(
            serde_json::json!({}),
            serde_json::json!([{"name": "web", "port": 80, "targetPort": "web"}]),
        );
        let ports = serde_json::json!([{"name": "web", "containerPort": 8080}]);
        let pods = [
            pod_named("pending", "Pending", ports.clone()),
            pod_named("running", "Running", ports),
        ];

        assert_eq!(forward_target(&svc, &pods, 80), Ok(("running", 8080)));
        assert!(forward_target(&svc, &pods[..1], 80).is_err());
    }

    #[test]
    fn port_forward_fails_for_an_unknown_named_target_port() {
        let svc = service(
            serde_json::json!({}),
            serde_json::json!([{"port": 80, "targetPort": "missing"}]),
        );
        let pod = pod(serde_json::json!([{"name": "web", "containerPort": 8080}]));

        assert!(pod_target_port(&svc, &pod, 80).is_err());
    }
}
