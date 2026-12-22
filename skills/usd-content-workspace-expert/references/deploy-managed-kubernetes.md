# Deploy to Amazon EKS or Azure AKS

Use this route for the [source snapshot](versions-source-snapshot.md) on a private test cluster. For a running installation, [capture the deployment](versions-capture-a-deployment.md) before planning changes. For NGC, check the [released inventory](versions-released-inventory.md) and matching chart values.

**Need a cluster or kubectl access?** Give the caller the relevant [official setup and connection links](../../../docs/getting_started/full/requirements.md#managed-kubernetes) and stop at that boundary. Leave provider setup to those guides. For a configured cluster skip setup and continue below.

## Check the target

1. Follow [Select a test cluster](../../../docs/getting_started/full/requirements.md#select-a-test-cluster). Require one approved context, Ready nodes, permission to create Deployments and Roles, and an absent `storage-apis` namespace. Stop on a mismatch, denial or existing namespace. Never overwrite a shared release to run this guide.
2. Confirm namespace creation rights and the permissions for the resources in the selected charts. Create the namespace once and copy [site values](../../../docs/getting_started/full/requirements.md#prepare-the-values-directory) into a private directory. Keep credentials out of values and output.
3. [Publish the selected images](../../../docs/getting_started/full/build.md#move-images-to-a-shared-cluster) from the same revision as the charts. Verify image IDs before pushing and record registry digests. For pull failures check node architecture, registry connectivity and the namespace's pull Secret. For Storage inspect the rendered pod's `imagePullSecrets` from `image.pullSecrets`. A working developer login does not prove the nodes can pull.

## Connect one backend

Choose the backend and identity the operator actually provisioned. The cluster provider alone does not select either. Use `serviceAccount.create: false` for an existing account. For the guide’s PostgreSQL binding retain `extraEnvFrom` as a list containing `secretRef: {name: storage-backend}`. Keep registry pulls, object access, database access, outbound API identity and user sign-in separate.

| Existing access | Change in the private Storage values |
| --- | --- |
| EKS with IRSA and S3 | [S3 example](deploy-production-stack-storage-service.md#s3). Set `serviceAccount.name` to the account name alone. Verify the namespace and name against the role trust policy. Use `credentials.webIdentityToken` in place of the sample access key. |
| AKS with workload identity and Azure Blob | [Azure example](deploy-production-stack-storage-service.md#azure-blob-storage). Match the federated service account and pod label. Replace the entire S3 map with `config.storage.azureBlob` and `credentials.federated`. |

Follow [Use workload identity](../../../docs/getting_started/full/storage.md#use-workload-identity) for the metadata binding, Secret checks and canonical address. Review [backend permissions](deploy-production-stack-storage-service.md#backend-permissions). Stop if federation, endpoint access or a required database is missing.

## Install and verify

Use the [source installation order](deploy-production-stack.md#order-of-installation). Render only the overlays intended for the current phase. For Storage apply the base, then protection once ready, then events if selected, then the generated image file. Preserve every active overlay on upgrades. The [all-chart check](../../../docs/getting_started/full/build.md#check-all-charts-without-deploying) includes optional services and requires the companion checkout.

- Keep initial traffic private. [Check Contour, DNS and TLS](../../../docs/getting_started/full/ingress.md), including both CRDs and every gRPC hostname. Deny direct access around the proxy. Authenticate and enforce policy before enabling protected routes.
- Verify public sign-in bootstrap, anonymous catalog rejection and [allowed and denied object access](../../../docs/getting_started/full/integration-tests.md#compare-two-identities). Check the stored bytes again after a denied overwrite. Exercise a real client.
- For events, [activate the consumer and connect the matching feed](../../../docs/getting_started/full/notifications.md#activate-the-consumer). Subscribe before writing and match the new object's address. Record observed results, failures and skipped steps. [Resolve the first failure](../../../docs/getting_started/full/troubleshooting.md) before continuing.
