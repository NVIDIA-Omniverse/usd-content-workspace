# Changelog

All notable user-facing changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres
to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Add new entries under the planned version read from the package manifest, in the matching `Added`, `Changed`,
`Removed`, `Fixed`, or `Security` section. Create the section if needed. Do not add release dates.

## [0.0.56]

### Changed

- Update the runtime base image of all three images to `nvcr.io/nvidia/distroless/cc:v4.2.6`.
- Speed up structured access logging (`observability.logging.access.enabled` with `observability.logging.structured.enabled`): the access records of one API call are now encoded once and written together, and a background thread writes all logs to stdout, so a request no longer waits for each log write. Batch requests, which produce one record per action, gain the most. The records of one call are written as consecutive lines that share one `timestamp`; a call whose records exceed 32 KiB is written in several parts, which other log lines may separate; order a call's records by `request.index`, and group the records of concurrent calls by a correlation header mapped through `observability.logging.access.headers`, such as `x-request-id`. When stdout is read more slowly than records are produced, requests wait for the log writer instead of dropping records. When the service stops, including after a startup error, it gives the log writer about one second to write the queued records; records that take longer, or that are still queued when the process is killed or crashes, are lost.

### Fixed

- Continue the caller's trace in gRPC requests. The gRPC API read the W3C trace context (`traceparent`) of a request only after its span had started, so every gRPC call, such as `CheckPermissionBatch` from Storage Service, began a new trace instead of appearing under the caller's span. The REST API was not affected.

## [0.0.55]

### Added

- Register the `MetadataNamespace` resource type (`evaluationPriority: permit`, no parent type) for `storage-service` in the default `database.init.services` Helm value, so policies can grant `storage-service:read` and `storage-service:write` on a metadata namespace, such as `MetadataNamespace::"thumbnails"`. No policies for it are seeded.
- Add the `evaluation.cache.stale_write` counter, with `reason` = `skipped`, for decisions that were evaluated but not cached because the evaluation cache was invalidated while they were computed. Any invalidation counts, so a rising counter under frequent policy writes explains a lower evaluation-cache hit ratio.
- Add an operation filter for API access logs through the `observability.logging.access.operations.include` (`ACCESS_LOG_INCLUDE_OPERATIONS`) and `observability.logging.access.operations.exclude` (`ACCESS_LOG_EXCLUDE_OPERATIONS`) Helm values, both empty by default. With an include list, only the listed operations are logged; with an exclude list, the listed operations are not logged. Entries are access-log `operation` names, such as `authorization` or `list_policies`, and apply to REST and gRPC alike. Requests that match no endpoint are always logged. Setting both lists fails rendering of the Helm chart, and an unknown operation name stops the service at startup when access logs are enabled.
- Add an optional HorizontalPodAutoscaler to the Helm chart, disabled by default (`autoscaling.enabled: false`). When enabled, it scales the Deployment between `autoscaling.minReplicas` and `autoscaling.maxReplicas` on the average CPU usage (`autoscaling.targetCPUUtilizationPercentage`), the average memory usage (`autoscaling.targetMemoryUtilizationPercentage`), or both, as a percentage of `resources.requests`, read from the Kubernetes resource metrics API, such as metrics-server. `autoscaling.behavior` sets its scaling behavior. The replica bounds and at least one target have no defaults and are required; rendering fails without them.
- Add an optional PodDisruptionBudget to the Helm chart, disabled by default (`podDisruptionBudget.enabled: false`), with exactly one of `podDisruptionBudget.minAvailable` and `podDisruptionBudget.maxUnavailable`, and the `topologySpreadConstraints` value, empty by default, to spread the service pods across nodes or zones. A constraint without `labelSelector` gets one that matches the pods of the release.
- Add graceful shutdown on `SIGTERM` and `SIGINT`. The service reports `NOT_SERVING` on the gRPC health service and keeps serving for `config.shutdown.delay` (`SHUTDOWN_DELAY`, default `5s`) so load balancers and clients stop routing to the pod. It then closes its ports, so new connections are refused, sends `GOAWAY` to gRPC clients so they reconnect to other pods, waits up to `config.shutdown.timeout` (`SHUTDOWN_TIMEOUT`, default `15s`) for in-flight requests, waits up to 2 seconds for the change events of the last writes to be published, exports pending metrics and traces, and exits. A second `SIGTERM` or `SIGINT` stops waiting for open connections; they are closed when the service exits. The new `terminationGracePeriodSeconds` Helm value (default `45`) sets the pod's grace period; keep it at least 15 seconds above the sum of the two settings. Previously the service did not handle `SIGTERM`, so Kubernetes stopped each pod only when the grace period ended, and requests in flight at that moment failed.
- Add `evaluation_priority` to each action of a `POST /v1beta/diagnostics/authorize/batch/` result, resolved from the resource type registered under that action's service, and add `resource_prefix` to the policies of both diagnostics endpoints, so hierarchy policies such as `resource in Folder::"https://main/docs/"` show the folder they apply to.

### Changed

