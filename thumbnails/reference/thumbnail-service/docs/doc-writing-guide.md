# Doc Writing Guide — Thumbnails API

How to write and maintain documentation across the Thumbnails API (`thumbnail-service` Rust,
`thumbnail-task-queue` Python, `thumbnail-dev-utils` Bash). All project-level specs and quorum
artifacts live in `thumbnail-service`.

## Inline documentation

- **Rust:** use `///` rustdoc on public items — types, functions, and modules that other crates or
  transports depend on. Say what it does and any non-obvious invariant (e.g. "durations are humantime
  strings", "validated once at the boundary"), not what the signature already shows.
- **Python:** docstrings on public functions/classes; note side effects (uploads, DB writes,
  association callbacks) and the task-status transitions a Celery task drives.
- **Bash:** a header comment per script stating what it orchestrates, prerequisites, and its
  entry-point usage.
- Don't restate the code in a comment. Comment the *why* — the reason a non-obvious choice was made.

## When to update which doc

- **Architecture and operations (`docs/service/docs/`)** — update when components, their
  responsibilities, external dependencies, or data flows change. Keep the overview and generation
  pipeline documentation consistent with the implementation.
- **Requirements (`openspec/`)** — add a scoped change and spec delta for all behavior changes.
  Keep each behavior change and its spec delta on the same branch and in the same MR; follow the
  OpenSpec workflow in `CLAUDE.md`. Behavior-preserving work, such as refactors, dependency bumps,
  and documentation-only edits, may omit a spec delta.
- **Customer-facing READMEs** — update the README of the **repo the change lives in** when
  user-visible behavior, endpoints, config, or deployment steps change. Put repo-specific content in
  that repo's README; keep shared API behavior described consistently across all three.
- **Design decisions** — record rationale and alternatives in the relevant OpenSpec change's
  design document. Keep maintained service documentation current with the implemented behavior;
  preserve historical decision records as written.

## Style

- Active voice, direct, present tense. "The worker uploads the thumbnail," not "the thumbnail will be
  uploaded by the worker."
- **Show code/commands over prose** where a snippet is clearer. Use fenced blocks with a language tag.
- Reference config by its exact env-var name (`STORAGE_GRPC_ENDPOINT`) and endpoints by their exact
  path (`POST /v1alpha/associations`).
- Use the project's terminology consistently: **thumbnail association** (the source↔thumbnail link),
  **spec / specification** (a processing type), **task** (an async generation job), **event consumer**
  (the durable storage-event subscription), **task queue** (the Python/Celery tier).
- Enum values are written UPPER_SNAKE_CASE to match the code.

## Formatting

- Markdown with clear `##` section headings; wrap prose at a sensible width for reviewable diffs.
- Prefer tables for enumerated options (endpoints, config vars, specs) over long bullet chains.
- Keep diagrams in the maintained documentation, with editable sources alongside rendered assets.

## What not to document

- Don't document generated code (protobuf, OpenAPI) — the proto/spec is the source of truth.
- Don't duplicate the full config reference in prose; point at `.env.example`.
- Don't write aspirational docs for unbuilt behavior; document what exists. USD/video thumbnailing is
  out of scope today — don't describe it as if it ships.
