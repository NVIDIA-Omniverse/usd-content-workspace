# Runbooks: recover a degraded deployment

> **Applies to:** a deployed stack that worked and has degraded · **Released:** Developer Guide 1.3.0 inventory (operator runbooks in the [published guide](https://docs.omniverse.nvidia.com/ovstorage/ovstorage-guide/latest/index.html)) · **This repo's snapshot:** [v0.2 source table](versions-source-snapshot.md) · **Sources:** [operator README](../../../discovery/reference/discovery-service/operator/README.md), [storage `SMOKE_TESTS.md`](../../../storage/reference/storage-service/SMOKE_TESTS.md), [storage-metadata.rst](../../../storage/reference/storage-service/docs/helm/storage-metadata.rst), [thumbnail chart README](../../../thumbnails/reference/thumbnail-service/helm/thumbnail-service/README.md), [thumbnail cutover runbook](../../../thumbnails/reference/thumbnail-service/docs/service/docs/deployment.md); adapted from the [source skill package](../NOTICE.md)

First-deployment limitations are in [operate-known-issues.md](operate-known-issues.md); release validation in [test-integration-tests.md](test-integration-tests.md); upgrades and rollback in [operate-upgrades.md](operate-upgrades.md). Notification queue incidents: [operate-notifications.md](operate-notifications.md). Live Edit: [operate-live-edit.md](operate-live-edit.md#troubleshooting).

## First response: keep the evidence

Record the failing operation, resource address, time, affected clients and recent changes. Read pod status, restarts, readiness events and logs before restarting anything. Compare the same call through ingress and from inside the cluster; separate a failed capability from a failed service.

```bash
NS=<namespace>
kubectl -n "$NS" get pods,svc,endpoints
kubectl -n "$NS" describe pod <failing-pod>
kubectl -n "$NS" logs <failing-pod> --since=30m
kubectl -n "$NS" get events --sort-by=.lastTimestamp
```

| Symptom | Go to |
| --- | --- |
| Clients cannot find services | [Discovery](#inspect-discovery) |
| Image pull failures | [ImagePullBackOff](#imagepullbackoff) |
| Stat or read fails or is slow | [Read path](#isolate-the-read-path) |
| Reads work but remote changes stay stale | [Notifications](#trace-notifications) |
| Metadata or history fails; access denied broadly; identity lookups fail | [Databases](#recover-database-dependencies) |
| `401`, `403`, `UNAUTHENTICATED` or `PERMISSION_DENIED` after enabling authentication or permissions | [401 and 403](#recover-from-401-and-403-responses) |
| Failures after rotation or at regular intervals | [Credentials](#repair-credential-delivery) |
| External calls fail, internal work; certificate errors | [TLS](#restore-tls) |
| DNS errors, refusals, timeouts, throttling | [Connectivity and capacity](#check-connectivity-and-capacity) |
| Non-AWS S3 accepts auth but rejects some operations | [S3 capabilities](#validate-s3-capabilities) |
| Thumbnails missing | [Thumbnails](#thumbnails-stopped-appearing) |
| A new release or values change fails | [operate-upgrades.md](operate-upgrades.md#roll-back-safely) |

## Inspect Discovery

The operator watches annotated Services and serves `GET /api/v2/services` on its internal port (8080) and external port (8081); require `"schema-version": 2`. Compare advertised entries with Services, ready endpoints and operator logs.

- The Service needs `discovery.omniverse.nvidia.com/enabled: "true"`.
- gRPC port: the `discovery.omniverse.nvidia.com/grpc-port` annotation, else a port named `grpc`, else the service is skipped. REST: a port named `http` or `rest`.
- `visibility` (`internal`, `external`, `both`; default `both`) and `external-rest-endpoint` / `external-grpc-endpoint` override what is published; otherwise external URLs come from Contour HTTPProxies.
- The operator calls `CapabilitiesService/ListServices` unauthenticated; a service that requires a token there is skipped.
- Reconciliation runs on Service/HTTPProxy changes and every 30 s by default.

Live Edit advertises on `50001`; the Thumbnail Service on its `grpc` port (`50051`). An advertised URL is not proof of readiness, access or client reachability; test it from the client network and refresh any cached client catalog.

Some released guide runbooks still probe `/v2alpha/services`, sometimes on Storage port 8012. That is not the operator's catalog route; use the Discovery Service and `/api/v2/services` ([apis-discovery.md](apis-discovery.md)).

## ImagePullBackOff

Compare the manifest's full repository and tag or digest with the registry. Check the pull Secret exists in the pod's namespace and targets `nvcr.io` (not the catalog or Helm host), without printing its contents. Verify NGC entitlement for the exact artifact; an employee account's access does not prove a customer's. For locally imported MicroK8s images, `microk8s ctr images ls` on the node, exact name and tag, and `imagePullPolicy: Never`; imports are per node. See [deploy-artifact-access.md](deploy-artifact-access.md).

## Isolate the read path

1. Stat a known resource with the caller's token, then read it. A successful stat narrows the fault to transfer.
2. Correlate Storage logs with backend denial, timeout or throttling; distinguish latency that grows with object size from constant per-request delay.
3. Check metadata-cache health and invalidation; a cache outage sends traffic to origin, while stale data with successful requests points at notifications.
4. For presigned redirects, test the object-store host from the client's network. Keep bearer tokens and presigned URLs out of logs.

```bash
curl --head -sS -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer ${TOKEN}" \
  "https://<storage-host>/v1alpha/fileobject/by-address/<url-encoded-address>"
```

Restore the failing dependency, reduce concurrency under throttling, and verify stat, small and large reads, latency and cache behavior. Storage configuration: [deploy-production-stack.md](deploy-production-stack.md); contract: [apis-storage.md](apis-storage.md); throttling and load shedding: [operate-scalability.md](operate-scalability.md#storage-service).

## Trace notifications

Chain: object store → backend queue (SQS or Service Bus) → Storage event subscriber (`config.storageEvents`) → Event Aggregation → RabbitMQ → Event Consumer → client.

- Measure source-queue active and dead-letter counts and growth before scaling.
- Scope subscriptions to required containers; check TTL and dead-letter-on-expiry so backlog does not become silent loss.
- Give independent environments their own queues; consumers sharing one queue each get a subset.
- Each Storage replica runs `workers` consumers per subscription, so `N` workers × `R` replicas can reach `N·R` concurrent consumers ([scalability.rst](../../../storage/reference/storage-service/docs/helm/scalability.rst)).
- Delivery is at least once; make consumers idempotent on resource address plus version or ETag.
- Dead-lettered work does not drain itself; re-drive or discard deliberately.

Details: [operate-notifications.md](operate-notifications.md).

## Recover database dependencies

Decide which database owns the failed capability: Storage metadata (PostgreSQL or CosmosDB), the Permission Service's PostgreSQL, or User Info's dependencies. Read connection, authentication and pool errors before touching pods. Check primary and volume status, DNS and TCP from the service, credential sync, and connection counts. Recover the database first; restarting consumers during the outage discards evidence and causes crash loops. Never delete and recreate a persistent database as a restart.

Storage applies PostgreSQL migrations in a bootstrap init container (`STORAGE_SERVICE_BOOTSTRAP_ONLY=true`) before replicas start; the token provisioner runs as a native sidecar and needs Kubernetes 1.29+. A pod stuck in `Init` after an upgrade usually means the bootstrap container cannot reach or authenticate to the database, or is waiting on the migration lock ("database migration is still running" every 10 s).

Verify the specific operation and normal connection use, not just pod readiness. See [deploy-permissions-and-auth.md](deploy-permissions-and-auth.md) and [deploy-userinfo.md](deploy-userinfo.md).

## Recover from 401 and 403 responses

Covers [Authentication](../../../docs/getting_started/full/authentication.md), [User Info](../../../docs/getting_started/full/userinfo.md), [Permissions](../../../docs/getting_started/full/permissions.md) and the [protected routes](../../../docs/getting_started/full/ingress.md#apply-protected-routes). Checked against this repo's unreleased source after envoy-auth-extension 2.4.0 and permission-service 0.0.53; the released charts use other `openId` keys ([envoy-auth-extension.md](deploy-permissions-and-auth-envoy-auth-extension.md#settings-reference)). Never print a whole token or paste one into a website. Never disable authentication or permissions to test.

### Find the component that answered

| Response | Emitted by | Meaning |
| --- | --- | --- |
| `401`, empty body; the extension adds no headers | Envoy auth extension ([`grpc.rs`](../../../permissions/reference/envoy-auth-extension/crates/envoy-auth-extension/src/handlers/grpc.rs)) | Edge rejected the token. Extension logs `authorization failed: <error>` at warn. |
| `403`, empty body; extension logs `authorization failed: forbidden` | Envoy auth extension | IdP `userinfo` returned 403; only with `tokenVerificationType` `opaque` or `jwtuserinfo` |
| `401` / `UNAUTHENTICATED` `unauthenticated` | Storage ([`error.rs`](../../../storage/reference/storage-service/storage-service/src/backend/permissions/error.rs)) | No bearer at Storage, or the Permission Service rejected the token. Logs `storage operation failed` at warn. |
| `403` / `PERMISSION_DENIED` `access to the resource is forbidden` | Storage | Permission Service returned `deny`. Logs `storage operation returned client error` at info ([`trace_error`](../../../storage/reference/storage-service/storage-service/src/backend/trace_error/mod.rs)). |
| `500` / `INTERNAL` `unexpected error` | Storage | The Permission Service call failed. Logs `storage operation failed` at error. |
| `401` `unauthorized`, `403` `forbidden`, `500` `internal_error` | User Info ([`authorization.md`](../../../user-identity/reference/microsoft-graph-userinfo-service/docs/service/docs/authorization.md#behavior-when-the-permission-service-is-unavailable)) | Permission Service rejected the token, returned `deny` or could not be reached. Graph refusals also give `403`. |
| `401` `Unauthorized` or `No Authorization header`; `503` `Service Unavailable` / `UNAVAILABLE` | Permission Service ([REST](../../../permissions/reference/permission-service/crates/permission-service/src/http/middlewares/auth.rs), [gRPC](../../../permissions/reference/permission-service/crates/permission-service/src/grpc/interceptors/auth.rs)) | Its own token check failed; `503` means signing keys could not be fetched |
| `403` from the Permission Service API itself (`Permission denied` on the authorization endpoints) | Permission Service | Caller lacks a meta-permission such as `permissions:view` or `permissions:diagnostics` ([cedar-policies.md](deploy-permissions-and-auth-cedar-policies.md#administrators-meta-permissions)) |

An edge `401` never reaches Storage or User Info. A `401` that Storage or User Info emits means the edge accepted the token and the Permission Service did not: compare the two charts' `openId` values.

### Decode the token locally

Use the private curl file from [Prepare private client credentials](../../../docs/getting_started/full/ingress.md#prepare-private-client-credentials). This prints selected header fields and claims, never the token or its signature:

```bash
python3 - "$AUTH_CONFIG" <<'EOF'
import base64, json, sys, time
token = open(sys.argv[1]).read().split("Bearer ", 1)[1].split('"', 1)[0]
part = lambda s: json.loads(base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)))
header, claims = (part(s) for s in token.split(".")[:2])
print({k: header.get(k) for k in ("alg", "kid")})
print({k: claims.get(k) for k in ("aud", "iss", "azp", "appid", "oid", "sub", "nbf", "exp")})
print("now:", int(time.time()), "groups:", len(claims.get("groups", [])))
EOF
helm -n "$NS" get values envoy-auth-extension | grep -A3 -E 'allowedJwt|principalIdClaim|openIdConfigurationUri'
helm -n "$NS" get values permission-service | grep -A3 -E 'allowedJwt|principalIdClaim|openIdConfigurationUri'
```

The extension logs every JWT rejection as `authorization failed: unauthorized`. For the reason, set its `observability.logging.level` to `info,permission_auth=debug` for a short window, then return it to `info`. The debug lines come from [`permission-auth`](../../../permissions/reference/envoy-auth-extension/vendor/permission-auth/src/lib.rs): `Failed to decode token: Error(<kind>)`, `JWK with ID <kid> does not exist`, `Rejecting token: <rule>` (a failed `openId.requiredJwtClaims` rule) and `Missing or empty JWT '<claim>' and 'sub' attributes`. A rejected token stays in the negative cache for `config.invalidTokenCacheTtl` (60 s): retest with a fresh token.

### Token audience mismatch

- **Symptom.** Edge `401`. With debug on: `Failed to decode token: Error(InvalidAudience)`. If only the Permission Service list differs, Storage returns `401` / `UNAUTHENTICATED` and User Info `401` `unauthorized`.
- **Diagnose.** Compare `aud` with `openId.allowedJwtAudience` in both charts. On Entra it must be the API app ID. A browser client ID or a Microsoft Graph audience means the client requested the wrong scope.
- **Fix.** Request `<api-client-id>/.default` in the client. Set the same `openId.allowedJwtAudience` in both charts ([audience design](deploy-permissions-and-auth-oidc-and-token-audiences.md#audience-design)). An empty list makes the extension reject every token. The Permission Service then exits with `Failed to initialize authentication: JWT audience is not specified`. Never add the Graph reader or browser client ID.
- **Verify.** An anonymous catalog request returns `401`. A fresh token returns the catalog. `POST /v1beta/authorization/` on the Permission Service returns a decision, not `401`.

### OIDC issuer, signing keys and clock skew

- **Wrong issuer.** Edge `401`; debug `Failed to decode token: Error(InvalidIssuer)`. List the exact `iss` the tokens carry in `openId.allowedJwtIssuers` in both charts ([issuers](deploy-permissions-and-auth-oidc-and-token-audiences.md#issuers)). The discovery document's issuer is not added implicitly. Do not empty the list: that turns off issuer checking.
- **Metadata URL unreachable at startup.** The extension and the Permission Service exit and restart with `Failed to initialize authentication: Failed to load OpenID configuration: <cause>` ([`config.rs`](../../../permissions/reference/envoy-auth-extension/vendor/permission-auth/src/config.rs)). Fetch `openId.openIdConfigurationUri` from a pod in the namespace. Then fix egress, DNS, TLS trust or the tenant ID in the URL.
- **Signing keys unreachable.** The extension logs `Failed to get JWKs: <cause>` or `Fetch JWKs request returned HTTP <status> <body>`, then `authorization failed: network error: failed to get JWKs`, and answers `401`. Until `config.jwksFailureBackoff` (10 s) passes, it logs `authorization failed: network error: JWKS fetch suppressed by failure backoff`. The Permission Service answers `503` / `UNAVAILABLE` and logs `Failed to verify user token: network error: ...` at error. Fetch the `jwks_uri` from the metadata document inside the cluster and restore the route to it.
- **Key rollover.** Debug `JWK with ID <kid> does not exist`. Keys are cached for `config.jwksTtl` (10800 s) and are not refetched for an unknown `kid`. Confirm the new `kid` is in the JWKS, then restart the extension and the Permission Service.
- **Clock skew.** Debug `Error(ExpiredSignature)` or `Error(ImmatureSignature)`. `exp` and `nbf` are checked with `config.jwtLeeway` (default 60 s, 0–300) in both charts. Compare the decoded `nbf` and `exp` with `now`. Fix time synchronization on the nodes. Raise the leeway only to cover a measured skew.
- **Verify.** The extension logs `Pulled new JWKs.` at info. A fresh token passes the edge and the Permission Service.

### Cedar policy denials in the Permission Service

- **Symptom.** Storage returns `403` / `PERMISSION_DENIED` `access to the resource is forbidden`. User Info returns `403` with `"error": "forbidden"`. Its message always reads `forbidden by identity provider`, even for a policy deny. User Info logs the `detail` at debug: `permission denied` marks a policy deny. A direct call to `POST /v1beta/authorization/` returns `200` with `"decision": "deny"` (gRPC `DECISION_DENY`). It adds `"reason": "Explicit deny."` only when a `forbid` matched and `config.enableDenyReason` is `true`; no reason means no policy matched ([`authorization.rs`](../../../permissions/reference/permission-service/crates/permission-service/src/service/authorization.rs)). The counter `authorization.request.denied` carries `deny_reason` `explicit_forbid`, `implicit`, `cross_principal_denied` or `evaluation_error`.
- **Diagnose.** As an identity holding `permissions:diagnostics`, replay the request through [`POST /v1beta/diagnostics/authorize/`](../../../permissions/reference/permission-service/docs/service/docs/diagnostics.md) to list the candidate policies in evaluation order. Check the principal ID: the `openId.principalIdClaim` value, `oid` on Entra. Check the action `service:name`; Storage maps its operations through `config.permissions.actionNames`. Check the canonical resource URL after URL remapping. For the decision trace, set the Permission Service's `observability.logging.level` to `info,permission_service=debug` for a short window. It logs `Evaluated policy '<id>' for action '<action>'.` and then `Resolved decision for action '<action>' by matched policy group.` or `... by implicit deny (no policy matched).` A policy that fails to evaluate always logs `Ignoring policy '<id>' for action '<action>' that failed to evaluate: <errors>` at warn.
- **Fix.** Add or correct the narrowest grant. Check the [traps](deploy-permissions-and-auth-cedar-policies.md#traps): `permit` priority, an unregistered service name, `principalIdClaim` changes, missing `groups`. For User Info, `permission.serviceName` (`userinfo`) must match the registered service. Never seed `permit(principal, action, resource);`.
- **Verify.** Run the allowed and denied identity pairs in [Permissions](../../../docs/getting_started/full/permissions.md#enable-storage-enforcement). Allow for decision caches before you retest a changed grant.

### Envoy auth-extension wiring

- **Not wired.** An anonymous request to a protected host succeeds. Every external host needs `httpProxy.authExtension.enabled: true` in its chart; only Discovery's bootstrap routes set `authPolicy.disabled: true`. User Info does not validate tokens itself. Contour accepts `authorization` only on TLS virtual hosts, so set `httpProxy.tls.enabled: true` ([Contour CRD](../../../discovery/reference/discovery-service/operator/deploy/local/contour-v1.33.5.yaml)).
- **Wrong reference.** `httpProxy.authExtension.extensionRef.name` and `.namespace` must name the ExtensionService: `extensionService.name`, default `auth-extension`. An empty namespace means the service chart's release namespace. The ExtensionService targets `envoy-auth-extension-service` (or `service.nameOverride`) on `service.ports.envoyAuthExt` 50051 over `h2c`.
- **Timeouts and failure mode.** `httpProxy.authExtension.responseTimeout` (default `2s`) bounds the edge wait. A failing request with no matching `authorization failed` line in the extension logs means the check never completed: the extension's pods, endpoints or IdP calls (`config.idpConnectTimeout` 5 s, `config.idpRequestTimeout` 15 s) are the cause. No chart here sets Contour `failOpen`, so these requests are rejected, not forwarded. Do not set `failOpen`; Contour reserves it for migrations.
- **Diagnose.**

  ```bash
  kubectl -n "$NS" get httpproxy                                  # STATUS valid
  kubectl -n "$NS" get httpproxy <name> -o jsonpath='{.spec.virtualhost.authorization}{"\n"}'
  kubectl -n "$NS" get extensionservice auth-extension -o jsonpath='{.spec.services}{"\n"}'
  kubectl -n "$NS" logs -l app.kubernetes.io/instance=envoy-auth-extension --since=10m | grep 'authorization failed'
  ```

- **Fix.** Correct the service chart's `httpProxy.authExtension` values and upgrade that release. Add extension replicas if checks time out under load.
- **Verify.** Follow [Validate](deploy-permissions-and-auth-envoy-auth-extension.md#validate): gRPC health serves, anonymous gets `401`, a fresh token succeeds, and `/api/v1/auth-config` stays public.

### Other install failures

Render errors, missing Secrets, Graph consent, `501` policy writes and DNS or TLS failures are in each step's recovery table: [Authentication](../../../docs/getting_started/full/authentication.md#recover-from-a-failure), [User Info](../../../docs/getting_started/full/userinfo.md#recover-from-a-failure), [Permissions](../../../docs/getting_started/full/permissions.md#recover-from-a-failure), [Ingress](../../../docs/getting_started/full/ingress.md#recover-from-a-failure). A User Info `500` `internal_error` with `permission check failed` at warn means `permission.url` is unreachable. `/users/me` skips permission checks, so its success does not prove the `userinfo` grants.

## Repair credential delivery

Identify the rejected credential and the action; expiry and missing grants need different fixes. Trace it from issuer or vault through ExternalSecret, Kubernetes Secret, mount or environment variable, to the process.

- Confirm ExternalSecret sync without printing data.
- Environment values are fixed for a pod's lifetime; rotate in the deployment source, then roll the Deployment.
- Mounted files help only if the process rereads them. Token files (Thumbnail `serviceIdentity.accessTokenFile.pollInterval`, Live Edit `pollIntervalSecs`) are reread; check the provisioner's health and file freshness.
- Thumbnail Service and worker exit if no bearer arrives within 60 s of start (`TOKEN_READY_TIMEOUT`); a lagging sidecar shows up as CrashLoopBackOff.
- For workload identity, confirm the federated credential and ServiceAccount name still match.
- Fix the issuer or provider before discarding the last working secret; never embed a credential in a running Deployment as the lasting fix.

For S3 on Storage 1.2.x use the nested `credentials` object; flat AWS keys were removed in 1.2.0 ([migration.rst](../../../storage/reference/storage-service/docs/helm/migration.rst)).

## Restore TLS

Inspect the certificate actually served for the requested SNI; distinguish expiry, not-yet-valid, missing SAN and unknown CA. Compare external and internal paths. With cert-manager, read Certificate, CertificateRequest, Order and Challenge status before forcing renewal. For OIDC key rollover, confirm the JWKS is reachable before restarting a consumer that cannot reload it. Never bypass verification as a fix. Keep changes in the release workflow.

The Thumbnail Service and worker speak plaintext HTTP/2 to Storage and Notifications and refuse `https://` endpoints; TLS for them terminates only at the Contour ingress.

## Check connectivity and capacity

Test DNS, TCP, TLS and authentication from the affected pod's network, and compare another pod, namespace or node to separate NetworkPolicy from routing. Minimal images may lack shells or `curl`; use an approved debug pod with the same network placement. A hard refusal and a black-hole timeout behave differently: timeouts hold connections. Under explicit throttling, reduce source concurrency before adding load. Do not restart healthy adapters because an upstream provider is down.

## Validate S3 capabilities

Basic read and write do not certify an S3-compatible endpoint. Configure addressing style and versioning explicitly. Exercise stat, list, versioned read, conditional write, copy, move, multipart and presigned transfer; confirm preconditions are enforced. Treat ETags as opaque. Known gaps include bodyless copy returning 411, partial version listings, key-length limits and checksum or trailer support. Anonymous credentials are read-only. Disable dependent features deliberately when unsupported.

## Thumbnails stopped appearing

| Observation | Likely cause | Action |
| --- | --- | --- |
| No errors anywhere; StorageEventQueue busy; WorkerEventQueue at zero deliveries | Worker and orchestrator disagree on `resourcePrefixes` | Compare digests of `thumbnail-service-storage-<sha256>` and `thumbnail-service-worker-<sha256>`; redeploy both with one prefix set |
| CREATEs acknowledged, nothing generated, no worker activity | WorkerEventQueue missing when the orchestrator published (publish succeeds with no bound queue) | Confirm the queue exists and the worker is Ready, then backfill with `scripts/create-missing-thumbnails.sh` |
| Worker not Ready | No consume stream: Event Consumer unreachable, missing `event_permissions` entry for `omni.thumbnail.generate`, or missing `consume-durable-queues` grant | Read worker logs; fix the Notification deployment or grants |
| Startup logs `PermissionDenied` on `CreateDurableQueue` | Identity lacks `create-durable-queues` | Grant it, or pre-create the queue |
| Pods CrashLoopBackOff early | No bearer within 60 s, both or neither identity mode, unparsable template, or an `https://` endpoint | Read the first log lines |
| `thumbnail_worker_failures_total{class="decode"}` or permanent failures | Unsupported, oversize or corrupt sources; over `maxTransformPeakBytes` | Expected for bad inputs; raise budget and memory limit together only if needed |
| `retryable_failure` and `nacks_total` climbing | Storage or associate call failing | Check Storage and the orchestrator's gRPC Service |
| `thumbnail_worker_unacknowledged_deliveries` rising | Retryables accumulating; queue nearing max length | Fix the dependency; inspect the DLQ with `ManageDeadLetteredEvents` |
| Thumbnails of thumbnails | Template shape no longer recognized | Restore a template with a distinctive shape; the writer-principal guard is inert |
| A new source's thumbnails missing only for SVG/HEIC/AVIF | Not eligible | Expected |

Per-item task status no longer exists; find an individual failure in worker logs by destination address (each permanent rejection is logged at error level before acknowledgement).

```bash
kubectl -n "$NS" logs deploy/thumbnail-service -c thumbnail-service --tail=200
kubectl -n "$NS" logs deploy/thumbnail-service-thumbnail-task-worker -c thumbnail-worker --tail=200
```

Backfill with the script's documented options (header of `scripts/create-missing-thumbnails.sh`); run `--dry-run` first:

```bash
thumbnails/reference/thumbnail-service/scripts/create-missing-thumbnails.sh \
  --folder "<watched prefix>/" --token "${TOKEN}" \
  --service http://localhost:3000 --storage <storage-grpc-host:port> --dry-run --limit 10
```

The script's usage example obtains the token from `scripts-notifications/get_jwt_token.sh`, which is not in this snapshot. Use a short-lived token from the caller's identity and keep it out of shell history.