- Update the runtime base image of all three images to `nvcr.io/nvidia/distroless/cc:v4.2.1`.
- Document the statuses `POST /v1beta/authorization/` and `POST /v1beta/authorization/batch/` return for invalid requests, in the API specification and the OpenAPI document (`/openapi.json`): `422 Unprocessable Entity` when the body does not match the request model or a field violates its constraints, `415 Unsupported Media Type` when the `Content-Type` is missing or not JSON, `413 Payload Too Large` when the body is larger than 2 MB, and `400 Bad Request` when the body is not valid JSON or cannot be evaluated. The service already returned these statuses; the specification listed `400 Bad Request` for every invalid request.
- Read the policy and metadata files in config-file mode only at startup. A change to either file now applies only after the service restarts. With Helm, `helm upgrade` with changed `database.init.policies` or `database.init.services` values still rolls the pods through the `checksum/config-files` annotation, while an edit of the ConfigMap outside Helm, such as with `kubectl edit`, requires `kubectl rollout restart`; with Docker or a local run, restart the service after editing the files. Previously the service reloaded a file on access when its modification time moved forward, and kept serving cached decisions and metadata from the previous file until the cache TTLs expired.
- Reject authorization and diagnostics requests whose resource `type` is not a Cedar entity type name with `422` on the REST API and `INVALID_ARGUMENT` on the gRPC API. A type must match `^[A-Za-z_][A-Za-z0-9_]*(::[A-Za-z_][A-Za-z0-9_]*)*$`, and no `::`-separated part may be a Cedar reserved word such as `if` or `true`. Previously such types, for example `my-type` or `a.b`, passed validation, and the result depended on the stored policies: `deny` when no policy applied, otherwise an error for a single request and `deny` for the action in a batch. **Compatibility:** callers that send such types now get an error instead of a decision. The metadata API rejects such resource types, and a startup metadata file that contains one now stops startup; rename any in `database.init.services` or the configuration file that are not Cedar entity type names before upgrading.
- Reject authorization and diagnostics requests whose action `service` contains `:` with `422` on the REST API and `INVALID_ARGUMENT` on the gRPC API; the pattern is now `^[a-zA-Z0-9_./-]+$`. Previously `{"service": "a:b", "name": "c"}` and `{"service": "a", "name": "b:c"}` both became `Action::"a:b:c"`, so they matched the same policies and shared one decision key in a batch response. The action `name` may still contain `:`, as in `permissions:meta:read`. The `service` in authorization responses follows the same pattern. **Compatibility:** callers that send a service containing `:` now get an error instead of a decision. The metadata API rejects such service names, and a startup metadata file that contains one now stops startup; rename any in `database.init.services` or the configuration file that contain `:` before upgrading.
- Reject service, action, resource type, and `parent_type` names in the metadata write endpoints with `422` unless authorization requests accept them: service names consist of letters, digits, `_`, `.`, `/`, and `-`; action names may also contain `:`; and resource and parent types are Cedar entity type names, such as `object` or `Ns::Type`. Previously such names, for example the service `a:b` or the type `my-type`, were stored, but no authorization request could refer to them.
- Set the probe timing values in the `livenessProbe` and `readinessProbe` Helm values explicitly to the Kubernetes defaults (`timeoutSeconds: 1`, `periodSeconds: 10`, `failureThreshold: 3`), so they are visible and can be tuned. The probes behave as before.
- Document the maximum stored length of each policy scope in PostgreSQL mode: 255 characters for the principal, group, action (`<service>:<name>` together), and `created_by`, and 4 096 characters for the resource and resource prefix. A policy whose action has a service and name of up to 255 characters each, as the API accepts, is rejected with `400 Bad Request` when the combined action is longer than 255 characters.
- Deprecate the batch-level `evaluation_priority` of `POST /v1beta/diagnostics/authorize/batch/` results. Its value is unchanged: the priority of the batch entry's last action, or `forbid` when the entry has no actions. Read the per-action `evaluation_priority` instead.
- Document that the `resource` of a diagnostics batch result is the canonical resource, remapped by the URL remapper and with the id URL-encoded, not the resource as submitted.
- Return `AuthError::NetworkError` from `permission_auth::fetch_userinfo` when the identity provider is unreachable, answers `429` or `5xx`, or returns a `userinfo` response that cannot be read. Previously it returned `AuthError::InternalError` for an unreachable identity provider or an unreadable response, and `AuthError::Unauthorized` for `429` and `5xx`.
- Return `AuthError::NetworkError` from `permission_auth::verify_user_token` in `opaque` and `jwtuserinfo` modes, without caching the token as invalid, when `userinfo` is unreachable, answers `429` or `5xx`, or returns a response that cannot be read. Library callers should answer it with a retryable status such as `503`, not `401`. Previously a `userinfo` `429` or `5xx` returned `AuthError::Unauthorized`, and cached the token as invalid in `opaque` mode, and an unreachable identity provider returned `AuthError::InternalError`. Also in `verify_user_token`: a `userinfo` `401` now caches the token as invalid in `jwtuserinfo` mode too, other `4xx` answers no longer cache it in `opaque` mode, and in `jwtuserinfo` mode a JWT without a principal id takes it from `userinfo` instead of being rejected.
- State in the REST API specification that an implementation may limit the request body size and must answer `413 Payload Too Large` when a body exceeds the limit, instead of naming this service's 2 MB limit, and describe the resource `type` grammar in the REST and gRPC API specifications without referring to Cedar. The grammar and the service's behavior are unchanged.
- Check every service, `idClaim`, action, resource type, and `parentType` in the startup metadata file (the `database.init.services` Helm value, in Postgres and config-file mode) against the rules of the metadata write endpoints. A name those endpoints reject with `422`, such as the service `a:b` or the resource type `my-type`, now stops startup with an error naming the service and the entry. Previously such names were loaded although no authorization request could refer to them. A `parentType` that breaks the rules also stops startup, even when requests for its resource type worked before, because folder ancestors were built only for URL-shaped ids. Fix or remove such entries before upgrading.

### Fixed

