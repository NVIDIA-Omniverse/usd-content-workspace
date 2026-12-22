# URL remapper — security assumptions

This document records the deliberate design decisions behind how the optional URL remapper
(`config.urlRemapper`) matches resource ids against its rewrite rules, so reviewers do not re-open settled
questions. It covers three attack surfaces: a caller-chosen resource id whose textual form selects a different
rewrite rule than the URL it denotes, so that the request is evaluated against another storage location's
policies; a policy whose resource URL is not remapped while requests are, so that it never matches; and a policy
whose principal, group, or action id is remapped while requests are not, so that it never matches either.

## Scope

- **Producer:** `crates/permission-service/src/url_remapper.rs` (`UrlRemapper::from_config`,
  `UrlRemapper::rewrite`, `canonical_source_prefix`), configured through
  `helm/permission-service/values.yaml` (`config.urlRemapper`).
- **Consumers:** every path that remaps a resource id before encoding it — `authorize`, `authorize_batch`, and
  the diagnostics endpoints in `crates/permission-service/src/service/authorization.rs`; policy creation, batch
  creation, listing, and the edit gate in `crates/permission-service/src/http/policies.rs`; init-policy
  seeding in Postgres mode (`set_system_policies`); and config-file policy loading, which
  `create_config_file_policy_storage` in `crates/permission-service/src/main.rs` wires into
  `ConfigFilePolicyStorage` (`crates/permission-db/src/config_file.rs`) as a policy-text rewriter. All call
  `rewrite`, either directly or through `rewrite_resource_opt` / `rewrite_policy_text`.
- **Upstream dependencies:** `encode_resource_url` in `crates/permission-core/src/util/encoding.rs`, which
  parses ids with the WHATWG URL parser (`url` crate) and re-encodes each path segment.

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| Default | Disabled (`config.urlRemapper.enabled: false`) | Ids pass through unchanged; no rule selection exists to confuse. |
| Form the rules are matched against | The canonical id produced by `encode_resource_url` | The same form policies are stored and evaluated in, so the selected rule is the one for the URL the id denotes. |
| Dot segments (`.`, `..`, `%2e`, `%2E` forms) | Resolved before matching | A dot segment can no longer place the raw text under a longer rule than the resolved URL. |
| Rule source prefixes | Canonicalized at startup, keeping the operator's trailing-slash form | Raw and canonical spellings of the same prefix (for example an uppercase host) keep matching. |
| Trailing `*` (policy-listing prefix filter) | Split off before canonicalization and re-appended | The wildcard stays recognizable downstream instead of becoming `%2A`. |
| Id that cannot be canonicalized (invalid percent-encoded UTF-8) | Not remapped | The downstream encoder rejects the id with `400`. |
| Entity types remapped | Every type except `Principal`, `Group`, and `Action`, in policy text and in request resources | Requests remap only their resource, so a remapped principal, group, or action id could never match a request, and one predicate on both sides keeps a resource typed like one of them consistent. |

## Trust boundaries

- **Untrusted:** resource ids in authorization, diagnostics, and policy-management requests, including their
  path segments.
- **Trusted:** the operator-authored rewrite rules.
- **Deployment assumptions:** resource servers resolve dot segments the way the WHATWG URL parser does before
  acting on an id. A resource server that serves the raw, unresolved path would still diverge from this
  service; that interpretation is outside this service.
- **Consequences when an assumption is violated:** if rules were matched against the raw text, a caller with
  rights under one rule's target could obtain `allow` for an object that another rule maps, and policies
  written on the canonical id would not match the dotted request.

## Threat model

The realistic attacker is an authenticated caller, or a resource server forwarding a caller-supplied id. They
send an id such as `omniverse://content.example.com/NVIDIA/../Projects/scene.usd`, which denotes
`omniverse://content.example.com/Projects/scene.usd`, hoping the raw `.../NVIDIA/` prefix selects the
`nvidia-bucket` rule.

Goals:

- The rule applied to an id is the rule for the URL it denotes after dot-segment resolution.
- Policy texts, stored policy scopes, list filters, and requests use the same matching form.

Non-goals:

- Detecting overlapping or duplicate rules after canonicalization; rule authoring is trusted.
- Normalizing ids that are not URLs. They are matched byte-exactly, as before.

## Design and rationale

