# Config-file loading — security assumptions

This document records the deliberate design decisions behind when config-file mode reads its policy and
metadata files, so reviewers do not re-open settled questions. It covers one attack surface: a policy or metadata
file that changes while the service runs, so that the service could enforce a partly applied, stale, or
unvalidated configuration.

## Scope

- **Producer:** `ConfigFilePolicyStorage` and `ConfigFileMetadataStorage` in
  `crates/permission-db/src/config_file.rs`. Their `initialize` methods read and parse the file; every other
  storage method reads only the configuration parsed by `initialize`.
- **Consumers:** `run_service` in `crates/permission-service/src/main.rs`, which builds both storages in
  config-file mode (`DATABASE_TYPE=config-file`), calls `initialize` on each, and then merges the service's own
  metadata through `set_system_metadata`. The files come from `INIT_POLICIES_FILE` and `INIT_METADATA_FILE`.
- **Upstream dependencies:** the Helm chart in `helm/permission-service`, which renders `database.init.policies`
  and `database.init.services` into a ConfigMap (`templates/configmap.yaml`), mounts it at
  `/etc/permission-config/`, and annotates the pod template with `checksum/config-files`, a SHA-256 of the
  rendered ConfigMap (`templates/deployment.yaml`).

## Baseline posture

| Property | Setting | Rationale |
|----------|---------|-----------|
| When the files are read | Once per storage, in `initialize` at startup | One parsed, validated configuration serves the whole process lifetime. |
| Invalid or missing file at startup | `initialize` returns an error and the service does not start | A broken configuration is never enforced, not even partly. |
| File changed after startup | Ignored until the service restarts | No runtime state depends on the file after startup. |
| URL remapping | Applied to every policy while `initialize` parses the file | See [url-remapper.md](url-remapper.md). |
| Rollout of a change with Helm | `helm upgrade` changes `checksum/config-files`, so the Deployment rolls the pods | New pods start with the new files; old pods keep the old ones until they stop. |
| Rollout of an out-of-band ConfigMap edit | Requires a restart, such as `kubectl rollout restart` | The service does not watch the mounted files. |

## Trust boundaries

- **Trusted:** the operator-authored policy and metadata files, and whoever can change the Helm values or the
  mounted ConfigMap.
- **Untrusted:** callers of the REST and gRPC APIs. In config-file mode every write endpoint returns
  `501 Not Implemented`, so callers cannot change the files or the loaded configuration.
- **Deployment assumptions:** a configuration change is rolled out by restarting the service, which Helm does
  through the `checksum/config-files` annotation
  ([Helm — Automatically Roll Deployments](https://helm.sh/docs/howto/charts_tips_and_tricks/#automatically-roll-deployments)).
- **Consequences when an assumption is violated:** a ConfigMap edited outside Helm and not followed by a restart
  has no effect; the running pods keep enforcing the configuration they started with, and a pod that restarts
  later for another reason picks up the edited files. Each process enforces exactly one version, but replicas can
  differ until all of them have restarted.

## Threat model

The realistic risk is an operator mistake, not an attacker: an edit that breaks the YAML, removes a `permit`, or adds
a `forbid`.

Goals:

- An invalid or missing file stops the service at startup instead of being enforced in part.
- Every policy and metadata record a running process serves was parsed, validated, remapped, and merged with the
  system metadata in one step at startup.
- Cached metadata and cached decisions always derive from the configuration the process is running with.

Non-goals:

- Applying a file change without a restart.
- Detecting that the mounted files differ from the configuration a running pod loaded.

## Design and rationale

**Decision: read the files once, at startup.** Previously the storages checked the file's modification time on
every read and reloaded it when the time changed. A broken edit then failed one request and left the stale
configuration in force, and a valid edit reached cached metadata and decisions only after their TTLs expired, so a
removed `permit` kept allowing requests for up to `config.evaluationCacheTtl`. Restarting instead avoids these
states: `initialize` reads, parses, and validates each file, and nothing re-reads it afterwards, so a running
process never mixes configurations or serves a broken reload. A change takes effect only when a pod restarts;
until its restart completes, the pod and its cached decisions keep using the configuration loaded at startup.
The Helm chart already rolls the pods whenever the rendered ConfigMap changes, so chart-managed changes need no
extra step; an out-of-band edit stays unapplied until the pods are restarted (see the trade-offs below).

**Decision: fail startup on an invalid or missing file.** `initialize` returns an error, and `run_service` unwraps
it. The panic propagates out of `Runtime::block_on`
([tokio 1.48 `Runtime::block_on` — Panics](https://docs.rs/tokio/1.48.0/tokio/runtime/struct.Runtime.html#method.block_on))
and the process exits instead of serving requests.

**Decision: merge system metadata on top of the loaded file once.** `ConfigFileMetadataStorage::initialize`
loads the file, and `set_system_metadata` merges the service's own `permissions` actions and resources into it
and checks resource-type uniqueness across the result. The service calls them in that order at startup
(`initialize` first); because nothing reloads the file, no separate copy of the system metadata is kept to
re-apply. The loaded policy list is set once by `ConfigFilePolicyStorage::initialize` and read without a lock.
Both storages reject a second `initialize` with an error before reading the file again, so a repeated call can
neither replace the loaded policies nor drop the merged system metadata; a first call that fails leaves the
storage unloaded.

## Accepted trade-offs

- **A change needs a restart.** Config-file mode is meant for static deployments; operators who change policies at
  runtime use Postgres mode. With Helm, `helm upgrade` performs the restart.
- **Out-of-band ConfigMap edits are not applied.** An edit made with `kubectl edit` or `kubectl apply` applies
  only after `kubectl rollout restart`, or when a pod restarts for another reason. Reports that such an edit "does
  not take effect" describe this decision, not a defect.

## Tests that lock this in

- `crates/permission-db/src/tests.rs`:
  - `test_config_file_changes_after_initialize_do_not_apply`: rewriting both files after `initialize`, with a new
    modification time, does not change what the storages return; new storages read the changed files.
  - `test_config_file_invalid_or_missing_file_fails_initialize`: an invalid or missing policy or metadata file
    fails `initialize`.
  - `test_config_file_policy_rewriter_applies_on_load`: the policy rewriter runs when `initialize` loads the file.

## See also

- `crates/permission-db/src/config_file.rs`, `crates/permission-service/src/main.rs`,
  `helm/permission-service/templates/deployment.yaml`.
- [url-remapper.md](url-remapper.md) and [policy-normalization.md](policy-normalization.md).
- Service documentation: *Database configuration → Config File Mode* and *Deployment → Setting Up Default
  Policies*.
- [Helm — Automatically Roll Deployments](https://helm.sh/docs/howto/charts_tips_and_tricks/#automatically-roll-deployments)
- [kubectl rollout restart](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_rollout/kubectl_rollout_restart/)