- Evaluate `and` and `or` batch authorization requests in request order. Previously batches were evaluated grouped by principal in alphabetical order of the principal id, so a later batch could stop the evaluation and earlier batches were returned as `skip`. The `summary` decision is unchanged.
- Fix batch authorization requests evaluating a batch with the `info` of an earlier batch that has the same `sub`. A batch that repeated the caller's `sub` with its own `info` was evaluated with the caller's token claims, and a batch without a `principal` could be evaluated with the claims of another batch, and denied as a check of another principal. Each batch now uses the claims it sends, as the same request sent on its own does.
- Fix `or` batch authorization requests for another principal returning and caching `deny` for actions that their policies allow. When a cached `allow` was denied by the caller's `permissions:view` check, for example a view grant limited to some actions, the remaining actions of the same service were evaluated without their policies, and the resulting `deny` was cached for the target principal.
- Report the evaluated decision for an action listed more than once in a batch of `POST /v1beta/authorization/batch/` and `CheckPermissionBatch`. Previously, with `condition` set to `and` or `or`, a copy listed after the action that stopped the evaluation replaced the decision with `skip`, so the deciding `deny` or `allow` was missing while `summary` reported it. The API specification now allows repeated actions in a batch instead of requiring the request to be rejected.
- Describe REST error response bodies as plain-text messages (`text/plain`) in the REST API specification, the service documentation, and the OpenAPI document (`/openapi.json`). They were documented as JSON strings and advertised as `application/json`, but the service has always sent unquoted plain text. Responses are unchanged; clients must not parse error bodies as JSON.
- Correct the service metadata documentation: the request bodies of the metadata `PUT` endpoints must include `service`, and `type` for resource types, whose values are then replaced with the ones from the URL path. The documented examples omitted these fields and were rejected with `422`.
- Correct the service metadata documentation: `GET /v1beta/services/{service}/` and `GET /v1beta/services/{service}/resource-types/{type}/` return `200` with the default record used at authorization time for a service or resource type that is not registered. The documentation said they return `404`.
- Fix policies scoped to a namespaced resource type, such as `resource == Ns::T::"x"`. The policy API returned them with type `Ns` and a wrong id, the `resource` filter of `GET /v1beta/policies/` did not find them, and deleting such a policy checked `permissions:edit` against the wrong resource and left cached decisions for the resource in place until the evaluation cache expired.
- Fix `PUT /v1beta/services/{service}/actions/` deleting all actions of the service when the new list could not be stored, for example because it named the same action twice; the request failed with `500` and the previous actions were lost. A failed replace now keeps the previous actions, and deleting a service's metadata removes its record, actions, and resource types together or not at all. Concurrent `PUT /v1beta/services/{service}/actions/`, `PUT /v1beta/services/{service}/resource-types/`, and `DELETE /v1beta/services/{service}/` requests now run one after another; previously two of them for the same service could fail with `500` or `409`, or store a merged list that neither request sent.
- Reject an action or resource type listed more than once in `PUT /v1beta/services/{service}/actions/` and `PUT /v1beta/services/{service}/resource-types/` with `422`. Previously the actions request failed with `500` and the resource types request with a misleading `409`.
- Accept service, action, resource type, and `parentType` names and `idClaim` values of up to 255 characters in the PostgreSQL backend, matching the API limits. Previously names longer than 100 characters and `idClaim` values longer than 20 characters failed with `500`, and such a value in `database.init.metadata_file` stopped the startup with an unclear error. Metadata tables created by earlier releases are widened on startup. During a rolling upgrade from 0.0.54 or earlier, replicas still running the old release fail metadata lookups that are not in their metadata cache with `cached plan must not change result type` (`500` on the REST API, `INTERNAL` on the gRPC API) from the moment the first new replica starts until they are replaced; upgrade in a low-traffic window. The metadata write endpoints now reject longer values with `422`, and a longer seeded value stops the startup with an error naming the service and the field.
- Fix `autoscaling.enabled: true` in the Helm chart removing `replicas` from the Deployment without creating an autoscaler, which left the Deployment at one replica. The value now renders a HorizontalPodAutoscaler.
- Fix replicas that start at the same time against the same PostgreSQL database failing to start because each rejected the system policies the other had just loaded. Replicas now load `database.init.policies` one after another. A replica that cannot load them logs `Failed to assign system policies` and exits with status `1`.
- Stop the service with a non-zero exit code when its REST or gRPC server fails, for example because the port is already in use, so Kubernetes restarts the container. Previously the other server kept running; a failed gRPC server went unnoticed because the probes check only the REST port.
- Fix `GET /v1beta/policies/{id}` and `DELETE /v1beta/policies/{id}` reporting a database failure while reading the policy as `404 Not Found` and `204 No Content`. They now return `500 Internal Server Error`, and the delete removes nothing.
- Fix `DELETE /v1beta/policies/{id}` returning `204 No Content` in config-file mode for an identifier that does not exist. Every delete now returns `501 Not Implemented` in config-file mode, as documented.
- Fix `PUT /v1beta/policies/` and `PUT /v1beta/policies/batch/` returning `500 Internal Server Error` in PostgreSQL mode when a principal, group, action, or resource in the policy head is longer than the database can store. They now return `400 Bad Request` with a message that names the field and its limit, prefixed with `batches.<index>:` in batch requests.
- Fix the policy listing documentation showing a numeric `page_count` in its example. The field is always `null`; a page is the last one when its `page_size` is less than the requested `limit`.
- Fix the Helm smoke test removing at most ten of the stale smoke-test policies left by an earlier run. It now pages through all of them.
- Fix the `action=<service>:*` filter of `GET /v1beta/policies/` treating `_`, `%`, and `\` in the service as pattern characters in PostgreSQL mode, so that `my_svc:*` also returned the policies of a service such as `myXsvc`. The service is now compared literally, as in config-file mode. The `*` suffix of the `action` and `resource` filters is now documented.
- Fix PostgreSQL mode failing requests that read a policy stored before version 0.0.51. Authorization requests that selected such a policy and `GET /v1beta/policies/` listings that included it failed with `500 Internal Server Error` (gRPC `INTERNAL`), so a single global policy from such a release made every authorization request fail. `GET /v1beta/policies/{id}` returned `404 Not Found` for it, and `DELETE /v1beta/policies/{id}` returned `204 No Content` without deleting it. The service now computes the missing canonical hash from the stored policy text when it reads such a policy; existing rows are not migrated. Submitting the text of such a policy again still creates a second policy instead of updating it; to make it updatable, submit its text again with the same `order` and delete the old policy.
- Log each action's own `evaluation_priority` in the access-log `detail` of `POST /v1beta/diagnostics/authorize/batch/`. Previously every action of a batch entry was logged with the priority of the entry's last action.
- Return the hierarchy policies that authorization evaluates from `GET /v1beta/policies/?scope=inherited` when the `action` filter names a service. The parent type is now resolved from the resource type registered under that service, falling back to the resource's own type, as authorization does. Previously it was always resolved from the registration in the service that owns the type, so for an action of another service, such as `tags:get` on a storage `object`, the listing returned `resource in Folder::"..."` policies that authorization never evaluates for that action and missed the `resource in object::"..."` policies it does. Listings without an `action` filter or with `action=NULL` are unchanged.
- Answer a request with `503 Service Unavailable` on the REST API and `UNAVAILABLE` on the gRPC API when the identity provider cannot verify its token: the identity provider is unreachable or times out, `userinfo` answers `429` or `5xx` or returns a response that cannot be read, or the JWKS cannot be fetched. Previously such requests were answered with `401`, and in `opaque` mode a token that `userinfo` answered with `429` or `5xx` stayed rejected for `config.invalidTokenCacheTtl` (default `60s`) after the identity provider recovered.
- Stop caching a token as invalid in `opaque` mode when `userinfo` answers with a `4xx` status other than `401`, `403`, and `429`, or with a redirect that is not followed. The request is still answered with `401`, but the token is verified again on the next request. In `jwtuserinfo` mode, a token that `userinfo` answers with `401` is now cached as invalid, as in `opaque` mode.
- Take the principal id from `userinfo` in `jwtuserinfo` mode when the JWT carries neither `openId.principalIdClaim` nor `sub` with a non-empty value, as documented. Previously such a token was rejected with `401` before `userinfo` was called.
- Stop PostgreSQL mode from panicking in the storage task on every read of a policy whose text is `NULL`, which only direct SQL can store. These requests still fail with `500 Internal Server Error` (gRPC `INTERNAL`); authorization errors and the service log now name the policy id instead of a panic message. Remove such a policy with SQL.
- Fix the URL remapper rewriting principal, group, and action ids in policy text in PostgreSQL mode. A policy pinned to a principal or group whose id starts with a source prefix was stored with the target prefix and never matched the caller, because requests remap only their resource: a `permit` did not allow, and a `forbid` did not deny. Only resource entities are remapped now, in policy text and in requests, so a request resource whose type is `Principal`, `Group`, or `Action` is not remapped either. Policies from `database.init.policies` are fixed at the next startup; policies created through the API keep their stored text, see *Deployment → URL remapper → Upgrading from Versions Before 0.0.55* for how to find and replace them.

### Security

- Make whole numbers in principal `info` and resource `data` available to policies on the gRPC API, and on the REST API when written in any notation, such as `54.0` or `1e2`. Previously the gRPC API dropped every such number, so a `forbid` that compared it, such as `resource.metadata.size > 1073741824`, did not apply and the request was allowed while the REST API denied it.
- Fix the PostgreSQL backend ignoring a service's `principal.idClaim` when a request names a resource type that is not registered for a service that has other resource types registered. Such requests used `openId.principalIdClaim` instead, so policies for the service's principal id did not apply: a principal-pinned `permit` stopped allowing the request, and a principal-pinned `forbid` stopped denying it when another policy permitted it. The config-file backend was not affected.
- Fix batch authorization requests evaluating a batch against the policies loaded for another batch whose principal resolved to the same principal id, for example a batch without a principal and a batch with the caller's email as `sub` for a service whose `idClaim` is `email`. Policies scoped to the second batch's actions, resources, or groups were not applied, so a `forbid` could be skipped and the request allowed. The wrong decision was also cached and returned to later single requests for the same principal.
- Require `permissions:view` for every authorization request whose `principal` resolves to a different id than the caller. Previously, when a service's `idClaim` differed from `openId.principalIdClaim`, a caller could send their own `openId.principalIdClaim` value as `principal.sub` and be evaluated as the principal holding that id under the service's `idClaim` without `permissions:view`. To check the caller's own permissions, omit `principal`; the service then evaluates the caller with their verified token claims and does not require `permissions:view`.
- Stop caching an authorization decision when a policy write, a metadata write, or a change event from another replica invalidated the evaluation cache while the decision was being computed. Previously such a decision could be computed from the old policies and stay cached after the change until `config.evaluationCacheTtl` expired, so a removed `permit` could keep allowing requests.
- Apply resource-type changes to folder-scoped `permissions:edit` and `permissions:view` grants immediately on every replica. Previously deleting a service kept its resource types' parent types cached for these checks, and other replicas kept them after any resource-type change, for up to the metadata cache TTL (`1h` by default), so such a grant could still allow or still deny changing policies for those resources.
- Fix service and resource-type metadata changes, such as `principal.idClaim`, `evaluationPriority`, or `parentType`, occasionally not applying until the metadata cache TTL (`1h` by default) or the evaluation cache TTL (`15min` by default) expired. An authorization request that ran concurrently with the change could cache the old metadata, or a decision computed from it, after the change had cleared the caches.
- Apply the URL remapper (`config.urlRemapper`) to policies loaded from the policy file in config-file mode. Previously these policies kept their source URLs while requests were remapped, so a policy written with a source URL never matched: a `permit` stopped allowing the request, and a `forbid` stopped denying it when a broader `permit` applied.
- Fix `resource is <T> in <Type>::"<url>"` policies never matching resources nested under the URL. Such a `forbid` did not apply, so a broader `permit` allowed the request. The folder URL is now normalized and scoped like in `resource in <Type>::"<url>"`, so a folder-scoped `permissions:edit` grant now also covers these policies. Ids that are not URLs are kept as before. A URL always denotes a folder, so a policy whose URL names a single resource no longer applies to that resource itself; rewrite such policies with `resource == <Type>::"<url>"`. In PostgreSQL mode, delete and re-create such policies that were created before the upgrade; policies from the configuration file and `database.init` need no other action.
- Fail rendering of the Helm chart in Postgres mode when more than one replica can run, that is, `replicaCount` above `1`, or `autoscaling.maxReplicas` above `1` with autoscaling enabled, unless both `notifications.publisher.enabled` and `notifications.consumer.enabled` are `true`. A replica learns about policy and metadata writes handled by other replicas only from the change events they publish, so without both switches it kept serving cached decisions, including revoked `permit`s, until `config.evaluationCacheTtl` expired. Config-file mode is not affected. **Compatibility:** a release that runs more than one replica in Postgres mode without both switches fails to upgrade; enable publishing and consuming change events, or set `replicaCount` to `1`.
- Fix a policy created through the policy management API staying editable after the same policy is added to `database.init.policies`. On startup the PostgreSQL backend now turns it into a system policy, logs a `warn` message with its `policy_id`, and refuses to change or delete it through the API. It is deleted on the first startup whose `database.init.policies` no longer contains it. Previously it showed `created_by` `SYSTEM` but could still be changed or deleted by any caller allowed to edit its order.
- Fix removing the last initial policy from `database.init.policies` in the Helm chart leaving it in force. With an empty list the chart rendered no policy file, so PostgreSQL mode skipped the replacement and the previously seeded system policies, including `permit` grants, stayed active and could not be changed through the API. In postgres mode the chart now always renders the policy file, with `policies: []` for an empty list, so the next rollout removes them.
- Fix a starting replica briefly removing all system policies while it reloaded `database.init.policies`, so other replicas evaluated requests without them, for example without a `forbid` guard, and could cache those decisions. The PostgreSQL backend now replaces the system policies in one transaction, and other replicas keep seeing the previous complete set until it commits. Replicas that start together take turns, and policy writes through the API wait while a replica replaces the system policies.
- Store the normalized policy text on `PUT /v1beta/policies/` when the `POLICY_VALIDATION` environment variable is `false`, as the batch endpoint and the default configuration already do. Previously the single-policy endpoint stored the text as submitted, so a policy with a `resource in` folder id without a trailing `/`, or with a resource id that needs URL encoding, such as one containing a space, never matched: a `forbid` on `https://example.com/secret` did not deny `https://example.com/secret/plan.usd`. The same text sent through `PUT /v1beta/policies/batch/` also created a second policy instead of updating the first. Deployments that ran with validation off may still hold such policies: list the policies and look for a `resource in` folder id without a trailing `/`, or a resource id in the policy text that differs from the `resource` or `resource_prefix` field. Re-submit each one with `PUT /v1beta/policies/`, which stores a normalized copy, then delete the original with `DELETE /v1beta/policies/{id}`.

