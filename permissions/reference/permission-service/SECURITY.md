# Security

This file is the entry point for understanding this service's security model. A reviewer (human or agent) who
suspects a security issue should read the model below, then consult the linked design document that covers the
affected area **before** raising a finding — many behaviors are intentional, documented decisions.

## Security model

The permission service is a centralized authorization service: it evaluates preconfigured Cedar policies and
returns allow/deny/skip decisions over equivalent REST and gRPC APIs. It does not manage users, roles, or
resources. Inbound requests are authenticated by verifying bearer tokens against an OpenID identity provider
(JWT signature verification against the IdP JWKS, and/or `userinfo` introspection); authentication can be
disabled for trusted in-cluster deployments (`openId.enabled`). For clients that cannot send the `Authorization`
header, operators can opt in to reading the token from configured cookies (`openId.cookies`); cookie tokens are
verified exactly like bearer tokens and are only consulted when the header is absent. Beyond the `aud` and `iss`
checks, operators can require verified tokens to satisfy additional fail-closed claim rules
(`openId.requiredJwtClaims`), for example to accept only approved client applications. Verified and rejected
tokens are cached as keyed-hash fingerprints rather than plaintext (see the token-caching design document); only
tokens found invalid are negative-cached, and a request the unavailable identity provider cannot verify is
answered with `503` / `UNAVAILABLE` without caching anything. The service authorizes callers for its own management endpoints via meta-permissions.

The primary trust boundary is the authenticated API surface: callers outside the cluster reach the service only
through the optional Contour `HTTPProxy` ingress, while in-cluster peers use the `ClusterIP` Service (REST on
port 3000, gRPC on port 3010). Outbound calls to the Notification Service (event publishing and consumption)
carry the service's own identity, provisioned through `serviceIdentity` (client-credentials flow or a rotating
access-token file). Policies and metadata are persisted in PostgreSQL (or read-only config files read at
startup); database credentials are supplied through a static password file or a rotating token file, optionally
over TLS. Sensitive
data — bearer tokens, database credentials, and client secrets — is held only in Kubernetes Secrets and mounted
files, never rendered into ConfigMaps or logs. The container runs as a non-root user on a distroless base with a
hardened `securityContext` (read-only root filesystem, dropped capabilities, no privilege escalation).

## Security design documents

Each document records the assumptions, scope, trust boundaries, and rationale behind a specific decision. Before
raising a finding in one of these areas, check whether the behavior is an intentional, documented decision.

