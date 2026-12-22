# Batch authorization caching — security assumptions

This document records the deliberate design decisions behind how batch authorization requests share principals,
fetched policies, and cached decisions between their batches, so reviewers do not re-open settled questions. It
covers one attack surface: a batch evaluated with another batch's principal claims or against a policy set that was
fetched for different inputs, or not fetched at all, so that a `forbid` (or `permit`) that applies to the batch is
not evaluated, and the wrong decision is returned and stored in the evaluation cache that single requests also read.

## Scope

- **Producer:** `crates/permission-service/src/service/authorization.rs`: `authorize_batch`,
  `group_batches_by_principal`, which groups batches by the principal they target,
  `prepare_principal_group`, `scan_eval_cache`, and `ServicePolicies`, which collect cached
  decisions and plan one policy set per principal group and service, and `evaluate_uncached_action` and
  `prepare_parallel_eval`, which fetch that set on first use and evaluate against it.
- **Consumers:** every caller of `POST /v1beta/authorization/batch/` and the gRPC `CheckPermissionBatch` RPC, and,
  through the shared evaluation cache, every later single or batch request for the same principal, action,
  resource, and context.
- **Upstream dependencies:** `PolicyStorage::get_policies_batched` (`crates/permission-db/src/postgres.rs`), which returns the policies whose principal, group, action, resource, and resource-prefix scopes match
  the given inputs; the `permissions:view` check `ensure_permissions_can_be_viewed`, which gates every
  cross-principal tuple.

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Principal grouping | Batches share a group only when their target principal (the batch `principal`, or the requester when absent) has the same `sub` and `info` (`authorization.rs`) | Every batch is resolved and evaluated with exactly the claims it sends, as a single request would be. |
| Policy set reuse | One policy set per principal group and service, never shared between groups (`authorization.rs`) | A policy set only contains the policies matching the actions, resources, and group memberships of the group that fetched it. |
| Policy query | Planned from every query of the group and service that the evaluation cache did not answer, run when the first tuple reaches policy evaluation, at most once (`authorization.rs`) | A batch that a cached decision ends makes no policy query, and every tuple that is evaluated has its policies. |
| Cache-only short-circuit | Stops the evaluation-cache scan for every lookup kind, never removes a query from the policy plan (`authorization.rs`) | It only saves cache lookups; it no longer decides whether policies exist. |
| Evaluation cache key | Resolved principal id and `info`, action, resource, and context, identical for single and batch requests | A batch decision can be reused by a single request and the other way around, so a batch decision must be as correct as a single one. |

## Trust boundaries

- **Untrusted:** the batch request body, including each batch's `principal` (`sub` and `info`), actions, resource,
  and `condition`.
- **Trusted:** the verified token claims of the requester, the operator-authored policies, and the service metadata.
- **Consequences when a policy set is reused for other inputs, or missing:** policies scoped to an action, resource,
  or group that only the evaluated batch names are missing. A missing `forbid` turns a deny into an allow when
  another policy permits the request; a missing `permit` turns an allow into a deny. Both are stored in the
  evaluation cache for `evaluationCacheTtl`.

## Threat model