## [0.0.54]

### Added

- Add `serviceIdentity.accessTokenFile.path` to the conformance-test Helm chart.
- Add a references page to the API documentation.
- Add the `openId.requiredJwtClaims` Helm value (`JWT_REQUIRED_CLAIMS`) for requiring token claims to satisfy rules beyond `aud` and `iss`, with the `equals`, `notEquals`, `in`, `notIn`, `contains`, `containsAny`, `containsAll`, and `exists` operators — for example, to accept only tokens issued to approved client applications. Tokens that fail a rule are rejected with `401` and recorded in the invalid-token cache.
- Add the `openId.allowedJwtAudience` Helm value, the only source of accepted `aud` values (`JWT_AUDIENCE`). It defaults to `[]` and must be set when `openId.enabled` is true and `openId.tokenVerificationType` is `jwt` or `jwtuserinfo`; otherwise the service does not start.
- Add `context.order` to the `permissions:edit` check, so a policy such as `forbid(principal, action == Action::"permissions:edit", resource) when { context.order < 100 } unless { principal in Group::"permission-admins" };` reserves low orders for administrators. Creating a policy checks its requested (or default) order, updating a policy checks both its stored and its new order, and deleting a policy checks its stored order.
- Add the `created_by` query filter to `GET /v1beta/policies/`. It matches the exact principal id in the policy's `created_by` field, `NULL` matches policies with an empty `created_by`, and values longer than 255 characters return `422`. In Postgres mode, the first startup after the upgrade builds a new index on the `policies` table; reads, including authorization, continue during the build, while policy writes wait until it finishes.
- Add cookie-based authentication for REST and gRPC clients that cannot send the `Authorization` header, through the `openId.cookies.enabled` (`ENABLE_ACCESS_TOKEN_COOKIES`, default `false`) and `openId.cookies.names` (`ACCESS_TOKEN_COOKIES`) Helm values. When the request has no `Authorization` header, the token is read from the first listed cookie that has a value and is verified like a bearer token. An invalid `Authorization` header is still rejected without falling back to cookies.
- Add cookie-based authentication for REST and gRPC clients that cannot send the `Authorization` header, through the `openId.cookies.enabled` (`ENABLE_ACCESS_TOKEN_COOKIES`, default `false`) and `openId.cookies.names` (`ACCESS_TOKEN_COOKIES`, default `["access-token"]`) Helm values. When the request has no `Authorization` header, the token is read from the first listed cookie that has a value and is verified like a bearer token. An invalid `Authorization` header is still rejected without falling back to cookies.
- Add API access logs for REST and gRPC service access. One structured access record (or several when an endpoint unwinds a batch) is emitted per call with the operation, selected request parameters, and the response status and outcome. Requests rejected before a handler runs — authentication and authorization failures, unknown routes and methods, and malformed payloads — are also logged as call-level records (with the raw requested operation and no request parameters) so invalid access is auditable; infrastructure and discovery endpoints (health checks, schema/discovery document and UI, and gRPC health, reflection, and capability discovery) are never logged. Disabled by default; enable with `observability.logging.access.enabled` / `ACCESS_LOG_ENABLED` and configure `observability.logging.access.headers`.

