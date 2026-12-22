# Principal id resolution — security assumptions

This document records the deliberate design decisions behind how the service chooses the principal id an
authorization request is evaluated as, so reviewers do not re-open settled questions. It covers one attack
surface: a request evaluated under a different id than the target service expects, so that policies pinned to the
principal's real id are not fetched and a principal-pinned `permit` or `forbid` is skipped.

## Scope

- **Producer:** `crates/permission-service/src/service/authorization.rs` (`resolve_request_principal`,
  `resolve_principal_id`, the cached metadata lookup `get_meta`) for the claim chain;
  `crates/permission-db/src/postgres.rs` (`get_meta`) and `crates/permission-db/src/config_file.rs`
  (`get_meta`, `resolve_id_claim`) for the service's `idClaim` lookup.
- **Consumers:** `authorize`, `prepare_principal_group` for batch checks,
  `diagnostics_authorize`, and `diagnostics_authorize_batch`, which all resolve the principal
  through `resolve_request_principal` before fetching policies.
- **Upstream dependencies:**
  - The verified token claims produced by `permission-auth`. Their requester id comes from
    `openId.principalIdClaim` with a `sub` fallback, an empty value counting as missing (`resolve_principal_id`,
    `crates/permission-auth/src/lib.rs`), and, in `jwtuserinfo` mode, from the `userinfo` response when
    the JWT carries no id (`lib.rs`).
  - In `jwtuserinfo` mode, the identity provider's `userinfo` response, merged over the JWT claims
    (`verify_user_token`, `lib.rs`).
  - The service metadata registered through the metadata REST API or `database.init.services`.

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Claim chain | The target service's `idClaim`, then `openId.principalIdClaim`, then `sub`; the first claim present in the principal's claims wins (`authorization.rs`) | Different services can identify the same user by different ids, such as `email` for one and `oid` for another. |
| Lookup key of the service `idClaim` | The service only; the resource type does not affect it | The claim is a property of the service. Every resource type in a request to the service, registered or not, resolves the same id. |
| Storage backends | PostgreSQL and config-file return the same claim for the same metadata | A deployment's decisions do not depend on the backend it runs. |
| Service with no record, or with an empty `idClaim` | The deployment-wide `openId.principalIdClaim` | Unregistered services still evaluate, under the id every other default service uses. |
| Requester id | Resolved from the requester's verified token claims, never from the request body (`authorization.rs`) | A caller cannot change the id their own request is evaluated as. |
| `userinfo` claims in `jwtuserinfo` mode | Merged over the JWT claims; a `userinfo` claim replaces the JWT claim of the same name, including `sub`, which is not compared with the JWT's (`crates/permission-auth/src/lib.rs`). The principal id stays the JWT value whenever the JWT carries a non-empty `openId.principalIdClaim` or `sub` | The mode exists to take attributes the token lacks from the identity provider, which is trusted for both. |
| Target principal in the request body | Resolved through the same claim chain; a different resolved id requires `permissions:view` (`authorization.rs`), and the gate itself never skips the check (`ensure_permissions_can_be_viewed`) | The access check and the evaluation see the same id. |
| Cache keys | Metadata is cached per `(service, resource type)` (`authorization.rs`); evaluation results are cached per resolved principal id (`authorization.rs`) | A cached decision is never reused for a different resolved id. |
| Cache invalidation | Updating a service record clears that service's metadata cache and then its evaluation cache (`crates/permission-service/src/http/metadata.rs`), and other replicas clear them in the same order when they receive the metadata change event (`crates/permission-service/src/events/consumer.rs`). Metadata read from storage before an invalidation is not cached (`authorization.rs`; `MetadataCache::set` and `MetadataCache::generation` in `crates/permission-service/src/cache.rs`) | A changed `idClaim` takes effect without waiting for cache expiry; a request that raced the update can neither cache the old claim nor recompute a decision from it after the evaluation cache was cleared. |

## Trust boundaries

- **Untrusted:** the request body, including the target `principal` and its `info`, and the resource type the
  caller names.
- **Trusted:** the verified token claims, in `jwtuserinfo` mode the `userinfo` response the configured identity
  provider returns for the caller's token, the operator-registered service metadata, and the operator-authored
  policies.
- **Deployment assumptions:** a service whose policies pin principals by a claim other than the deployment-wide one
  registers that claim as its `idClaim` before those policies are written. In `jwtuserinfo` mode, the identity
  provider's `userinfo` endpoint describes the same subject as the token it is called with, and the tokens carry
  `openId.principalIdClaim` with the value `userinfo` returns for it.
