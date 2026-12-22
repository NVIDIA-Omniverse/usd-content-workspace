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

mod common;

use common::{
    clients::discovery::types::v2alpha::{
        GrpcEndpoint, GrpcService, ListServicesRequest, ListServicesResponse, RestEndpoint, RestService, RestVersion,
        RestVersionDetail, ServiceEntry,
    },
    service::Service as StorageService,
    types::Interface,
};
use rstest::rstest;
use tonic::Code;

#[rstest]
#[test_log::test(tokio::test)]
async fn test_list_services_returns_the_storage_service(
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    let storage_service = StorageService::builder().enable_az(false).start();
    let client = storage_service.discovery_v2alpha_client(interface).await;
    let expected = ListServicesResponse {
        services: vec![storage_entry(false)],
        next_page_token: String::new(),
    };

    let response = client
        .list_services(Default::default())
        .await
        .expect("services list failed");

    assert_eq!(response, expected);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_list_services_includes_metadata_endpoint_when_enabled(
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    let storage_service = StorageService::builder()
        .enable_az(true)
        .enable_postgres_metadata()
        .start();
    let client = storage_service.discovery_v2alpha_client(interface).await;
    let expected = ListServicesResponse {
        services: vec![storage_entry(true)],
        next_page_token: String::new(),
    };

    let response = client
        .list_services(Default::default())
        .await
        .expect("services list failed");

    assert_eq!(response, expected);
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_list_services_returns_the_single_entry_within_a_page(
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    let storage_service = StorageService::builder().enable_az(false).start();
    let client = storage_service.discovery_v2alpha_client(interface).await;

    // storage-service is one logical service, so any page holds the whole list
    // and there is no continuation token.
    let response = client
        .list_services(ListServicesRequest {
            page_size: 1,
            page_token: String::new(),
        })
        .await
        .expect("services list failed");

    assert_eq!(response.services, vec![storage_entry(false)]);
    assert_eq!(response.next_page_token, "");
}

#[rstest]
#[test_log::test(tokio::test)]
async fn test_list_services_rejects_invalid_page_token(
    #[values(Interface::Grpc, Interface::Rest)] interface: Interface,
) {
    let storage_service = StorageService::builder().enable_az(false).start();
    let client = storage_service.discovery_v2alpha_client(interface).await;

    let status = client
        .list_services(ListServicesRequest {
            page_size: 0,
            page_token: "bogus".into(),
        })
        .await
        .expect_err("invalid page token must be rejected");

    assert_eq!(status.code(), Code::InvalidArgument);

    // `"1"` == the advertised service count: an end-boundary token the server never issues.
    let status = client
        .list_services(ListServicesRequest {
            page_size: 0,
            page_token: "1".into(),
        })
        .await
        .expect_err("a page token equal to the service count must be rejected");

    assert_eq!(status.code(), Code::InvalidArgument);
}

// The advertised REST mount base must actually resolve on the running service once the client adds
// the resource name -- a v1beta REST path would 404. Take the capabilities endpoint out of the
// ListServices response and issue a real request under `<base>/<name>`, asserting it is served (not
// 404), so the advertisement is self-checking rather than a second copy of the same hand-built list.
// `<base>/<name>/openapi.json` exists for every group at every version it serves, so a 404 means
// discovery advertises a REST version that is not served.
#[rstest]
#[test_log::test(tokio::test)]
async fn test_every_advertised_rest_version_is_served() {
    let storage_service = StorageService::builder()
        .enable_az(true)
        .enable_postgres_metadata()
        .start();
    let client = reqwest::Client::new();

    let response = storage_service
        .discovery_v2alpha_client(Interface::Grpc)
        .await
        .list_services(Default::default())
        .await
        .expect("services list failed");
    let urls = response
        .services
        .iter()
        .flat_map(|service| service.rest_services.iter())
        .flat_map(|rest| rest.endpoints.iter())
        .flat_map(|endpoint| {
            endpoint.versions.iter().map(|version| {
                let base = &version.url_detail.as_ref().expect("REST base path advertised").path;

                format!(
                    "{}{base}/{}/openapi.json",
                    storage_service.rest_endpoint(),
                    endpoint.name
                )
            })
        })
        .collect::<Vec<_>>();
    let statuses = futures::future::join_all(urls.iter().map(|url| client.get(url).send())).await;

    let not_served = urls
        .iter()
        .zip(statuses)
        .filter(|(_, status)| {
            status
                .as_ref()
                .map_or(true, |response| response.status() == reqwest::StatusCode::NOT_FOUND)
        })
        .map(|(url, _)| url.as_str())
        .collect::<Vec<_>>();
    assert!(urls.iter().any(|url| url.contains("/v1beta/fileobject/")));
    assert_eq!(not_served, Vec::<&str>::new());
}

fn storage_entry(metadata_enabled: bool) -> ServiceEntry {
    let mut groups = vec![
        api_group(
            "fileobject",
            &[
                (
                    "v1alpha",
                    "nvidia.omniverse.storage.fileobject.v1alpha.FileObjectService",
                ),
                ("v1beta", "nvidia.omniverse.storage.fileobject.v1beta.FileObjectService"),
                (
                    "v1beta2",
                    "nvidia.omniverse.storage.fileobject.v1beta2.FileObjectService",
                ),
            ],
        ),
        api_group(
            "filefolder",
            &[
                (
                    "v1alpha",
                    "nvidia.omniverse.storage.filefolder.v1alpha.FileFolderService",
                ),
                ("v1beta", "nvidia.omniverse.storage.filefolder.v1beta.FileFolderService"),
                (
                    "v1beta2",
                    "nvidia.omniverse.storage.filefolder.v1beta2.FileFolderService",
                ),
            ],
        ),
        api_group(
            "capabilities",
            &[
                (
                    "v1alpha",
                    "nvidia.omniverse.storage.capabilities.v1alpha.CapabilitiesService",
                ),
                (
                    "v1beta",
                    "nvidia.omniverse.storage.capabilities.v1beta.CapabilitiesService",
                ),
            ],
        ),
        api_group(
            "versioning",
            &[
                (
                    "v1alpha",
                    "nvidia.omniverse.storage.versioning.v1alpha.VersioningService",
                ),
                ("v1beta", "nvidia.omniverse.storage.versioning.v1beta.VersioningService"),
                (
                    "v1beta2",
                    "nvidia.omniverse.storage.versioning.v1beta2.VersioningService",
                ),
            ],
        ),
    ];

    if metadata_enabled {
        // The metadata group is served under the storage-namespace package
        // `nvidia.omniverse.storage.metadata.v1alpha` and the top-level packages
        // `nvidia.omniverse.metadata.v1beta` and `nvidia.omniverse.metadata.v1beta2`. Each is served
        // over gRPC and REST, at `/{version}/metadata`.
        groups.push(ApiGroup {
            grpc: vec![
                "nvidia.omniverse.storage.metadata.v1alpha.MetadataService".into(),
                "nvidia.omniverse.metadata.v1beta.MetadataService".into(),
                "nvidia.omniverse.metadata.v1beta2.MetadataService".into(),
            ],
            rest: RestEndpoint {
                name: "metadata".into(),
                versions: ["v1alpha", "v1beta", "v1beta2"]
                    .into_iter()
                    .map(|version| RestVersion {
                        version: version.into(),
                        url_detail: Some(RestVersionDetail {
                            path: format!("/{version}"),
                        }),
                    })
                    .collect(),
            },
        });
    }

    let grpc_endpoints: Vec<GrpcEndpoint> = groups
        .iter()
        .flat_map(|group| group.grpc.iter())
        .map(|service_name| GrpcEndpoint {
            service_name: service_name.clone(),
        })
        .collect();

    ServiceEntry {
        service_name: "storage".into(),
        grpc_services: vec![GrpcService {
            endpoints: grpc_endpoints,
        }],
        rest_services: vec![RestService {
            endpoints: groups.into_iter().map(|group| group.rest).collect(),
        }],
    }
}

struct ApiGroup {
    grpc: Vec<String>,
    rest: RestEndpoint,
}

fn api_group(name: &str, versions: &[(&str, &str)]) -> ApiGroup {
    ApiGroup {
        grpc: versions.iter().map(|(_, service)| (*service).into()).collect(),
        rest: RestEndpoint {
            name: name.into(),
            // Every version is served over both gRPC and REST.
            versions: versions
                .iter()
                .map(|(version, _)| RestVersion {
                    version: (*version).into(),
                    // The advertised path is the version mount base only; the resource name is
                    // carried by `RestEndpoint.name`.
                    url_detail: Some(RestVersionDetail {
                        path: format!("/{version}"),
                    }),
                })
                .collect(),
        },
    }
}