### Changed

- Build from source and build all three images without NVIDIA-internal access: `axum-observability` and `otel-tools` are vendored under `vendor/` as path dependencies (now at 0.14.0, previously 0.12.0 from an internal registry), the Dockerfiles take this directory as the build context and no longer copy `.cargo/config.toml`, and the runtime base is `nvcr.io/nvidia/distroless/cc:v4.1.4`.
- Build the smoke-test and conformance-test images from the locked dependency set on distroless `cc:v4.1.4` and ship `ATTRIBUTIONS.md` in both images.
- Build the smoke-test and conformance-test images from the locked dependency set on distroless `cc:v4.1.5` and ship `ATTRIBUTIONS.md` in both images.
- Update the runtime base image to `nvcr.io/nvidia/distroless/cc:v4.1.6`
- Default the conformance-test chart's `conformanceTest.restUrl` and `conformanceTest.grpcUrl` to the in-cluster `permission-service` Service and set CPU and memory requests and limits for the conformance-test container.
- Mount the access-token exchange volume at the directory of `serviceIdentity.accessTokenFile.path` instead of a fixed path.
- Merge `smokeTest.podLabels` with the shared `podLabels` instead of replacing them.
- Regenerate `ATTRIBUTIONS.md` from the current production dependency set, adding the notices of third-party code embedded in dependencies (for example musl in `tracing-subscriber`, OpenSSL and BoringSSL in `ring`, and Swagger UI in `utoipa-swagger-ui`) and a `Protocol Buffers` section for the well-known types the gRPC reflection descriptors embed.
- Raise the minimum supported Rust version of the workspace crates, including the published `permission-core` and `permission-auth`, from 1.84 to 1.88.
- Return `409 Conflict` from `PUT /v1beta/policies/`, `PUT /v1beta/policies/batch/`, and `DELETE /v1beta/policies/{id}` when the policy changed between the `permissions:edit` check and the write. Nothing is written, and the request can be retried.
- Validate the policy in `PUT /v1beta/policies/` before the `permissions:edit` check, so an invalid policy returns `400` instead of `403` when the caller is also denied.
- Rename the access-log `operation` field to `endpoint` and reuse `operation` for a name of the request type that is the same across REST, gRPC, and API versions, for example `authorization` for both `POST /v1beta/authorization/` and `CheckPermission`. `operation` is omitted for requests that match no endpoint, such as unknown routes, methods, and gRPC methods, and their `endpoint` is the raw requested path; previously a method a route does not support was logged with the route template. `endpoint` is also a reserved key in `observability.logging.access.headers`. Update log pipelines that read `operation` to read `endpoint` instead.
- Give every policy, service metadata, and identity-provider key endpoint in the served OpenAPI document (`/openapi.json`) an `operationId` equal to its access-log operation name, for example `list_policies` for `GET /v1beta/policies/` (previously `get_policies_paginated_api`). Clients generated from the served document get the new method names.

### Removed

- Remove the top-level `tags` list from the OpenAPI document (`/openapi.json`). Its only entry was an internal tracking ID with a link to an internal page.
- Remove the unused `autoscaling.minReplicas`, `autoscaling.maxReplicas`, and `autoscaling.targetCPUUtilizationPercentage` Helm values.
- Remove the chart-created Postgres credentials Secret and the `database.postgres.password`, `secret.create`, and `secret.name` Helm values. Create the Secret before deploying, with the `POSTGRES_PASSWORD` and `POSTGRES_USER` keys, and reference it with the new `database.postgres.secretRef.name` value (default `permission-service-secret`).
- Remove the `openId.clientRegistrations` and `openId.additionalJwtAudience` Helm values, including the placeholder `some_client_id` audience. Move every accepted audience to `openId.allowedJwtAudience`.

