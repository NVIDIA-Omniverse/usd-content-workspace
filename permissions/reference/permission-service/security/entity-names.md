# Entity names — security assumptions

This document records the deliberate design decisions behind which caller-supplied names the authorization
endpoints accept as Cedar entity names, so reviewers do not re-open settled questions. It covers two attack
surfaces: a resource `type` that passes request validation but that Cedar cannot use as an entity type, so the
outcome of a check depends on which policies happen to be stored instead of on the policies themselves; and an
action `service` containing `:`, so two different actions map to the same Cedar action entity.

## Scope

- **Producer:** `crates/permission-core/src/lib.rs` (`Action`, its `service` validation,
  `entity_id`, and `Action::from_str`; `Resource`, its `kind` validation, and
  `validate_entity_type_name` with `CEDAR_RESERVED_WORDS`), which defines the request model of both
  APIs.
- **Consumers:** the request validation of `POST /v1beta/authorization/` and `POST /v1beta/authorization/batch/`
  (`crates/permission-service/src/http/authorization.rs`), `POST /v1beta/diagnostics/authorize/` and
  its batch form (`crates/permission-service/src/http/diagnostics.rs`), and the gRPC `CheckPermission`
  and `CheckPermissionBatch` RPCs (`crates/permission-service/src/grpc/authorization.rs`). Evaluation
  builds the resource entity in `parse_resource` (`lib.rs`) and keys batch decisions by
  `Action::entity_id` (`crates/permission-service/src/service/authorization.rs`).
