<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Known issues

This page lists the known defects and limitations of each usd-content-workspace release, with the workaround for each. A **release** is a tagged snapshot of every component directory, as defined in the repository [CHANGELOG](../../CHANGELOG.md). The component versions in a release are listed in [SOURCE_VERSIONS.md](../../SOURCE_VERSIONS.md) at the release tag.

Each entry has the same fields:

| Field | Meaning |
| --- | --- |
| Affects | The component and the versions or configurations that show the issue. |
| Symptom | What a deployer or client observes, quoted exactly where a tool prints an error. |
| Workaround | What to do until a fix is released. |
| Status | `Open`, or the release that fixes the issue. |

Security vulnerabilities are not listed here. Report and track them through [SECURITY.md](../../SECURITY.md).

To report a new issue, open an issue in the [usd-content-workspace repository](https://github.com/NVIDIA-Omniverse/usd-content-workspace/issues). Include the release tag, the component version from `SOURCE_VERSIONS.md`, the command you ran and its full output.

## 0.2.0

Status of this section: release candidate. The list is reviewed at each release candidate and frozen at the 0.2.0 tag. To upgrade from 0.1.0, follow the [upgrade guide](migration-1.0.md).

### Filesystem example: an empty storage root cannot be listed in `hybrid` or `no_empty` folder mode

- **Affects:** the [filesystem example](../../storage/api/filesystem_example/README.md) (Storage API `1.0.0-beta.9` snapshot) started with `FILESERVICE_TEST_FOLDER_MODE=hybrid` or `FILESERVICE_TEST_FOLDER_MODE=no_empty`. The default `native` folder mode is not affected. The Storage Service is not affected.
- **Symptom:** `ListTopLevelAddresses` advertises a root, but listing that root before anything is written to it fails. gRPC returns `StatusCode.NOT_FOUND` with details `"Resource address not found"`; REST returns `404`.
- **Workaround:** use the default `native` folder mode, or write one object under the root before listing it.
- **Status:** Fixed in [Storage API 1.0.0-beta.10](../../storage/api/CHANGELOG.md). The 0.2.0 release candidate includes the fix.

### Metadata: no standalone conformance suite

- **Affects:** custom implementations of the top-level [Metadata API](../../metadata/api/README.md) `v1beta` and `v1beta2`.
- **Symptom:** the repository has no conformance suite for these APIs. The Storage API tests for `nvidia.omniverse.storage.metadata.v1alpha` do not certify either version.
- **Workaround:** port the requests from the [Metadata implementation guide](../getting_started/metadata.md) to your endpoints and record each outcome.
- **Status:** Open.

### Thumbnails: the conformance suite does not wait for generation

- **Affects:** the [Thumbnail conformance suite](../../thumbnails/conformance/README.md) run against any Thumbnail Service implementation.
- **Symptom:** the suite passes when the service accepts a request (`202 Accepted`), before a preview exists. Thumbnail generation is asynchronous, and the API has no task or status call.
- **Workaround:** after the suite passes, confirm generation by reading the thumbnail associations of a test image, as the [Thumbnails implementation guide](../getting_started/thumbnails.md) describes. Use disposable source files: the suite leaves generated previews behind.
- **Status:** Open.

### Thumbnails: only image sources are converted

- **Affects:** the reference Thumbnail Service and thumbnail task worker.
- **Symptom:** the only generator is image to image. Video and USD sources are rejected. SVG, HEIC/HEIF and AVIF sources are skipped. WebP output is lossless and ignores the requested quality.
- **Workaround:** submit PNG or JPEG sources. For USD previews, connect a renderer of your own through the [Thumbnails API](../../thumbnails/api/README.md).
- **Status:** Open (limitation of the reference implementation).

### Storage Service: URL normalization changes which object some addresses reach

- **Affects:** Storage Service 1.2.4 and later, where `config.urlNormalizer.enabled` defaults to `true`.
- **Symptom:** repeated slashes in a resource address are collapsed, and `.` and `..` segments are resolved after percent-decoding. An object stored under a key with an empty segment (`a//b`) or a dot segment (`a/./b`) becomes unreachable, and a write can replace the object at the collapsed key.
- **Workaround:** before upgrading, search the buckets and containers for keys with empty or dot segments. Rename them, or set `config.urlNormalizer.enabled: false` in the Storage Service values. The [URL normalizer page](../../storage/reference/storage-service/docs/helm/url-normalizer.rst) gives the exact rules.
- **Status:** Working as designed since 1.2.4.

### Storage API: resource addresses in REST paths must be percent-encoded

- **Affects:** every REST client of the Storage API.
- **Symptom:** a request that puts a raw address such as `s3://bucket/a b.usd` in the path returns `404` or reaches a different object.
- **Workaround:** encode the whole address as one path segment, for example with `jq -rn --arg uri "$address" '$uri|@uri'`, as [Connect a client](../getting_started/connect.md) shows.
- **Status:** Working as designed.

### Storage Service: S3-compatible endpoints are best effort

- **Affects:** the Storage Service configured against an S3-compatible object store other than Amazon S3.
- **Symptom:** basic reads and writes work, but some operations fail on some stores. Reported examples include a bodyless copy that returns `411 Length Required`, incomplete version listings, shorter key-length limits and missing checksum or trailer support.
- **Workaround:** configure addressing style and versioning explicitly. Run the Storage conformance suite and the S3 capability checks in the [operations runbook](../../skills/usd-content-workspace-expert/references/operate-runbooks.md#validate-s3-capabilities) against the store before you rely on it. The reference deployments use Amazon S3 and Azure Blob Storage.
- **Status:** Open (limitation).

### Container images: `linux/amd64` only

- **Affects:** every container image of every service.
- **Symptom:** pods scheduled on an `arm64` node fail to start with `exec format error`.
- **Workaround:** schedule the services on `amd64` nodes, for example with the node selector `kubernetes.io/arch: amd64`.
- **Status:** Open (no `arm64` images are planned).

### USD Search integration is experimental

- **Affects:** the [USD Search deployment guide](../getting_started/full/usd-search.md).
- **Symptom:** USD Search is a separate product. It needs GPU nodes and cannot read previews through the Thumbnail Service association API.
- **Workaround:** none. Treat the integration as an experiment outside the supported scope.
- **Status:** Open (experimental).

## 0.1.0

0.1.0 was the first public release, as experimental pre-release source. Its issues are fixed in 0.2.0 or are listed again in the 0.2.0 section of this page.

### Event Consumer Service: durable queues from earlier versions are unreachable

- **Affects:** deployments upgraded to 0.1.0 (Event Consumer Service 1.12.0) from an Event Consumer Service release before 1.11.0.
- **Symptom:** a client that resumes a durable queue created before the upgrade gets no events. Broker queue names no longer embed the caller identity, so the old queues are orphaned.
- **Workaround:** recreate durable queues after the upgrade, and drain the old queues first. Queue ids share one namespace across the deployment, and a durable queue expires after 24 hours without a consumer by default.
- **Status:** Working as designed since Event Consumer Service 1.11.0.

### Filesystem example: files can land in temporary storage

- **Affects:** the filesystem example started with only the `FILESERVICE_STATIC_DIR` environment variable, as some earlier guides showed.
- **Symptom:** written files disappear when the container or process restarts.
- **Workaround:** start the service with the explicit backend option, `local-filesystem-service filesystem --static-dir /data/storage`, on a persistently mounted path. The [filesystem example README](../../storage/api/filesystem_example/README.md) documents both forms.
- **Status:** Fixed in the 0.1.0 documentation.