### Fixed

- Fix the name of the chart-created Postgres credentials Secret so the Deployment mounts it when `secret.create` is enabled.
- Apply the conformance-test chart's `podAnnotations` to the pod instead of the Job.
- Correct the service documentation to match the service's actual behavior: policy evaluation order and caching, rejected-token caching and unauthenticated endpoints, policy scopes and validation, log levels, notification troubleshooting, and gRPC access-log encoding. Settings are now named by their Helm values.
- Start the service with `opaque` token verification (`AUTH_TYPE=opaque`) without `JWT_AUDIENCE`. Opaque tokens are verified through the identity provider's `userinfo` endpoint and have no `aud` check, so an audience is now required only for `jwt` and `jwtuserinfo`.
- Accept `jwtuserinfo` for `openId.tokenVerificationType` (`AUTH_TYPE`). The service rejected the documented value at startup and accepted only `jwt-with-user-info`, which remains supported as an alias.
- Accept whole numbers in the request `context` written in any notation, such as `54.0` or `1e2`, on both APIs. Previously the REST API rejected whole numbers written with a fraction or exponent, and the gRPC API rejected every number.
- Remove the decimal geolocation coordinates from the REST API request example and document the numbers supported in the request `context`: whole numbers within the signed 64-bit range. Other numbers are rejected with `400 Bad Request` or `INVALID_ARGUMENT` on the single-check endpoints, and deny each affected action on the batch endpoints.
- Remove an extra delay of about 40 ms from REST and gRPC responses. The service now disables Nagle's algorithm (`TCP_NODELAY`) on accepted connections, so responses are no longer held back waiting for the client to acknowledge earlier packets.

### Security

- Run the conformance-test container as non-root with the `RuntimeDefault` seccomp profile, a read-only root filesystem, no privilege escalation, and all capabilities dropped.
- Reject JWTs that omit the `aud` claim or carry one that is neither a string nor a list of strings, and, when `openId.allowedJwtIssuers` is set, JWTs that omit `iss`. Also reject JWTs whose `nbf` (not-before) time is still in the future beyond `config.jwtLeeway`. Previously such tokens bypassed the audience and issuer allow-lists. Identity providers that issue tokens without `aud` must be configured to include it, otherwise callers receive `401`.
- Resolve `.` and `..` path segments, including percent-encoded forms such as `%2e%2e`, before applying `config.urlRemapper` rewrite rules. Previously an id such as `omniverse://host/NVIDIA/../Projects/scene.usd` was rewritten by the rule for `omniverse://host/NVIDIA/` and evaluated against another location's policies.
- Update dependencies with published security advisories: `h2` 0.4.19, `tokio-postgres` 0.7.18 (`postgres-protocol` 0.6.12), `time` 0.3.55, `ring` 0.17.14, `crossbeam-channel` 0.5.17, `crossbeam-epoch` 0.9.21, `rand` 0.9.5, `event-listener` 5.4.2, and `anyhow` 1.0.104.
- Replace the archived and unsound `serde_yml` YAML parser with `serde_norway` for reading policy, metadata, and URL remapper configuration files.
- Enforce config-file policies on folder URLs written without a trailing `/`, such as `resource in Folder::"https://main/secret"`, the same way as on the `/` form. Previously, a `forbid` written this way did not apply to items in that folder, so a broader `permit` allowed them. Config-file policies are now evaluated, and returned by the policy and diagnostics endpoints, in the same normalized form as in Postgres mode.
- Reject NaN and infinite numbers in the gRPC request `context`, principal `info`, and resource `data` with `INVALID_ARGUMENT`. Previously they were replaced with `0`, which could change the value a policy compared against.
- Reject a policy `order` below `0`. `PUT /v1beta/policies/` and `PUT /v1beta/policies/batch/` return `422` for a negative `order`, including when updating an existing policy, and the service does not start when `config.defaultPolicyOrder` or an entry in `database.init.policies` or the config-file policy file is negative. Previously a caller could store a policy with a negative order, which was evaluated ahead of the initial and default-order policies in group `0`. Policies already stored with a negative order are not changed.

## [0.0.53]

### Added

- Add CapabilitiesService for discovery to find permission API dynamically

### Changed

- Resolve meta-permission hierarchy via globally-unique resource types
- Reduce metric time-series cardinality: `authorization.request.allowed` / `authorization.request.denied` are now attributed only by the bounded `service` (plus `deny_reason` on denials) instead of per-request `principal`, `action`, and `resource`; the REST request metrics drop the unbounded `principal` attribute.

### Removed

- Remove the custom `http.server.request.duration` (ms) histogram; HTTP request latency is now provided solely by the `axum-observability` layer's `http.server.request.duration` (seconds), eliminating a duplicate metric with a conflicting unit.

## [0.0.52]

### Added

- Publish an `omni.permissions.meta.changed` notification whenever service metadata (a service, its actions, or its resource types) is changed or removed through the `/v1beta/services/` endpoints.
- Add headless Service for client-side gRPC load balancing.
- Add metrics for database connections, latency and errors.
- Add observability metrics for cache hit/miss counters, policy CRUD outcomes, categorized deny reasons, build info, in-flight HTTP and gRPC concurrency, policy evaluation depth and fetch size, and notification publish and consume outcomes.
- Allow to set ACCESS_TOKEN_FILE_PATH from Helm values.
- Add `observability.metrics.enabled` and `observability.tracing.enabled` Helm toggles.
- Add order filter to GET /policies API.
- Add *POST* `/v1beta/diagnostics/authorize/batch/` endpoint for batched policy listing diagnostics.
- Add Postgres token-file auth with connection pool rotation.
- Add resource hierarchy scopes for policies (`resource in <Type>::"<url>/"`).
- Reject deletion of system policies via API.
- Support cross-replica cache invalidation via change events.
- Register `event-consumer-service:inspect-and-replay-all-dlq` in the default metadata seed.
- Add PolicySet cache to avoid reparsing Cedar policy text
- Add `config.parallelEvaluationThreshold` to control when authorization requests evaluate resources across multiple CPU cores instead of sequentially.

### Changed

