# Changelog

All notable user-facing changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres
to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Add new entries under the planned version read from the package manifest, in the matching `Added`, `Changed`,
`Removed`, `Fixed`, or `Security` section. Create the section if needed. Do not add release dates.

## [0.2.0]

### Added

- Enable synchronous thumbnail generation with the Helm value `synchronousMode` or the environment variable `SYNCHRONOUS_MODE`. In this mode, REST and gRPC create requests generate and associate thumbnails before returning. Asynchronous generation remains the default.

### Fixed

- Include the PyData Sphinx Theme license in the Thumbnail API `1.0.0-alpha.3` ZIP.
- Fix gRPC reflection so clients can describe and invoke the thumbnail service without local schema files.
- Bound each streamed metadata read attempt by the configured storage request timeout, so stalled streams cannot hang thumbnail reads or association cleanup indefinitely.
- Fix duplicate pruning and targeted removal for legacy associations stored as JSON strings.
- Classify unrestorable association metadata as a permanent failure to avoid repeated generation attempts against unchanged invalid data.
- Prevent REST access logging from buffering error responses. When an entire `CreateThumbnails` call fails, oversized diagnostics use a placeholder in its access records.

### Security

- Update the service, worker, and conformance test images to NVIDIA distroless CC v4.2.2. The bundled `sleep` and `shelless_ulimit` utilities now use Go 1.27.4, which fixes eight High vulnerabilities in their Go standard library.
- Redact signed source URLs and omit Storage resource identities from thumbnail download spans in both synchronous and asynchronous generation.