| Document | Covers |
|----------|--------|
| [security/access-log-delivery.md](security/access-log-delivery.md) | How logs, including the access log, reach stdout: one background writer shared by all logs, a full queue makes loggers wait instead of dropping records, structured access records of one call handed over in events of at most 32 KiB plus one record so queued access records take about 64 MiB when records are small (one oversized record per event, bounded by the request size limits, can exceed that), and every startup failure returned to the caller so the writer gets about one second to write the queued records before exit; records still queued when the process is killed or crashes, or that take longer to write, are lost. |
| [security/access-log-filtering.md](security/access-log-filtering.md) | The access-log operation filter (`observability.logging.access.operations`): selection by the service-resolved operation name only, at most one of the include and exclude lists, unknown names rejected at startup when access logging is enabled, a whole call logged or skipped, and requests without an operation (unknown routes and methods) always logged so probing stays visible. |
| [security/batch-authorization-caching.md](security/batch-authorization-caching.md) | How batch authorization shares principals, fetched policies, and cached decisions between batches: batches are grouped by the full target principal (`sub` and `info`), and each group has its own policy set per service, never reused by another group that resolves to the same principal id; the policy query of a group and service runs only when one of its tuples reaches policy evaluation, at most once, and covers every tuple that can reach it, so a batch that a cached decision ends makes no policy query and the tuples after a cached decision denied by `permissions:view` are still evaluated against their policies. Every batch decision, and the evaluation-cache entry it writes, matches the single-request decision. Copies of one action in a batch share one decision, and `skip` is written only for actions with no decision, so the deciding `allow` or `deny` is never reported as `skip`. |
| [security/config-file-loading.md](security/config-file-loading.md) | When config-file mode reads its policy and metadata files: once, at startup, where an invalid or missing file stops the service; later file changes are ignored until a restart, which `helm upgrade` performs through the `checksum/config-files` pod annotation. Updated policies and metadata take effect only after a pod's restart completes; until then, including after an out-of-band edit such as `kubectl edit` until `kubectl rollout restart`, the pod and its cached decisions keep using the configuration it loaded at startup. A running process never serves a partly applied or half-reloaded configuration. |
| [security/cookie-authentication.md](security/cookie-authentication.md) | Opt-in reading of the inbound access token from configured cookies (`openId.cookies`): disabled by default, a present `Authorization` header always wins and is never retried with a cookie, CSRF mitigated by `PUT`/`DELETE`/JSON-only mutating endpoints and the ingress CORS policy, strict cookie-name validation, and the first-occurrence rule for duplicate names. |
| [security/entity-names.md](security/entity-names.md) | Caller-supplied Cedar entity names in authorization and diagnostics requests: a resource `type` must be a Cedar entity type name (the grammar pattern plus a check of each `::` component against Cedar's reserved words) and is rejected with `422` / `INVALID_ARGUMENT` before evaluation, so the outcome never depends on which policies exist; an action `service` must not contain `:`, so each `(service, name)` pair maps to one Cedar action entity. The metadata API and the startup metadata file (`database.init.services` or the configuration file) apply the same rules. |
| [security/evaluation-cache-consistency.md](security/evaluation-cache-consistency.md) | Evaluation-cache writes guarded by an invalidation generation captured before metadata and policy reads: a decision computed while a policy write, metadata write, or cross-replica change event invalidated the evaluation cache is returned to the caller but not cached, so a revoked `permit` stops being served from the cache as soon as the invalidation happens instead of when the TTL expires. The metadata cache uses the same kind of generation guard, so metadata read before a metadata write is not cached after it either. In Postgres mode, the Helm chart refuses to render more than one possible replica (`replicaCount` or, with autoscaling, `autoscaling.maxReplicas` above `1`) unless change events are both published and consumed, the configuration that cross-replica invalidation needs. On shutdown, the service waits up to 2 seconds for change events that are still being published, so the last writes of a terminating pod still invalidate the other replicas' caches. |
| [security/jwt-audience.md](security/jwt-audience.md) | Accepted `aud` values for inbound tokens: a single explicit `openId.allowedJwtAudience` allow-list with no placeholder default, and fail-closed startup when JWT verification (`jwt` or `jwtuserinfo`) is enabled without an audience; not required for `opaque`. Tokens without `aud` (or without `iss` when issuers are configured) are rejected, and `nbf` is enforced. |
| [security/meta-permission-caching.md](security/meta-permission-caching.md) | Caching of the service's own `permissions:*` checks: the resource's parent type and the decision are cached under `permissions`, cleared on every resource-type write and service delete, and on other replicas for every metadata change event except action changes, so folder-scoped `permissions:edit` and `permissions:view` grants follow resource-type changes without waiting for the cache TTL. |
| [security/meta-permission-hierarchy.md](security/meta-permission-hierarchy.md) | Folder hierarchy of meta-permission checks: `permissions:view` and `permissions:edit` resolve a resource's `parentType` from its kind alone, independent of the probed action's service, which is safe because each kind is registered by at most one service; the `scope=inherited` policy listing resolves it through the filtered action's service, like authorization. |
| [security/metadata-names.md](security/metadata-names.md) | Names accepted by the metadata API and the system metadata file: service, action, resource type, and `parentType` names follow the authorization-request rules, with Cedar entity type names for resource and parent types, and a 255-character limit, `idClaim` is limited to 255 characters, invalid or duplicate entries are rejected with `422` before storage, the startup metadata file is checked with the same rules in Postgres and config-file mode and stops startup when it breaks them, replace-all and delete run in one transaction, and startup widens the metadata columns that earlier releases created narrower. |
| [security/policy-listing-filters.md](security/policy-listing-filters.md) | Caller-supplied filters of `GET /v1beta/policies/`: the `created_by` filter is an exact match sent as a bound parameter, capped at 255 characters, gated by `permissions:view`, and served by a `(created_by, "order", id)` index built at startup. The `<service>:*` action wildcard escapes `LIKE` pattern characters in the bound value, so the service matches literally and the SQL and its plans stay unchanged. |
| [security/policy-normalization.md](security/policy-normalization.md) | Policy text normalization: every storage backend and write path, including config-file mode and `POLICY_VALIDATION=false`, stores and evaluates the same normalized Cedar text that its scopes are inferred from, so folder URLs with and without a trailing `/` enforce the same `forbid`. `resource is <T> in` a folder URL is normalized and scoped like `resource in`, including for folder-scoped `permissions:edit` grants; non-URL ids are kept as written, and existing PostgreSQL rows are not rewritten. |
| [security/policy-order-guard.md](security/policy-order-guard.md) | `context.order` in the `permissions:edit` check: every order a create, update, or delete touches is checked, including the order of a discarded batch duplicate, and writes are conditional on the checked order (409 on a concurrent change), so a single `forbid ... when { context.order < N }` guard reserves low orders. Orders below `0` are rejected on every write and configuration path. |
| [security/principal-id-resolution.md](security/principal-id-resolution.md) | Which id a request is evaluated as: the target service's `idClaim`, then `openId.principalIdClaim`, then `sub`, looked up by service only so it applies to every resource type, registered or not, on both storage backends; a service with no record uses the deployment-wide claim. The id selects the principal-pinned policies that are fetched, and a target whose resolved id differs from the caller's always requires `permissions:view`. In `jwtuserinfo` mode, a JWT without a requester id takes it from `userinfo`, and is rejected and negative-cached when `userinfo` has none either; `userinfo` claims replace JWT claims of the same name, including `sub`, without a `sub` match check (accepted), while a requester id the JWT carries stays the JWT value. |
| [security/request-context-numbers.md](security/request-context-numbers.md) | Conversion of numbers in the authorization `context`, principal `info`, and resource `data`: whole numbers in any notation become Cedar integers on both APIs, non-integer and out-of-range numbers fail closed in `context` and are left out of principal and resource attributes, and gRPC NaN and infinity are rejected instead of coerced to `0`. |
| [security/required-claims.md](security/required-claims.md) | Operator-configured claim rules enforced on verified tokens in `permission-auth`: fail-closed handling of missing, mistyped, and mis-shaped claims, startup validation, and log redaction. |
| [security/stored-policy-rows.md](security/stored-policy-rows.md) | Reading PostgreSQL policy rows that the API never writes: a row without a canonical hash is read with the hash computed from its text, a row without a hash whose text is not valid Cedar fails every authorization request that selects it, and a row whose text is NULL fails every read that returns it with an internal error, so no stored policy is ever silently skipped. |
| [security/system-policies.md](security/system-policies.md) | Initial policies loaded from `database.init.policies` in the PostgreSQL backend: the policy file is authoritative, API writes never change or delete a system row, and an API policy with the same canonical text is turned into a system policy on startup and logged at `warn`. |
| [security/token-caching.md](security/token-caching.md) | Bearer-token caching in `permission-auth`: keyed-hash fingerprint keys, the split valid/invalid caches, and the heap-dump threat model behind them. Only definitive verdicts (a `userinfo` `401`, a failed JWT or claim check) are negative-cached; identity-provider outages, rate limits, and JWKS fetch failures are answered with `503` / `UNAVAILABLE` and never cached. |
| [security/url-remapper.md](security/url-remapper.md) | URL remapper rule selection: rules are matched against the canonical, dot-segment-resolved id, with source prefixes canonicalized at startup and the listing wildcard preserved; config-file policies are remapped when they are loaded at startup, like requests; only resource entities are remapped, in policy text and in requests, never `Principal`, `Group`, or `Action` ids, because requests remap only their resource. |

## Reporting a vulnerability

NVIDIA is dedicated to the security and trust of our software products and services, including all source code repositories managed through our organization.

If you need to report a security issue, please use the appropriate contact points outlined below. **Please do not report security vulnerabilities through GitHub/GitLab.**

## Reporting Potential Security Vulnerability in an NVIDIA Product

To report a potential security vulnerability in any NVIDIA product:
- Web: [Security Vulnerability Submission Form](https://www.nvidia.com/object/submit-security-vulnerability.html)
- E-Mail: psirt@nvidia.com
    - We encourage you to use the following PGP key for secure email communication: [NVIDIA public PGP Key for communication](https://www.nvidia.com/en-us/security/pgp-key)
    - Please include the following information:
   	 - Product/Driver name and version/branch that contains the vulnerability
   	 - Type of vulnerability (code execution, denial of service, buffer overflow, etc.)
   	 - Instructions to reproduce the vulnerability
   	 - Proof-of-concept or exploit code
   	 - Potential impact of the vulnerability, including how an attacker could exploit the vulnerability

While NVIDIA currently does not have a bug bounty program, we do offer acknowledgement when an externally reported security issue is addressed under our coordinated vulnerability disclosure policy. Please visit our [Product Security Incident Response Team (PSIRT)](https://www.nvidia.com/en-us/security/psirt-policies/) policies page for more information.

## NVIDIA Product Security

For all security-related concerns, please visit NVIDIA's Product Security portal at https://www.nvidia.com/en-us/security