- Split the `permissions:meta` meta-permission into `permissions:meta:read` (gating the metadata `GET` endpoints) and `permissions:meta:write` (gating the metadata `PUT`/`DELETE` endpoints). **Breaking:** seed policies granting `permissions:meta` must be updated to grant the two new actions.
- Support resource prefix queries with pattern-ops index range scan.
- Add first-class Cedar Group scopes for policies.
- Make meta-permission checks respect policy order and priority.
- Pass the changed policy as the resource for `permissions:edit` authorization checks.
- Precompute evaluation cache key fingerprint to avoid per-lookup hashing.
- Resolve request principal once per service in batch authorization.
- Move reusable gRPC interceptors into permission-auth crate.
- Split `JWT_AUDIENCE` and `JWT_ISSUERS` on comma delimiter when specifying multiple values.
- Rename HTTP metrics to use the `http.server` prefix. **Breaking:** existing dashboards and alerts referencing the old metric names must be updated.
- Wait for the Postgres credential file at startup before failing.
- Mount the Postgres secret volume only when password-file auth is used.
- Read `POSTGRES_USER` from a Helm value with secret fallback.
- Update the base distroless container to 3.2.10.
- Document resource hierarchy policies and the `parentType` metadata field.
- Log client token validation failures at debug instead of error.
- Move cache-size metrics off the request hot path to observable gauges; hit/miss counters remain in metrics.rs
- Skip resource hierarchy build for non-prefix policy evaluation
- Demote hot-path tracing spans to debug in permission-auth, permission-core, HTTP auth middleware, and authorization
- Index batch policies per resource to prune hierarchy evaluations
- Parallelize authorize_batch Cedar evaluation across resources

## [0.0.51]

### Added

- Implement RED metrics for gRPC.
- Add firewall-style order field to policies for controlling evaluation order.
- Support provisioner sidecar containers for getting service credentials.
- Add *POST* `/diagnostics/authorize` endpoint for debugging policy evaluation.
- Deduplicate Cedar policies added to the database.
- Add batched SQL insert for submitted policies
- Add optional comment field to policies for administrator metadata

### Changed

- Switch structured logging from Bunyan to `tracing-subscriber`'s built-in JSON formatter.

### Removed

- Remove `FMT_SPAN` configuration variable / `observability.logging.fmtSpan` Helm value.

### Fixed

- Restart service pods with Helm when managed secrets change
- Fixed `get_policies` and `get_policies_batched` returning scoped policies when scope is not specified
- Allow single quotes in resource ID validation

### Security

- Add TLS connector for Postgres.
- Resolve principal IDs in target service space before view check.

## [0.0.50]

### Fixed

- Remove commonName from CertManager's Certificate Request.
- Restart service pods with Helm when ConfigMap changes.

## [0.0.49]

### Added

- Added default Event Aggregation Service endpoint.
- Added new Helm values for specifying the service identity (client credentials flow).

### Changed

- Unified timeouts config for HTTPProxy in the Helm chart.

## [0.0.48]

### Fixed

- Fixed an issue where service accounts tokens that did not contain a custom user identifier could not authenticate.

## [0.0.47]

### Added

- Add `openId.principalIdClaim` field for configuring what claim is used as the principal identifier by default.
- Infer scopes for system policies automatically.
- Add `created_by` and `created_at` fields for policies.

### Changed

- Move logging-related Helm values into `observability.logging` section.
- Update *PUT* `/v1beta/policies/` and *PUT* `/v1beta/policies/batch/` APIs to use policy scope inference.

### Fixed

- Fixed an issue where traces were initialized incorrectly.

## [0.0.46]

### Added

- Add ingress support via httpProxy.

### Changed

- Update the base distroless container to 3.2.3.
- Update default image repository to nvcr.io/nvidia/omniverse.

## [0.0.45]

### Fixed

- Add serve annotations for AuthType values in permission-auth crate.

## [0.0.44]

## [0.0.43]

### Added

- Support specifying OpenID configuration URL instead of separate settings for jwks_uri, userinfo_endpoint and
  token_endpoint.

## [0.0.42]

### Added

- Support passing multiple values for JWT audience

## [0.0.41]

### Changed

- Use canonical names for kubernetes services.

### Fixed

- Fixed incorrect invalidation of authorization results for policies with a specified principal.

## [0.0.40]

### Added

- Introduced explicit `ENABLE_NOTIFICATIONS` and `ENABLE_CLIENT_CREDENTIALS` environment variables to control event
  publishing.
- Added `extraVars` Helm value for specifying custom environment variables for the deployment.
- Added `secrets.create` Helm value to specify if Kubernetes secret needs to be created automatically during deployment.

### Changed

- Moved all Tonic-related Helm values into the `grpc` section.
- Moved all Helm values for event publishing into the `notifications` section.

### Fixed

- Fixed an issue where authentication has been required for health endpoints

## [0.0.39]

### Added

- Added API documentation.
- Publish OpenAPI and gRPC specifications on NGC.

## [0.0.38]

### Fixed

- Add system attributes for principal and resources for evaluation.

### Security

- Update base distroless container to v3.1.13.

## [0.0.37]

### Changed

- Update gRPC spec version from v1 to v1beta.
- Update REST API version from v1 to v1beta.
- Update gRPC spec version for Notification Service to v1beta.

## [0.0.36]

### Fixed

- Fixed an issue where multiple HTTP requests could be sent to the IdP to retrieve JWK sets.
- Add additional logs for validating JWTs and retrieving public keys from the IdP.
- Add /v1/idp/keys endpoint to return the currently used public keys.

## [0.0.32]

### Added

- Support searching global policies.

### Changed

- Use clap for parsing environment variables.
- Use percent-encoding for resource IDs specified as URLs.

## [0.0.31]

### Added

- Publish events about policy updates.
- Add `service` and `action` fields into AuthorizationResponse in REST.
- Add POSTGRES_PORT env var for specifying the port for connecting to Postgres.

## [0.0.30]

### Fixed

- Wrap `auth.systemPoliciesJson` helm value into single quotes.

## [0.0.29]

### Added

- Add authorization for GET /v1/policies/ and GET /v1/policies/:id.

### Changed

- Restructure how system policies are configured and stored in the database.
- Allow to use wildcards for actions in the policy search.
- Use strict policy search for GET /v1/policies.

### Fixed

- Fixed incorrect system policy deletion after restart.

## [0.0.28]

### Added

- Add request attribute for authorization traces.

### Changed

- Update grafana dashboard.
- Update service dependencies.

### Fixed

- Fixed incorrect name for evaluation cache size metric.

## [0.0.27]

### Added

- Add caching for policy evaluation.

### Removed

- Remove page_count for /v1/policies endpoint.

## [0.0.26]

### Changed

- Update metadata API to allow registering actions and querying known services and resource types.

### Removed

- Remove policies_principal_idx index.

## [0.0.25]

## [0.0.24]

### Added

- Include additional HTTP methods to CORS headers.

### Changed