- **Upstream dependencies:** Cedar 4.4.1 (`cedar-policy`), whose `EntityTypeName::from_str`
  (`cedar-policy-4.4.1/src/api/id.rs`) parses a normalized `Name` and rejects reserved words, including
  any `__cedar` component (`cedar-policy-core-4.4.1/src/ast/name.rs`).

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Resource `type` syntax | `^[A-Za-z_][A-Za-z0-9_]*(::[A-Za-z_][A-Za-z0-9_]*)*$`, max 255 characters, in the request validation and the published schema | The `Path` production of the [Cedar grammar](https://docs.cedarpolicy.com/policies/syntax-grammar.html). |
| Reserved words in a resource `type` | Rejected when any `::`-separated component is one of Cedar's `RESERVED` words (`true`, `false`, `if`, `then`, `else`, `in`, `like`, `has`, `is`, `__cedar`) | `IDENT ::= ANYIDENT - RESERVED`; the `regex` crate used by the validation has no look-around, so the pattern alone cannot exclude them. |
| Action `service` syntax | `^[a-zA-Z0-9_./-]+$`, max 255 characters, in the request validation, the published request schema, and the `service` of the authorization response schema | The action entity id is `service:name`, and parsing splits it at the first `:`, so the service must not contain one. |
| Action `name` syntax | `^[a-zA-Z0-9_.:/-]+$`, max 255 characters (unchanged) | Built-in actions such as `permissions:meta:read` need `:` in the name; it is unambiguous once the service cannot contain one. |
| Rejection status | `422` on REST, `INVALID_ARGUMENT` on gRPC, before any policy is fetched or evaluated | The same input fails the same way whether or not policies exist. |
| Names stored through `database.init.services` or the configuration file | Not checked against these rules; in PostgreSQL mode only their length is checked at startup | Out of scope of request validation; see trade-offs. The metadata API applies the same rules (`security/metadata-names.md`). |

## Trust boundaries

- **Untrusted:** the resource `type` and the action `service` and `name` of every authorization and diagnostics
  request, on both APIs.
- **Trusted:** operator-authored policies, which Cedar parses and which therefore can only name valid entity
  types.
- **Deployment assumptions:** none beyond the general authenticated API surface described in `SECURITY.md`.
- **Consequences when validation is weaker than Cedar:** a type such as `my-type` or `if` passes validation, but
  `parse_resource` fails once a policy is evaluated. Evaluation returns `deny` without building entities when no
  policy applies (`lib.rs`), returns an error for a single request when one does, and denies the action
  in a batch. The answer to the same request then changes when an unrelated policy is added.
- **Consequences when the service may contain `:`:** `{service: "a:b", name: "c"}` and
  `{service: "a", name: "b:c"}` both become `Action::"a:b:c"`. They match the same policies, overwrite each other's
  entry in a batch response, and parse back as service `a`.

## Threat model

- **Attacker:** an authenticated caller who controls the request body, or a misconfigured integration that sends
  a type no policy can name.
- **Goals:** a request either names a valid Cedar entity type or is rejected before evaluation; the outcome never
  depends on whether candidate policies exist; every accepted `(service, name)` pair maps to exactly one action
  entity, so a caller cannot reach policies written for another service's actions by moving a `:` across the
  boundary.
- **Non-goals:** checking that a resource type is registered in metadata (metadata is advisory, see
  `docs/service/docs/metadata.md`); validating the resource `id`, which Cedar accepts as any string.

## Design and rationale

- **Decision: validate the resource `type` against the Cedar grammar at the API boundary.** A type Cedar cannot
  parse can never match a policy, so accepting it only defers the failure to a point where its shape depends on
  the stored policies. Rejecting it in the shared `Resource` model applies the rule to every endpoint that
  accepts a resource, on both APIs, with one implementation.
- **Decision: check reserved words against a word list instead of running Cedar's parser.** Running
  `EntityTypeName::from_str` on every resource took 3.8–6.2 µs per name in a release build with Cedar 4.4.1,
  which a batch request pays once per item before evaluation. Once the pattern has checked the syntax, the only
  names Cedar still rejects are those with a reserved component, so `validate_entity_type_name` compares each
  `::` component with the `RESERVED` production of the
  [Cedar grammar](https://docs.cedarpolicy.com/policies/syntax-grammar.html). A Cedar upgrade that adds a reserved
  word fails `test_entity_type_name_validation_matches_cedar_parser`, which compares the validation with
  `EntityTypeName::from_str`. The pattern stays in the schema so that clients and generated code see the syntax.
- **Decision: make this a breaking change instead of a compatibility mode.** Types outside the grammar never
  produced an `allow`, so rejecting them removes no access; it turns an inconsistent `deny` or error into a
  consistent client error. The known callers send only valid types.
- **Decision: forbid `:` in the action service, not in the action name.** The entity id is `service:name` and
  `Action::from_str` already treats the first `:` as the separator, so a service without `:` makes the mapping
  one-to-one without changing how stored policies are parsed. Restricting the name instead would break built-in
  actions such as `permissions:meta:read`. A service containing `:` can match a policy written for another
  service's action, so this is also a breaking change; the known callers use services without `:`.

## Accepted trade-offs

- **Helm and configuration-file registration validate type and service names (resolved).** A type that is not a
  Cedar entity type name, or a service containing `:`, in `database.init.services` or the configuration file stops
  startup, in both PostgreSQL and config-file mode, with the same rules the metadata API applies
  (`MetadataConfig::validate`, see `security/metadata-names.md`).
- **Clients that sent such names get an error instead of a decision (accepted).** This is the intended effect of
  the change.

## Tests that lock this in

- `crates/permission-core/src/tests.rs`: `test_resource_validation_accepts_cedar_entity_type_names`,
  `test_resource_validation_rejects_non_cedar_entity_type_names`,
  `test_entity_type_name_validation_matches_cedar_parser`,
  `test_action_validation_accepts_service_names_without_colons`, `test_action_validation_rejects_colons_in_service`,
  `test_action_entity_id_round_trips_when_name_contains_colon`.
- `crates/permission-service/src/tests.rs`: `test_authorization_rejects_resource_types_outside_cedar_grammar`
  and `test_authorization_rejects_colons_in_action_service` (single, batch, and both diagnostics endpoints, with
  and without policies), `test_authorization_accepts_cedar_resource_type_names`,
  `test_authorization_accepts_colons_in_action_name`.
- `crates/permission-service/src/grpc/authorization.rs`:
  `check_permission_rejects_resource_types_outside_cedar_grammar`,
  `check_permission_accepts_namespaced_resource_type`, `check_permission_rejects_colons_in_action_service`.

## See also

- `docs/api/docs/rest-api.md`, the `Action` and `Resource` models, and `docs/api/docs/grpc.md`.
- `security/policy-normalization.md`, for how resource scopes in stored policies are parsed.
- Cedar [policy grammar](https://docs.cedarpolicy.com/policies/syntax-grammar.html) and
  [entities](https://docs.cedarpolicy.com/policies/syntax-entity.html) references.