- **Attacker:** an authenticated caller who controls the batch body and names their own identity in two forms that
  resolve to the same principal id, for example once without a principal (resolved from the token's `email` claim)
  and once as `{ "sub": "<email>" }`, to have a `forbid` on one batch skipped and the resulting allow cached for
  other callers that check the same principal. Also a caller with a `permissions:view` grant limited to some
  actions or resources, whose cross-principal `or` batch would otherwise cache wrong denies for the target
  principal.
- **Goals:** every batch decision equals the decision of the same tuple sent as a single request; no batch stores a
  decision in the evaluation cache that a single request would not have produced.
- **Non-goals:** reducing the number of policy queries when one batch request names the same person in different
  forms.

## Design and rationale

- **Decision: group batches by the full target principal.** `group_batches_by_principal` keys groups by the target
  `Principal`, compared by `sub` and `info` (`authorization.rs`). `info` objects are compared as maps, so
  the order of their keys does not split a group. Previously groups were keyed by the `sub` alone and the first
  batch's `info` was used for every batch with that `sub`, so a batch that repeated the caller's `sub` with its own
  claims was evaluated with the caller's token claims, or the caller's own batch was evaluated, and gated by
  `permissions:view`, with the other batch's claims. A batch without a `principal` and a batch whose `principal`
  equals the requester resolve to the same id and claims, so they share a group.
- **Decision: a principal group never reuses another group's policy set.** `prepare_principal_group` plans the
  policy query for the group's uncached queries of each service and keeps it, and the policies it fetches, with the
  group's resolved principal for that service (`authorization.rs`). Previously the policy set
  was cached for the whole request by `(service, resolved principal id)`. Two groups that resolved to the same id,
  such as the requester without a principal and `{ "sub": "<email>" }` for a service whose `idClaim` is `email`,
  shared the set fetched for whichever group was prepared first, so the second group's action-, resource-, and
  group-scoped policies were missing.
- **Decision: extra policies in a set are harmless, missing ones are not.** Cedar checks the principal and its
  `Group` parents for every fetched policy, so a policy that does not apply evaluates as a non-matching implicit
  deny and is skipped (`authorization.rs`). The set therefore only has to contain every policy that
  applies to the group's queries.
- **Decision: the policy query runs only when a tuple reaches policy evaluation.** `prepare_principal_group` only
  plans each group's query for a service: the uncached `(action, resource)` pairs, the principal's group
  memberships, and the resource hierarchy prefixes (`authorization.rs`). `ServicePolicies::get` runs it
  through a `tokio::sync::OnceCell` the first time a tuple of that group and service needs policies, and every
  later tuple reuses the result (`authorization.rs`). Both evaluation paths call it only after the
  evaluation cache and, for another principal, the `permissions:view` check have not already decided the tuple
  (`evaluate_action` and `evaluate_uncached_action` in `authorization.rs` for `and` and `or`,
  `prepare_parallel_eval` for `none`). A repeated `and` or
  `or` batch that a cached decision ends therefore makes no policy query, whether the caller checks their own
  permissions or another principal's, and a later service of a batch that an earlier service already decided is
  never queried.
- **Decision: every tuple that can reach policy evaluation is in the policy plan.** `scan_eval_cache` removes a
  query from the plan only when it found the query's decision in the evaluation cache (`authorization.rs`), and evaluation serves exactly those decisions from the same per-request map. When a pure-cached
  prefix already decides an `and` or `or` batch, the scan stops for every lookup kind, and the queries after that
  point stay in the plan unscanned. For a self lookup the cached decision is returned as is and ends the batch.
  For another principal, the `permissions:view` check runs first and can deny the cached tuple (`authorization.rs`), for example when the caller's view grant is limited by `context.action` or by resource; the batch
  then continues, and the remaining tuples are evaluated against policies fetched for them. Previously the scan
  dropped those queries, they were evaluated against an empty policy set, and their implicit denies were cached
  for the target principal. Because no tuple can be evaluated without being planned, there is no evaluation path
  without fetched policies.
- **Decision: copies of one action in a batch share one decision.** A batch entry identifies an action by its
  `(service, name)` pair, and the decisions of an entry are kept in a map keyed by that pair (`authorization.rs`). When an `and` or `or` batch is decided, `skip` is written only for actions that have no decision yet
  (`authorization.rs`), so a copy of an action listed after the deciding one keeps the evaluated `allow`
  or `deny`. The REST API returns one key per distinct action, so copies collapse into one entry; the gRPC API
  returns one result per requested copy, in request order, each read from the same map
  (`grpc/authorization.rs`). Previously a later copy overwrote the decision with `skip`, so the deciding
  `deny` or `allow` was missing from the per-action decisions while `summary` still reported it, and a client that
  reads the per-action decisions saw no `deny`.

## Accepted trade-offs

- **Groups that resolve to the same id each run their own policy query (accepted).** A batch request that names the
  same person in different forms, or with different `info`, issues one policy query per form and service instead of
  merging them. Merging would require resolving every group before evaluation starts, including groups whose
  batches are skipped by an `and` or `or` short-circuit.
- **Tuples after a gate-denied cached decision are evaluated, not read from the cache (accepted).** The scan does
  not look up the tuples of a service after a deciding cached decision. When `permissions:view` denies that
  decision for another principal, those tuples are evaluated against freshly fetched policies even when the
  evaluation cache holds their decisions. This costs one policy query and some Cedar evaluations only when the
  caller's view grant is narrower than the batch, and the result is computed from current policies.

## Tests that lock this in

- `crates/permission-service/src/tests.rs`: `test_authorization_batch_principal_groups_do_not_share_policies`,
  `test_authorization_batch_same_sub_with_different_info`,
  `test_authorization_batch_same_sub_without_info_keeps_requester_claims`,
  `test_authorization_batch_principal_info_key_order`,
  `test_authorization_batch_or_cross_principal_cached_allow_denied_by_view`,
  `test_authorization_batch_or_cross_principal_cached_allow_skips_policy_fetch`,
  `test_authorization_batch_and_cross_principal_cached_deny_skips_policy_fetch`,
  `test_authorization_batch_or_self_cached_allow_skips_policy_fetch`, and
  `test_authorization_batch_or_fetches_policies_only_for_evaluated_services`. The last five count the
  `get_policies_batched` calls of each batch request through a wrapping policy storage.
  `test_authorization_batch_duplicate_actions_keep_real_decision` checks repeated actions under every condition.
- `crates/permission-service/src/service/authorization.rs`: `group_batches_by_principal_compares_sub_and_info`.
- `crates/permission-service/src/grpc/authorization.rs`: `check_permission_batch_duplicate_actions_keep_real_decision`,
  which checks one result per requested copy, in request order.

## See also

- `docs/service/docs/policy-evaluation.md`, "How batch evaluation reduces work" and "When evaluation is skipped".
- `security/principal-id-resolution.md` for how the principal id is resolved per service.