- Include `page_count` for GET /v1/policies/.
- Include CORS headers for debug builds.
- Return Cache-Control headers from the Permission Service.

### Removed

- Remove system policies from paginated responses.

### Fixed

- Fixed an issue where reason was not returned for ResourceActionDecision in gRPC.

## [0.0.23]

### Changed

- Update the rust-builder tag.

### Fixed

- Don't throw an error if the token doesn't have a custom ID claim.

## [0.0.22]

### Added

- Add query parameters for filtering results from GET /v1/policies/.

### Changed

- Use a dedicated runtime for Postgres transactions.
- Simplify Cedar entities parsing.
- Update grafana dashboard with new Requests per user visualization.

## [0.0.21]

### Added

- Add in-memory cache for metadata.
- grpc: adding opentelemetry tracing interceptor.
- Add more instrumentation for Cedar policy evaluation.
- Add principal for request metrics.

## [0.0.20]

### Fixed

- Fixed an issue where HTTP health endpoint required authentication.

## [0.0.19]

### Added

- Publish OpenAPI Specification to readme.com.
- Generate openapi.json.
- Upload proto files to the buf registry.

### Fixed

- Fixed a bug where /meta/principals raised HTTP500 if more than one resource meta was added for the same service.

## [0.0.18]

### Added

- Add distributed traces.
- Use TraceContextPropagator for distributed traces.

### Changed

- Enable auto token cache expiration.
- Include grafana dashboard to the helm chart.

### Removed

- Revert "Add axum-tracing-opentelemetry for distributed traces".

## [0.0.17]

### Fixed

- Fixed incorrect default value for ENABLE_DENY_REASON in the Helm deployment.yaml.

## [0.0.16]

### Added

- Add gRPC implementation.

### Changed

- Add TRACE_SAMPLING_RATIO for sampling traces.

### Removed

- Remove buf generate command from crate:publish:artifactory job.
- Removes auth plugin files and references.

## [0.0.15]

### Added

- Specify `service.instance.id` resource attribute for traces and metrics.

### Removed

- Remove hardcoded value for worker_threads.

### Fixed

- Cargo publish fix.

## [0.0.14]

### Added

- Add caching for invalid tokens.
- Add instrumentation for mutex lock in get_cached_principal.

### Changed

- Use a lock-free cache for auth tokens.
- Rename `text` field in `PolicyResponse` to `policy` to be consistent with POST requests.

## [0.0.13]

### Removed

- Remove tokens from permission-auth traces.

### Fixed

- Fix POSTGRES_CONNECTIONS env var not being utilized.

## [0.0.12]

### Changed

- Make AuthPrincipal and token cache private for permission-auth crate.
- Isolates permission-auth crate and publishes to Artifactory.

### Fixed

- Fixed a bug where tokens were cached without expiration.
- Fixed the middleware order to capture http errors from the auth middleware.

## [0.0.11]

### Added

- Add USERINFO_URI to README.md.

### Changed

- Updates auth error codes to ensure 401 for standard error cases.

### Fixed

- Fix copying build artifacts to the final Docker layer.

## [0.0.10]

### Added

- Add AUTH_TYPE env var to the Helm chart.
- Use Buf to manage protobuf imports.

### Changed

- Introduce SERVICE_NAME and SERVICE_SCOPE environment variables for observability.
- Introduce ENABLE_DENY_REASON env var to toggle returning the "reason" field for denied requests.

### Fixed

- Fixed a bug where /v1/authorization/batch/ could not find any policies if resource is not specified.

## [0.0.9]

### Added

- Implement ext_authz plugin for Envoy using permission-auth crate for verifying user tokens.

### Changed

- Change the private registry to omniverse/sevan-cesspool.

### Removed

- Remove hierarchical evaluation in favor of /authorization/batch with conditions.

### Fixed

- quick fix for envoy dockerfile.

## [0.0.8]

### Added

- Add principal meta for customizing what claim should be used as user ID.

## [0.0.7]

### Added

- Add versioning prefix for all API calls.

### Changed

- Restructure http request and initialize service spans.
- Return response body from authorization middleware.

### Fixed

- Fixed displaying secret config information on startup.
- Fixed missing traces for auth middleware.
- Add additional debug logging for JWT verification.
- Fixed an issue where empty env vars didn't return an error.

## [0.0.6]

### Added

- Add new environment variables to Dockerfile.

### Changed

- Document POSTGRES_DBNAME and POSTGRES_CONNECTIONS.
- Use separate endpoints for traces and metrics.

### Removed

- Remove PersistentVolumeClaim from the helm chart.

## [0.0.5]

### Added

- Add deadpool-postgres for Postgres connection pool.
- Add EvaluationPriority to opt out "forbid over permit" rule.
- Add FMT_SPAN env var for logging span events.
- Retrieve all policies for resource hierarchy in one query.
- Implement hierarchical policy evaluation.
- Add endpoints for managing resource metadata.
- Move endpoints to separate modules.
- Add meta permissions for authorization actions.

### Changed

- Replace ADMIN_GROUP env var with DEFAULT_POLICY.
- Use PolicyStorage trait to abstract database operations.
- Fix incorrect volume name in values.yaml.
- Add metadata permissions for actions that update policies.
- Publish containers and Helm charts to omniverse/cesspool.

### Removed

- Remove opentelemetry-stdout.
- Remove POSTGRES_PASSWORD_FILE env from Dockerfile.

### Fixed

- Fixed default env values in Dockerfile.
- fixed example run command.
- Fixing run command example.

## [0.0.4]

### Added

- Support patterns in `resource.id` field.

### Changed

- Fixed traces ignoring EnvFilter.
- Integrate RED metrics.
- Add "summary" field for batch authorization queries.
- Add "Multiple resources for multiple actions" example to Postman collection.
- Include "id" field as an available resource attribute.

## [0.0.3]

### Added

- Add tracing.
- Implement OpenID Connect.
- Add Helm chart.
- Add policy validation for PUT /policies/batch/.

### Changed

- Change /authorization/ method to POST.
- Add /policies/batch/ API for sending multiple policies at once.
- Add POLICY_VALIDATION env var to toggle Cedar policy validation.

## [0.0.2]

### Added

- Add docker:publish job.
- Add docker:build job.
- Add Dockerfile.
- Add GET /authorization/batch/ API.
- Add GET /policies/ API.

### Changed

- Add Swagger UI and OpenAPI spec generation.

### Fixed

- Raise 404 error when policy cannot be found by its ID.

## [0.0.1]

### Added

- Add REST API for policies and authorization.
- Move all crates inside the crates folder.
- Return policy ID from the db.
- Add policy validation.
- Initial commit.

