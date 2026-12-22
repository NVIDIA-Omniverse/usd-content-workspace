<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Storage Service

Connect a test bucket to the Storage API and use PostgreSQL to attach metadata to objects. The example uses S3 access keys. For EKS with IRSA or AKS with Azure Blob, [use workload identity](#use-workload-identity). Keep one backend until the first round trip passes.

## Before you begin

Complete [Requirements](requirements.md) and [publish your image](build.md#move-images-to-a-shared-cluster). Use the private test kubeconfig, namespace `storage-apis` and the same `VALUES` directory throughout. Run from the repository root. Keep network access restricted until [permission checks](permissions.md) are enabled. This initial release accepts unauthenticated requests.

Provision a disposable bucket or container and a database with a schema the application can initialize. Give the test account list, read and write access to the test prefix. Use your secret manager to create `storage-backend` in this namespace. The [environment references](../../../storage/reference/storage-service/docs/helm/env-var-interpolation.rst) in the access-key example read `STORAGE_ACCESS_ID`, `STORAGE_SECRET_KEY` and `METADATA_DB_PASSWORD`. With workload identity and the same PostgreSQL configuration, only the database password is required here.

## Configure the backend

Edit `$VALUES/storage.yaml` from [the S3 example](values/storage.yaml). Use the same canonical bucket address in client requests, policies and thumbnail settings. The example test folder is `https://workspace-demo.s3.us-west-2.amazonaws.com/Projects/`.

| Field | Type | Required here | Value and purpose |
| --- | --- | --- | --- |
| `config.storage.s3.endpoints` | Map keyed by URL | For S3 | One regional S3 bucket URL. Use the full URL as the key. |
| `credentials.accessKey` | Object | For this example | `accessKeyId` and `secretAccessKey` are environment references. See [backend credential modes](../../../storage/reference/storage-service/docs/helm/storage-backend.rst). |
| `metadataBackend` | String | For metadata | `projects` selects the matching key under `config.metadata`. |
| `config.metadata.projects.postgres` | Object | For this example | Set `host`, `dbname` and `credentials.password.user` to database strings. Use `sslMode: require` and a password reference. |
| `service.annotations` | Map of strings | For Auto Discovery | Set `discovery.omniverse.nvidia.com/enabled` to `"true"`. |

The Kubernetes Secret maps each key to a nonempty value. Set the following fields in the private override, leaving the environment variable references as written.

| Field within the endpoint or database | Type | Required here | Source |
| --- | --- | --- | --- |
| `credentials.accessKey.accessKeyId` | String | S3 | `${STORAGE_ACCESS_ID}` from `storage-backend` |
| `credentials.accessKey.secretAccessKey` | String | S3 | `${STORAGE_SECRET_KEY}` from the same Secret |
| `postgres.credentials.password.user` | String | Metadata | Database role with access to the selected schema |
| `postgres.credentials.password.password` | String | Metadata | `${METADATA_DB_PASSWORD}` from the same Secret |

For **S3 access keys only**, check for missing or empty keys without printing the contents of the Secret.

```bash
# Run in a Bash terminal.
kubectl -n storage-apis get secret storage-backend -o json |
  jq -e '.data | [.STORAGE_ACCESS_ID, .STORAGE_SECRET_KEY, .METADATA_DB_PASSWORD] | all(type == "string" and length > 0)'
```

Expect `true`. For `NotFound` or `false`, correct the Secret in the selected namespace. Review [Metadata routing](../../../storage/reference/storage-service/docs/helm/storage-metadata.rst) if using more than one database.

## Use workload identity

Use a service account that your platform team has already authorized for the test prefix. In your private `storage.yaml`, set `serviceAccount.name` to that exact name. For an existing account set `serviceAccount.create: false` and verify its annotations separately. For a chart-managed account use `serviceAccount.create: true` and the annotations in the linked example. Confirm the identity binding matches the namespace and account.

- **EKS with IRSA and S3**. Follow the [IRSA values](../../../skills/usd-content-workspace-expert/references/deploy-production-stack-storage-service.md#s3). Use the bucket's regional HTTPS URL as the endpoint key. Remove `credentials.accessKey` and use `credentials.webIdentityToken` with the injected token file and role ARN.
- **AKS with Azure Blob**. Follow the [federated values](../../../skills/usd-content-workspace-expert/references/deploy-production-stack-storage-service.md#azure-blob-storage). Remove `config.storage.s3` entirely. Key `config.storage.azureBlob.endpoints` by the HTTPS account URL. Put the container in object addresses such as `https://example.blob.core.windows.net/assets/Projects/`. Update policies, subscriptions and preview prefixes to match.

Replace the sample block in the file. Layering a second map over it can leave the original endpoint or static credentials active. Preserve the Discovery annotation, endpoint `metadataBackend: projects`, `config.metadata.projects.postgres` and `extraEnvFrom` reference to `storage-backend`. Keep the [injected environment references](../../../storage/reference/storage-service/docs/helm/storage-backend.rst) literal. Check the database password without displaying it.

```bash
kubectl -n storage-apis get secret storage-backend -o json |
  jq -e '.data.METADATA_DB_PASSWORD | type == "string" and length > 0'
```

Require `true`. Verify the rendered service account name, annotations where managed, pod labels, single endpoint and metadata binding. Confirm the workload identity webhook injected the expected variable names and token mount in the running pod without reading tokens. Capabilities alone cannot prove object access.

## Install and check Storage

Use this command only for initial setup. For later upgrades preserve [authentication](ingress.md#apply-protected-routes) and any [event settings](notifications.md#connect-storage) in the same release.

```bash
# Run in a Bash terminal.
helm upgrade --install storage-service storage/reference/storage-service/helm \
  -n storage-apis -f "$VALUES/storage.yaml" -f "$VALUES/images/storage.yaml" --wait
kubectl -n storage-apis rollout status deployment/storage-service
kubectl -n storage-apis get --raw \
  /api/v1/namespaces/storage-apis/services/storage-service:8012/proxy/v1beta/capabilities/services
```

Expect a successful rollout and a response containing `fileobject`. REST listens on 8012 and gRPC on 8011. If `services/proxy` access is forbidden, use a loopback port forward to the same service and request `/v1beta/capabilities/services`. For a bootstrap failure, check the database grants and [chart defaults](../../../storage/reference/storage-service/helm/values.yaml). For an existing database, review [migrations](../../../storage/reference/storage-service/docs/helm/migration.rst).

For events or automatic previews, continue to [Notification Services](notifications.md). Otherwise go to [Discovery](discovery.md). Prove actual backend access with the [writer and reader test](integration-tests.md#compare-two-identities) after securing the route.