**Decision: match rules against the canonical id.** Previously, `rewrite` ran `strip_prefix` on the caller's raw
string, and `encode_resource_url` resolved dot segments only afterwards. That ordering let the raw text and the
resolved URL select different rules. `rewrite` now canonicalizes the id with `encode_resource_url` first
(`url_remapper.rs`) and matches the result. The WHATWG URL standard treats `.`, `%2e`, `..`, `.%2e`,
`%2e.`, and `%2e%2e` (ASCII case-insensitive) as dot segments
([URL Standard — single-dot and double-dot path segments](https://url.spec.whatwg.org/#single-dot-path-segment)),
and the tests below confirm that the parser resolves them for the non-special `omniverse` scheme as well. Fixing
this once in `rewrite` covers every consumer listed in Scope, instead of reordering each call site.

**Decision: canonicalize source prefixes at startup.** Without this, matching a canonical id against a raw source
prefix would stop remapping ids whose prefix spelling changes under canonicalization (for example an uppercase
host). `canonical_source_prefix` applies the same encoder, but drops the `/` the serializer adds to a
host-only URL when the operator's prefix has none. That keeps the startup check that source and target trailing
slashes match meaningful.

**Decision: preserve a trailing `*`.** The policy-listing `resource` filter uses a trailing `*` as a prefix
marker, and `encode_resource_id_prefix` expects it to be literal. `rewrite` splits it off before canonicalizing
and appends it to the result. For single ids the result is unchanged, because the downstream
encoder percent-encodes the `*` either way.

**Decision: remap config-file policies when they are loaded.** Requests are remapped in both storage backends, so
a policy that keeps a source URL never matches a request for that URL: a `permit` stops allowing it, and a `forbid`
stops denying it when a broader `permit` applies. Config-file mode previously stored policies as written, so an
alias-URL `forbid` failed open. The config-file storage now applies `rewrite_policy_text` to each policy before it
infers scopes and normalizes the text (`ConfigFilePolicyStorage::parse` in `config_file.rs`), the same order
Postgres seeding uses. The storage reads the policy file only once, in `initialize` at startup (see
[config-file-loading.md](config-file-loading.md)), so every policy it serves has been remapped. The storage crate
does not depend on the service crate; the service passes the remapper in as a closure when it builds the storage
(`create_config_file_policy_storage` in `main.rs`). The service reads the remapper configuration once
(`load_url_remapper` in `crates/permission-service/src/state.rs`) and gives the same snapshot to the config-file
storage, to Postgres seeding (`set_system_policies`), and to `AppState::new`, so policies and requests are remapped
with the same rules even if the file changes during startup.

**Decision: remap only resource entities, with one predicate for policies and requests.**
`rewrite_policy_text` walks every entity reference in the policy, including entity literals in `when` and
`unless` conditions, and rewrites its id only when `is_resource_entity_type` in `permission-core` accepts the
type: every type except `PRINCIPAL_ENTITY_TYPE`, `GROUP_ENTITY_TYPE`, and `ACTION_ENTITY_TYPE`, the constants
`permission-core` builds request entities with. Requests remap only their resource (`rewrite_in_place`), so
before this decision a policy pinned to a principal or group whose id happened to start with a source prefix
was stored with the target prefix and never matched the caller: a `permit` stopped allowing, and a `forbid`
stopped denying when a broader `permit` applied. `rewrite_in_place` applies the same predicate, so a request
resource typed `Principal`, `Group`, or `Action`, which `Resource.kind` accepts, is not remapped either;
otherwise the request would be remapped while its policy is not, and a `forbid` on it would fail open.

## Accepted trade-offs

- **Remapped output is canonical.** A remapped id is returned in canonical form, not the caller's spelling.
  Every consumer encodes ids canonically afterwards anyway, so stored and evaluated ids are unchanged.
- **Non-URL ids are not normalized.** They pass through the encoder unchanged and are matched as raw text, as
  before.
- **Stored PostgreSQL policies are not rewritten.** A policy created through the API before this decision keeps
  any principal, group, or action id that was remapped when it was written. It still does not match the caller,
  as before. System policies from `database.init.policies` are replaced at every startup, and config-file policies
  were not remapped before this release, so they need no action. Operators find the affected API policies with
  the query in *Deployment → URL remapper → Upgrading from Versions Before 0.0.55*, submit each one again with
  its original ids, and delete the old record. Status: accepted; such ids are not URL-shaped in typical
  deployments, and the `policies` table is not backfilled.
- **Extra fields in object-form rules are ignored.** A rule value may be a target string or an object with a
  `target` field; any other object fields are dropped. Because the rules are
  trusted operator input, silently dropping unknown fields carries no caller-facing risk. An object without a
  string `target` still fails startup, so a misspelled `target` key cannot produce an empty mapping.

## Tests that lock this in

- `crates/permission-service/src/url_remapper.rs`: `rewrite_resolves_dot_segments_before_matching_nested_rule`,
  `rewrite_resolves_percent_encoded_dot_segments_before_matching`,
  `rewrite_applies_nested_rule_reached_through_dot_segments`, `rewrite_preserves_trailing_wildcard`,
  `rewrite_policy_text_resolves_dot_segments_before_matching`,
  `rewrite_policy_text_does_not_rewrite_principal_group_or_action_entities`,
  `rewrite_policy_text_rewrites_resource_next_to_principal_with_matching_id`,
  `rewrite_resource_opt_keeps_resource_with_principal_group_or_action_type`,
  `rewrite_matches_source_prefix_with_non_canonical_host`, and `rewrite_matches_source_prefix_without_path`.
  `yaml_object_rule_ignores_unknown_fields`, `yaml_object_rule_without_target_is_rejected`, and
  `yaml_object_rule_with_non_string_target_is_rejected` cover the object-form rule values.
- `crates/permission-service/src/tests.rs`: `test_url_remapper_authorization_resolves_dot_segments_before_matching`
  shows that a permit on the `nvidia-bucket` object does not allow a dotted id that denotes the `exampleaccount`
  object. `test_url_remapper_config_file_permit_with_alias_url_allows` and
  `test_url_remapper_config_file_forbid_with_alias_url_overrides_broad_permit` show that config-file policies
  written with a source URL apply to remapped requests.
  `test_url_remapper_put_policy_keeps_principal_id_matching_a_rule` and
  `test_url_remapper_config_file_forbid_on_principal_matching_a_rule_applies` show that a principal id that
  matches a rule is kept, so the policy applies to that principal.
  `test_url_remapper_config_file_resource_with_group_type_is_not_remapped` shows that a resource typed `Group`
  matches its policy. `test_url_remapper_repair_query_finds_remapped_principal_ids` shows that the operator query
  finds stored policies with a remapped principal or group id.
- `crates/permission-db/src/tests.rs`: `test_config_file_policy_rewriter_applies_on_load` shows that the
  config-file storage rewrites policies when it loads the file.

## See also

- Service documentation: *Deployment → URL remapper*.
- [URL Standard — path state and dot segments](https://url.spec.whatwg.org/#single-dot-path-segment)
- [RFC 3986 §5.2.4 — Remove Dot Segments](https://datatracker.ietf.org/doc/html/rfc3986#section-5.2.4)
