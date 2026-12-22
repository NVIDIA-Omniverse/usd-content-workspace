# Changelog

All notable user-facing changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres
to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Add new entries under the planned version read from the package manifest, in the matching `Added`, `Changed`,
`Removed`, `Fixed`, or `Security` section. Create the section if needed. Do not add release dates.

## [1.3.1]

### Added

- Add the `httpProxy.rootRedirect.preservePath` Helm value (`ROOT_REDIRECT_PRESERVE_PATH`) to redirect every GET or HEAD path outside `/api`, not only `/`, keeping the request path and query in the `Location` header. Deep links to the discovery host then reach the redirect target instead of being rejected by the authorization extension. With `preservePath`, `httpProxy.rootRedirect.target.path` must not contain `?` or `#`, and the service refuses to start when `ROOT_REDIRECT_URL` contains them.
- Add the `rbac.clusterWide` Helm value to grant the chart's read access to Services and HTTPProxies through one ClusterRole and ClusterRoleBinding instead of a Role and RoleBinding in each watched namespace.

### Changed

- Update the container base image to `nvcr.io/nvidia/distroless/cc:v4.2.6` and update third-party dependencies.
- Grant the Helm chart's read access to Services and HTTPProxies through a Role and RoleBinding in each watched namespace (`config.kubeNamespace`, or the release namespace when it is empty) instead of a ClusterRole and ClusterRoleBinding, so each listed namespace must exist before you install or upgrade. Set `rbac.clusterWide` to `true` to keep one ClusterRole and ClusterRoleBinding when a listed namespace does not exist yet, when an `extraVars` entry named `KUBE_NAMESPACE` is empty or lists a namespace the Roles do not cover, or when other workloads share the service account named by `serviceAccount.name` and rely on its cluster-wide read access. RBAC objects are now named `<fullname>.<release namespace>`; upgrading removes the old ClusterRole and ClusterRoleBinding, so move any rules added to them by hand.

### Fixed

- Fix installing the chart with the same release name in a second namespace, which failed because both releases created a ClusterRole and ClusterRoleBinding with the same name.

## [1.3.0]

### Added

- Report each service's version in the v2 catalog as the optional `version` field, read from the Service's `app.kubernetes.io/version` label. The label name is set by the Helm value `config.labels.serviceVersion`.
- Query services that have no gRPC port through the Capabilities REST API v1beta (`GET /v1beta/services`) on their REST port; their catalog entries report `capability_source: "openapi"`.
- Add the `discovery.omniverse.nvidia.com/rest-port` annotation (`ANNOTATION_REST_PORT`, Helm value `config.annotations.restPort`) to set a Service's REST port.
- Accept REST-only static endpoints as `NAME=#REST_URL`.

### Changed

- Update the container base image to `nvcr.io/nvidia/distroless/cc:v4.2.3` and update third-party dependencies.
- Log a warning when a `grpc-port` or `rest-port` annotation is not a valid port number, instead of ignoring it silently. A Service with an invalid `grpc-port` annotation and no port named `grpc` is skipped, not queried over REST.

### Fixed

- Resolve HTTPProxy-derived external URLs by port: a route on the gRPC port supplies the gRPC URL, and an `h2` route on the REST port supplies the REST URL instead of being taken as the gRPC URL.
- In port-forward mode, skip a Service without a Pod selector instead of querying an arbitrary Pod in its namespace.
- In port-forward mode, forward to the Pod's `targetPort`, by number or container port name, instead of the Service port.

## [1.2.0]

### Added

- Serve the Discovery Catalog API v2beta at `GET /api/v2beta/services`; `GET /api/v2/services` remains as a compatibility alias with the same response.
- Serve the auth configuration at `/api/v1alpha` and `/api/v2beta` in addition to `/api/v1` and `/api/v2`.
- Add the `httpProxy.rootService` Helm option to route everything outside `/api` on the discovery host to another service.
- Watch several namespaces: `KUBE_NAMESPACE` and the Helm value `config.kubeNamespace` accept a comma-separated list, and the Helm value also accepts a list.
- Add an optional conformance runner that validates a Discovery catalog and selected backend Capabilities APIs, with human-readable, JSON, and JUnit reports.
- Add an implementation-independent Discovery Catalog API specification.

### Changed

- Relicense the service under the Apache License 2.0; earlier releases were NVIDIA proprietary.
- Query backend services through the Capabilities API v2beta, falling back to v2alpha for services that do not implement it yet.
- Follow `ListServices` pagination when querying backend services; a failed or runaway page sequence keeps the previous result for that service.
- Align the `/api/v2/services` response with the catalog specification: gRPC service names are deduplicated, and REST endpoints without versions are omitted.
- Update the container base image to `nvcr.io/nvidia/distroless/cc:v4.1.7` and update third-party dependencies.
- Ship third-party license notices generated from the production dependency list, including notices for code that dependencies copied from other projects.