- **Consequences when the caller's id and the merged claims disagree in `jwtuserinfo` mode:** the caller's
  principal id is taken from the JWT, while the id its authorization checks are evaluated as is resolved from the
  merged claims. The two differ when `userinfo` returns a different value for the claim the check resolves, for
  example a different `sub` or a changed `email`. They also differ when the JWT lacks `openId.principalIdClaim`
  but carries `sub`: the caller's id falls back to the JWT `sub` (`lib.rs`), and the check then reads
  the `openId.principalIdClaim` value that `userinfo` adds. Policies pinned to the merged-claims id apply to the
  caller. A check without a principal, or naming the merged-claims id, is treated as a check of the caller and needs
  no `permissions:view`; like any request that names a principal, a check that names one is evaluated with the
  `info` it sends (`authorization.rs`). A check naming the JWT id is a cross-principal check that requires
  `permissions:view`, because both sides are resolved from the claims before they are compared
  (`resolve_request_principal`, `authorization.rs`). Meta-permission checks and `created_by` still use the
  JWT id, so meta-policies pinned to the merged-claims id do not apply to the caller.
- **Consequences when the wrong claim is used:** principal-pinned policies are fetched by the resolved id
  (`get_policies_by_parc`, `authorization.rs`), so a request evaluated under another claim skips them.
  A principal-pinned `permit` stops allowing the request. A principal-pinned `forbid` stops denying it, and a
  group-scoped `permit`, which is fetched by group rather than by id, can then allow it.

## Threat model

- **Attacker:** an authenticated caller who controls the request body and wants a principal-pinned `forbid` to
  stop matching, for example by naming a resource type the target service has not registered.
- **Goals:** the resolved id depends only on the target service and the principal's claims; no value the caller
  chooses, including the resource type, selects a different claim; both storage backends resolve the same id.
- **Non-goals:** protecting policies pinned to an id from a claim the service has not registered as its
  `idClaim` (a configuration error); meta-permission checks (`permissions:*`), which evaluate the authenticated
  requester as `permission-auth` built it (`authorization.rs`); an identity provider whose `userinfo`
  endpoint returns claims for a different subject than the token (the provider is trusted).

## Design and rationale

- **Decision: look up the service's `idClaim` by service only, independently of the resource type.** The
  PostgreSQL query starts from the requested service and joins `metadata_services` and `metadata_resource_types`
  separately by their primary keys, so it always returns one row and the service's claim survives a resource type
  that is not registered (`postgres.rs`). The config-file backend reads the service entry first and
  consults resource types only for the resource half of the metadata (`get_meta` in `config_file.rs`). Previously
  the PostgreSQL query filtered the joined service and resource-type rows together, so a request naming an
  unregistered resource type for a service that has other resource types registered returned no row and fell back
  to the deployment-wide claim, while the config-file backend kept the service's claim.
- **Decision: fall back to the deployment-wide claim for services without a record or an `idClaim`.** This keeps
  the default identical to the requester id `permission-auth` builds, except in `jwtuserinfo` mode when the
  merged claims disagree with the JWT (see the consequences under trust boundaries), so a service needs metadata
  only when it identifies principals differently (`postgres.rs`, `resolve_id_claim` and `get_meta` in
  `config_file.rs`).
- **Decision: resolve the requester and the target principal through the same service metadata.**
  `resolve_request_principal` resolves both ids under one `Meta`, so the self-versus-cross-principal decision that
  gates `permissions:view` and the Cedar evaluation use the same id (`authorization.rs`).
- **Decision: the `permissions:view` gate has no self-check shortcut of its own.** Only the callers decide self versus
  cross-principal, from the two resolved ids (`authorize`, `prepare_parallel_eval`,
  `evaluate_uncached_action`); `ensure_permissions_can_be_viewed` always evaluates `permissions:view` when
  called. The requester's raw id comes from `openId.principalIdClaim`, while the target's resolved id
  comes from the service's `idClaim`, so the two are in different id spaces whenever the claims differ. A gate
  comparing them would let a caller name their own raw id as the target (for example `{ "sub": "<email>" }` for a
  service that identifies principals by `sub`) and be evaluated as whichever principal holds that id in the
  service's space, without `permissions:view`.
- **Decision: batch checks resolve one id per principal group and service.** `prepare_principal_group` resolves
  the group's principal with the metadata of the group's first batch for each service (`authorization.rs`). Because the claim is looked up by service only, every batch for that service resolves the same id
  whichever resource type comes first. A group holds the batches whose target principal has the same `sub` and
  `info`, so every batch is resolved from the claims it sends (see `security/batch-authorization-caching.md`).
