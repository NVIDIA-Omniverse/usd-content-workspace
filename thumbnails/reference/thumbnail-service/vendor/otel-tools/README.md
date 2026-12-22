<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# otel-tools (vendored)

OpenTelemetry helpers and setup.

This is a copy of `otel-tools` 0.14.0 from NVIDIA's tonic-observability repository, vendored so that
thumbnail-service builds without NVIDIA's internal Cargo registry. Apart from the patch described
below, only the license headers, this README and the manifest metadata (`authors`, `license`,
`publish`, `repository`, and path dependencies on the other vendored crates) differ from the
released crate.

The source is published, under Apache-2.0, at [common/observability](https://github.com/NVIDIA-Omniverse/usd-content-workspace/tree/main/common/observability) in the
consolidated repository.

When upgrading, replace `src/` with the new release and keep the manifest edits above.

The source includes the upstream JSON-field logging backport, merged on 2026-11-12
as commit `90841e2a57de158376f3988d98626024109309bc`. Its six source/test files match
the merged files byte-for-byte, including the review revisions originally recorded
at `b4ba01debd271a332fc0904bc28c4ab42f7becda`.
`with_json_fields` accepts static field names and embeds selected fields recorded with `%` or `?`
as JSON values when their formatted values parse successfully. Invalid JSON remains a string;
plain string fields, other fields, and reserved fields keep their existing format.
The latest upstream tag remains `0.14.0` as of 2026-11-12 and does not include this
feature. Retain the backport until a tagged release containing it is available,
then refresh the vendored crate while preserving its packaging changes.