- **Decision: in `jwtuserinfo` mode, take a missing requester id from `userinfo`.** When the verified JWT carries
  neither `openId.principalIdClaim` nor `sub` with a non-empty value, `permission-auth` resolves the id from the
  `userinfo` response for the same token by the same rule. When that response carries no id either, the token is
  rejected and recorded in the negative cache (`crates/permission-auth/src/lib.rs`). In `jwt` and
  `opaque` modes a token without an id is rejected (`ensure_principal_id`, `lib.rs`), because the
  service treats an empty id as the absence of an authenticated principal. Previously every mode rejected such a
  JWT before `userinfo` was consulted, so the documented fallback never ran.
- **Decision: in `jwtuserinfo` mode, `userinfo` claims win over JWT claims of the same name, and `sub` is not
  cross-checked.** `verify_user_token` extends the JWT claims with the `userinfo` response, so the identity
  provider's current values replace the ones in the token (`crates/permission-auth/src/lib.rs`). The
  `userinfo` response is fetched from the endpoint in the discovery document with the caller's own bearer token,
  after the JWT is verified, so it comes from the same trusted provider for the same token. The principal id is
  filled from `userinfo` only when it is empty (`lib.rs`), so a JWT that carries the id claim keeps its id.
  The claim chain above reads the merged claims, so it sees the `userinfo` value of an overlapping claim.

## Accepted trade-offs

- **A service without a registered `idClaim` uses the deployment-wide claim (accepted).** Integrators whose
  policies pin principals by another claim must register the service's `idClaim`; until they do, those policies
  do not match.
- **Changing a service's `idClaim` changes which principal-pinned policies apply (accepted).** Existing policies
  are not rewritten; operators re-pin them to ids from the new claim.
- **A resource type that is not registered evaluates with `evaluationPriority = forbid` and no `parentType`
  (accepted).** It keeps its service's `idClaim`; only the resource half of the metadata falls back to defaults.
- **The `userinfo` `sub` is not verified against the token's `sub` in `jwtuserinfo` mode (accepted).** OpenID
  Connect Core 1.0, section 5.3.2, requires a client to verify that the UserInfo `sub` exactly matches the ID
  Token's `sub` and not to use the response otherwise; the service does not apply the equivalent check to the
  access token. If the provider returns a different `sub` or another identity claim, the caller's principal id and
  the id its checks are evaluated as can differ, as described under trust boundaries. The risk is accepted
  because the response comes from the configured provider for the caller's own token, and nothing in the request
  changes it. Operators should not use claims that the provider lets users edit themselves in policies or as an
  `idClaim`. A re-raised finding about this is a request to reject or ignore a mismatching `userinfo` response,
  not a vulnerability, unless it shows how a caller can make the provider return claims for another subject.

## Tests that lock this in

- `crates/permission-db/src/tests.rs`: `test_get_meta`, `test_get_meta_without_resource_meta`,
  `test_get_meta_with_multiple_resource_meta`, `test_get_meta_with_unregistered_resource_type`,
  `test_get_meta_without_service_meta`.
- `crates/permission-service/src/cache.rs`: `metadata_set_drops_value_read_before_invalidation`.
- `crates/permission-service/src/tests.rs`: `test_authorization_with_custom_id_claim`,
  `test_authorization_batch_with_custom_id_claim`, `test_authorization_self_lookup_via_per_service_id_claim`,
  `test_authorization_cross_principal_id_resolves_from_info`,
  `test_authorization_caller_supplied_info_cannot_rewrite_principal_id`, `test_jwt_with_empty_sub_is_rejected`,
  `test_jwt_with_empty_configured_claim_and_empty_sub_is_rejected`,
  `test_jwtuserinfo_takes_principal_id_from_userinfo_when_jwt_has_none`,
  `test_jwtuserinfo_takes_configured_principal_id_claim_from_userinfo`,
  `test_jwtuserinfo_without_principal_id_is_rejected_and_negative_cached`,
  `test_opaque_token_without_principal_id_is_rejected`,
  `test_authorization_raw_requester_id_target_under_service_id_claim_requires_view_permission`,
  `test_jwtuserinfo_userinfo_claims_override_jwt_claims`, `test_jwtuserinfo_caller_principal_id_stays_jwt_sub`,
  `test_jwtuserinfo_principal_id_claim_missing_from_jwt_is_read_from_userinfo`.

## See also

- `docs/service/docs/metadata.md`, "idClaim for principals".
- `docs/service/docs/authentication.md`, "`jwtuserinfo`".
- [OpenID Connect Core 1.0, section 5.3.2](https://openid.net/specs/openid-connect-core-1_0.html#UserInfoResponse),
  the UserInfo `sub` verification requirement.
- `docs/service/docs/policy-evaluation.md`, "Service Metadata Lookup".
- `docs/service/docs/policy-language.md`, "Principal".
- `security/required-claims.md` for the claim rules enforced on verified tokens.
