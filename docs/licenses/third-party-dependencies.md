<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

> Point-in-time inventory generated on 2026-12-22 from the lockfiles then in the repository; regenerate it with `python3 -I docs/licenses/generate_inventory.py` when component snapshots change.

# Third-party dependency inventory - usd-content-workspace

Source: every tracked lockfile / pinned manifest in the repo (git ls-files).
Full data: [`third-party-dependencies.csv`](third-party-dependencies.csv) (one row per component x package x version); first-party
packages excluded from it are listed at the end of this page. Generator: [`generate_inventory.py`](generate_inventory.py), with manual license resolutions in
[`license_overrides.json`](license_overrides.json).

## Inputs and method

- Cargo.lock (9): common/observability, common/url-normalizer, discovery/reference/discovery-service/operator,
  permissions/reference/envoy-auth-extension, permissions/reference/permission-service,
  storage/reference/storage-core, storage/reference/storage-service, thumbnails/reference/thumbnail-service,
  user-identity/reference/microsoft-graph-userinfo-service.
  All registry crates come from crates.io and no git sources appear in any Cargo.lock.
  Scope (runtime/build/dev) from `cargo metadata` dep-kind reachability on a scratch copy (with `--offline`);
  direct = dependency of a first-party crate in Cargo.lock. Runtime includes all target platforms in the lock
  (e.g. r-efi, windows-*), so some runtime crates are never compiled on Linux.
- package-lock.json (4, lockfileVersion 3): examples/navigator-cli, examples/navigator-ui, permissions/reference/permission-ui,
  permissions/reference/storage-permission-ui.
  Scope dev = `dev`/`devOptional` in lock. License from lock, else npm registry. Every package resolves from registry.npmjs.org.
  Packages installed from a local path (`file:`/link) are first-party.
- uv.lock (6): discovery/reference/discovery-service/chart/conformance_tests,
  discovery/reference/discovery-service/operator/conformance,
  notifications/reference/event-aggregation-service,
  notifications/reference/event-aggregation-service/conformance_tests,
  notifications/reference/event-consumer-service,
  notifications/reference/event-consumer-service/conformance_tests.
  Path dependencies locked as first-party (notification-common): their declared dependencies are part of
  the runtime set of the locking project; dev = the project dev group.
  poetry.lock (2): storage/api/conformance_tests, storage/api/filesystem_example (scope from poetry `groups`). Every package resolves from pypi.org.
- buf.lock (1): notifications/api/protos -> buf.build/protocolbuffers/wellknowntypes (Google protobuf well-known types from the public Buf Schema Registry; BSD-3-Clause, recorded manually).
  buf.yaml without a buf.lock (not rows in the CSV, the dependency is unpinned):
  - discovery/api/proto: buf.build/protocolbuffers/wellknowntypes (BSD-3-Clause).
  - thumbnails/reference/thumbnail-service/proto: buf.build/googleapis/googleapis (Apache-2.0), buf.build/protocolbuffers/wellknowntypes (BSD-3-Clause).
  - user-identity/reference/microsoft-graph-userinfo-service: buf.build/protocolbuffers/wellknowntypes (BSD-3-Clause).
- NO LOCKFILE - resolved from declared ranges with `uv pip compile` (PyPI, on the generation date, linux x86_64), NOT a lockfile;
  versions are what a fresh install would pick on that date and may differ from what is actually deployed:
  - requirements.txt: docs (py3.12, dev); storage/api/examples/python_client (py3.12, runtime); storage/api/examples/python_service (py3.12, runtime); thumbnails/reference/thumbnail-service/tests/e2e (py3.12, dev).
  - pyproject.toml without lock: notifications/reference/common (py3.12; runtime = [project].dependencies, dev = [dependency-groups].dev).
    Its locked resolution as a path dependency appears in the projects that lock it.
- License sources: local cargo registry cache (Cargo.toml `license`), crates.io API, package-lock `license`, npm
  registry, PyPI JSON (license_expression > license > classifiers). Python/cargo entries with ambiguous metadata
  (27 package versions here) were resolved manually from the shipped LICENSE file (license_source=manual).
- copyleft_flag: none / weak / strong / unknown per SPDX identifier; `OR` takes the most permissive known
  option, `AND` the most restrictive; identifiers that are neither known permissive nor copyleft are `unknown`.

## Totals

| ecosystem | unique (package,version) | unique package names | CSV rows (per component) |
|---|---|---|---|
| buf | 1 | 1 | 1 |
| cargo | 1766 | 863 | 3640 |
| npm | 1146 | 730 | 1911 |
| pypi | 326 | 193 | 670 |
| **total** | **3239** | **1787** | **6222** |

Deduplicated unique (ecosystem,package,version) across the repo: **3239** (3145 from lockfiles only; the rest appear only in range-resolved components).

### Per component (unique packages in that component)

| component | ecosystem | resolution | packages | runtime | build | dev | unknown | direct |
|---|---|---|---|---|---|---|---|---|
| common/observability | cargo | lockfile | 220 | 202 | 18 | 0 | 0 | 35 |
| common/url-normalizer | cargo | lockfile | 60 | 60 | 0 | 0 | 0 | 3 |
| discovery/reference/discovery-service/chart/conformance_tests | pypi | lockfile | 13 | 13 | 0 | 0 | 0 | 2 |
| discovery/reference/discovery-service/operator | cargo | lockfile | 332 | 283 | 35 | 14 | 0 | 21 |
| discovery/reference/discovery-service/operator/conformance | pypi | lockfile | 35 | 35 | 0 | 0 | 0 | 7 |
| docs | pypi | declared ranges | 34 | 0 | 0 | 34 | 0 | 3 |
| examples/navigator-cli | npm | lockfile | 331 | 12 | 0 | 319 | 0 | 21 |
| examples/navigator-ui | npm | lockfile | 678 | 69 | 0 | 609 | 0 | 59 |
| notifications/api/protos | buf | lockfile | 1 | 0 | 1 | 0 | 0 | 1 |
| notifications/reference/common | pypi | declared ranges | 116 | 92 | 0 | 24 | 0 | 41 |
| notifications/reference/event-aggregation-service | pypi | lockfile | 122 | 88 | 0 | 34 | 0 | 43 |
| notifications/reference/event-aggregation-service/conformance_tests | pypi | lockfile | 16 | 16 | 0 | 0 | 0 | 5 |
| notifications/reference/event-consumer-service | pypi | lockfile | 125 | 89 | 0 | 36 | 0 | 46 |
| notifications/reference/event-consumer-service/conformance_tests | pypi | lockfile | 16 | 16 | 0 | 0 | 0 | 5 |
| permissions/reference/envoy-auth-extension | cargo | lockfile | 392 | 348 | 44 | 0 | 0 | 43 |
| permissions/reference/permission-service | cargo | lockfile | 521 | 437 | 28 | 56 | 0 | 63 |
| permissions/reference/permission-ui | npm | lockfile | 490 | 54 | 0 | 436 | 0 | 39 |
| permissions/reference/storage-permission-ui | npm | lockfile | 412 | 44 | 0 | 368 | 0 | 30 |
| storage/api/conformance_tests | pypi | lockfile | 102 | 64 | 0 | 38 | 0 | 31 |
| storage/api/examples/python_client | pypi | declared ranges | 9 | 9 | 0 | 0 | 0 | 3 |
| storage/api/examples/python_service | pypi | declared ranges | 19 | 19 | 0 | 0 | 0 | 8 |
| storage/api/filesystem_example | pypi | lockfile | 58 | 31 | 0 | 27 | 0 | 19 |
| storage/reference/storage-core | cargo | lockfile | 574 | 532 | 40 | 2 | 0 | 94 |
| storage/reference/storage-service | cargo | lockfile | 709 | 629 | 56 | 24 | 0 | 124 |
| thumbnails/reference/thumbnail-service | cargo | lockfile | 399 | 375 | 16 | 8 | 0 | 57 |
| thumbnails/reference/thumbnail-service/tests/e2e | pypi | declared ranges | 5 | 0 | 0 | 5 | 0 | 1 |
| user-identity/reference/microsoft-graph-userinfo-service | cargo | lockfile | 433 | 387 | 23 | 23 | 0 | 44 |

## License distribution (unique package versions)

| license expression | count |
|---|---|
| MIT | 1464 |
| MIT OR Apache-2.0 | 912 |
| Apache-2.0 | 215 |
| Apache-2.0 OR MIT | 158 |
| Unicode-3.0 | 91 |
| BSD-3-Clause | 76 |
| ISC | 54 |
| BSD-2-Clause | 31 |
| Apache-2.0 WITH LLVM-exception OR Apache-2.0 OR MIT | 27 |
| Unlicense OR MIT | 26 |
| MPL-2.0 | 20 |
| Apache-2.0 OR ISC OR MIT | 17 |
| BSD-2-Clause OR Apache-2.0 OR MIT | 14 |
| CC0-1.0 | 11 |
| Apache-2.0 AND MIT | 10 |
| Zlib | 9 |
| Zlib OR Apache-2.0 OR MIT | 9 |
| (MIT OR Apache-2.0) AND Unicode-3.0 | 6 |
| MIT OR Apache-2.0 OR Zlib | 6 |
| PSF-2.0 | 6 |
| (MIT OR CC0-1.0) | 5 |
| CC0-1.0 OR MIT-0 OR Apache-2.0 | 5 |
| BlueOak-1.0.0 | 4 |
| MIT-0 | 4 |
| (MIT OR Apache-2.0) AND Apache-2.0 | 3 |
| Apache-2.0 OR BSD-2-Clause | 3 |
| Apache-2.0 OR BSL-1.0 | 3 |
| Apache-2.0 OR BSL-1.0 OR MIT | 3 |
| CC-BY-4.0 | 3 |
| MIT OR Apache-2.0 OR LGPL-2.1-or-later | 3 |
| (Apache-2.0 OR MIT) AND BSD-3-Clause | 2 |
| 0BSD | 2 |
| 0BSD OR CC0-1.0 | 2 |
| 0BSD OR MIT OR Apache-2.0 | 2 |
| Apache-2.0 AND BSD-3-Clause | 2 |
| Apache-2.0 OR BSD-3-Clause | 2 |
| BSD-3-Clause OR Apache-2.0 | 2 |
| CDLA-Permissive-2.0 | 2 |
| ISC AND (Apache-2.0 OR ISC) | 2 |
| ISC AND (Apache-2.0 OR ISC) AND Apache-2.0 AND MIT AND BSD-3-Clause AND (Apache-2.0 OR ISC OR MIT) AND (Apache-2.0 OR ISC OR MIT-0) | 2 |
| LicenseRef-Public-Domain AND BSD-2-Clause AND PSF-2.0 | 2 |
| Unlicense | 2 |
| (Apache-2.0 OR MPL-1.1) | 1 |
| (MIT OR Apache-2.0) AND NCSA | 1 |
| Apache-2.0 AND ISC | 1 |
| Apache-2.0 WITH LLVM-exception | 1 |
| BSL-1.0 | 1 |
| CC0-1.0 OR Apache-2.0 | 1 |
| CC0-1.0 OR Apache-2.0 OR Apache-2.0 WITH LLVM-exception | 1 |
| CC0-1.0 OR MIT-0 | 1 |
| ISC AND MIT AND OpenSSL | 1 |
| LicenseRef-NVIDIA-License-Agreement | 1 |
| MIT AND BSD-3-Clause | 1 |
| MIT OR Apache-2.0 OR BSD-1-Clause | 1 |
| MIT OR Zlib OR Apache-2.0 | 1 |
| MPL-2.0+ | 1 |
| Python-2.0 | 1 |
| Unlicense OR MIT OR Apache-2.0 OR CC0-1.0 | 1 |
| bzip2-1.0.6 | 1 |

Copyleft flag (unique package versions): none=3217, weak=21, strong=0, unknown=1

## Copyleft packages (strong + weak)

| package | version | license | flag | ecosystem | component | scope | direct | how used |
|---|---|---|---|---|---|---|---|---|
| axe-core | 4.10.3 | MPL-2.0 | weak | npm | examples/navigator-ui | dev | no | dev-only; via storage-navigator > eslint-plugin-jsx-a11y > axe-core |
| certifi | 2026.10.19 | MPL-2.0 | weak | pypi | notifications/reference/event-aggregation-service; notifications/reference/event-consumer-service | runtime | yes | Mozilla CA bundle, used unmodified; via event-aggregation-service > notification-common > certifi; event-consumer-service > certifi |
| certifi | 2026.10.19 | MPL-2.0 | weak | pypi | notifications/reference/event-aggregation-service/conformance_tests; notifications/reference/event-consumer-service/conformance_tests | runtime | no | Mozilla CA bundle, used unmodified; via event-aggregation-conformance-tests > httpx > certifi; event-consumer-conformance-tests > httpx > certifi |
| certifi | 2026.11.20 | MPL-2.0 | weak | pypi | docs; thumbnails/reference/thumbnail-service/tests/e2e | dev | no | dev-only; Mozilla CA bundle, used unmodified; via requirements.txt > sphinx > requests > certifi; requirements.txt > requests > certifi |
| certifi | 2026.11.20 | MPL-2.0 | weak | pypi | notifications/reference/common | runtime | yes | Mozilla CA bundle, used unmodified; via pyproject.toml > certifi |
| certifi | 2026.11.20 | MPL-2.0 | weak | pypi | storage/api/examples/python_client | runtime | no | Mozilla CA bundle, used unmodified; via requirements.txt > requests > certifi |
| certifi | 2026.2.25 | MPL-2.0 | weak | pypi | discovery/reference/discovery-service/chart/conformance_tests | runtime | no | Mozilla CA bundle, used unmodified; via discovery-conformance-tests > httpx > certifi |
| certifi | 2026.7.22 | MPL-2.0 | weak | pypi | storage/api/filesystem_example | dev | no | dev-only; Mozilla CA bundle, used unmodified; via omniverse-filesystem-storage-service > requests > certifi |
| certifi | 2026.7.22 | MPL-2.0 | weak | pypi | discovery/reference/discovery-service/operator/conformance; storage/api/conformance_tests | runtime | no | Mozilla CA bundle, used unmodified; via discovery-conformance > requests > certifi; omniverse-storageapi-conformance-tests > requests > certifi |
| colored | 3.1.1 | MPL-2.0 | weak | cargo | user-identity/reference/microsoft-graph-userinfo-service | dev | no | dev-only; via microsoft-graph-userinfo-service > mockito > colored |
| lightningcss | 1.33.0 | MPL-2.0 | weak | npm | examples/navigator-cli | dev | no | dev-only; lightningcss ships per-platform binary packages; only the one matching the host is installed; via @storage-navigator/cli > vitest > vite > lightningcss |
| lightningcss-android-arm64 | 1.33.0 | MPL-2.0 | weak | npm | examples/navigator-cli | dev | no | dev-only; lightningcss ships per-platform binary packages; only the one matching the host is installed; via @storage-navigator/cli > vitest > vite > lightningcss > lightningcss-android-arm64 |
| lightningcss-darwin-arm64 | 1.33.0 | MPL-2.0 | weak | npm | examples/navigator-cli | dev | no | dev-only; lightningcss ships per-platform binary packages; only the one matching the host is installed; via @storage-navigator/cli > vitest > vite > lightningcss > lightningcss-darwin-arm64 |
| lightningcss-darwin-x64 | 1.33.0 | MPL-2.0 | weak | npm | examples/navigator-cli | dev | no | dev-only; lightningcss ships per-platform binary packages; only the one matching the host is installed; via @storage-navigator/cli > vitest > vite > lightningcss > lightningcss-darwin-x64 |
| lightningcss-freebsd-x64 | 1.33.0 | MPL-2.0 | weak | npm | examples/navigator-cli | dev | no | dev-only; lightningcss ships per-platform binary packages; only the one matching the host is installed; via @storage-navigator/cli > vitest > vite > lightningcss > lightningcss-freebsd-x64 |
| lightningcss-linux-arm-gnueabihf | 1.33.0 | MPL-2.0 | weak | npm | examples/navigator-cli | dev | no | dev-only; lightningcss ships per-platform binary packages; only the one matching the host is installed; via @storage-navigator/cli > vitest > vite > lightningcss > lightningcss-linux-arm-gnueabihf |
| lightningcss-linux-arm64-gnu | 1.33.0 | MPL-2.0 | weak | npm | examples/navigator-cli | dev | no | dev-only; lightningcss ships per-platform binary packages; only the one matching the host is installed; via @storage-navigator/cli > vitest > vite > lightningcss > lightningcss-linux-arm64-gnu |
| lightningcss-linux-arm64-musl | 1.33.0 | MPL-2.0 | weak | npm | examples/navigator-cli | dev | no | dev-only; lightningcss ships per-platform binary packages; only the one matching the host is installed; via @storage-navigator/cli > vitest > vite > lightningcss > lightningcss-linux-arm64-musl |
| lightningcss-linux-x64-gnu | 1.33.0 | MPL-2.0 | weak | npm | examples/navigator-cli | dev | no | dev-only; lightningcss ships per-platform binary packages; only the one matching the host is installed; via @storage-navigator/cli > vitest > vite > lightningcss > lightningcss-linux-x64-gnu |
| lightningcss-linux-x64-musl | 1.33.0 | MPL-2.0 | weak | npm | examples/navigator-cli | dev | no | dev-only; lightningcss ships per-platform binary packages; only the one matching the host is installed; via @storage-navigator/cli > vitest > vite > lightningcss > lightningcss-linux-x64-musl |
| lightningcss-win32-arm64-msvc | 1.33.0 | MPL-2.0 | weak | npm | examples/navigator-cli | dev | no | dev-only; lightningcss ships per-platform binary packages; only the one matching the host is installed; via @storage-navigator/cli > vitest > vite > lightningcss > lightningcss-win32-arm64-msvc |
| lightningcss-win32-x64-msvc | 1.33.0 | MPL-2.0 | weak | npm | examples/navigator-cli | dev | no | dev-only; lightningcss ships per-platform binary packages; only the one matching the host is installed; via @storage-navigator/cli > vitest > vite > lightningcss > lightningcss-win32-x64-msvc |
| pathspec | 1.0.4 | MPL-2.0 | weak | pypi | notifications/reference/event-aggregation-service; notifications/reference/event-consumer-service | dev | no | dev-only; via event-aggregation-service > black > pathspec; event-consumer-service > black > pathspec |
| pathspec | 1.1.1 | MPL-2.0 | weak | pypi | notifications/reference/common; storage/api/filesystem_example | dev | no | dev-only; via pyproject.toml > black > pathspec; omniverse-filesystem-storage-service > black > pathspec |
| pathspec | 1.1.1 | MPL-2.0 | weak | pypi | storage/api/conformance_tests | runtime | no | via omniverse-storageapi-conformance-tests > black > pathspec |
| smartstring | 1.0.1 | MPL-2.0+ | weak | cargo | storage/reference/storage-service | runtime | no | statically linked, unmodified; via storage-service > opentelemetry-prometheus-text-exporter > smartstring |

### Dual/multi-licensed with a copyleft option (flag=none because a permissive option exists)

| package | version | license | components | scope |
|---|---|---|---|---|
| harmony-reflect | 1.6.2 | (Apache-2.0 OR MPL-1.1) | 1: examples/navigator-ui | dev |
| r-efi | 5.3.0 | MIT OR Apache-2.0 OR LGPL-2.1-or-later | 7: common/observability, discovery/reference/discovery-service/operator, permissions/reference/envoy-auth-extension, storage/reference/storage-core, storage/reference/storage-service, thumbnails/reference/thumbnail-service, user-identity/reference/microsoft-graph-userinfo-service | runtime |
| r-efi | 6.0.0 | MIT OR Apache-2.0 OR LGPL-2.1-or-later | 5: discovery/reference/discovery-service/operator, permissions/reference/permission-service, storage/reference/storage-core, thumbnails/reference/thumbnail-service, user-identity/reference/microsoft-graph-userinfo-service | runtime |
| r-efi | 7.2.0 | MIT OR Apache-2.0 OR LGPL-2.1-or-later | 1: permissions/reference/envoy-auth-extension | runtime |

## Unknown or non-SPDX licenses

| ecosystem | package | version | license | source | note |
|---|---|---|---|---|---|
| pypi | docutils | 0.21.2 | LicenseRef-Public-Domain AND BSD-2-Clause AND PSF-2.0 | manual | public domain + BSD-2-Clause + PSF; GPL-3.0-or-later applies only to the sdist-only emacs rst.el, which is not in the wheel |
| pypi | docutils | 0.22.4 | LicenseRef-Public-Domain AND BSD-2-Clause AND PSF-2.0 | manual | public domain + BSD-2-Clause + PSF; GPL-3.0-or-later applies only to the sdist-only emacs rst.el, which is not in the wheel |
| pypi | nvidia-sphinx-theme | 0.0.9.post1 | LicenseRef-NVIDIA-License-Agreement | manual | NVIDIA's own Sphinx theme, published on public PyPI under the NVIDIA License Agreement (proprietary, not an open-source license); used only to build the documentation site, not shipped in any component |

Other non-trivial (valid SPDX, permissive) entries worth noting: ring 0.16.20 declares only a license-file; read from the cargo cache as `ISC AND MIT AND OpenSSL`; smartstring 1.0.1 declares the deprecated `MPL-2.0+`.

## Specific checks

- **aiostream (GPL-3.0-or-later)**: ABSENT. It appears in no lockfile or range resolution in this repository.
- **certifi (MPL-2.0)**: present, license CONFIRMED. In 12 component(s): notifications/reference/event-aggregation-service 2026.10.19 runtime direct=yes; notifications/reference/event-aggregation-service/conformance_tests 2026.10.19 runtime direct=no; notifications/reference/event-consumer-service 2026.10.19 runtime direct=yes; notifications/reference/event-consumer-service/conformance_tests 2026.10.19 runtime direct=no; docs 2026.11.20 dev direct=no; notifications/reference/common 2026.11.20 runtime direct=yes; storage/api/examples/python_client 2026.11.20 runtime direct=no; thumbnails/reference/thumbnail-service/tests/e2e 2026.11.20 dev direct=no; discovery/reference/discovery-service/chart/conformance_tests 2026.2.25 runtime direct=no; discovery/reference/discovery-service/operator/conformance 2026.7.22 runtime direct=no; storage/api/conformance_tests 2026.7.22 runtime direct=no; storage/api/filesystem_example 2026.7.22 dev direct=no.
- **progenitor (MPL-2.0)**: ABSENT. It appears in no lockfile or range resolution in this repository.
- **progenitor-client (MPL-2.0)**: ABSENT. It appears in no lockfile or range resolution in this repository.
- **GPL/AGPL/LGPL/MPL/EPL/CDDL/SSPL/BUSL/Commons-Clause hits** (weak or strong): axe-core (npm, dev, weak MPL-2.0; examples/navigator-ui); certifi (pypi, dev/runtime, weak MPL-2.0; discovery/reference/discovery-service/chart/conformance_tests, discovery/reference/discovery-service/operator/conformance, docs, notifications/reference/common, notifications/reference/event-aggregation-service, notifications/reference/event-aggregation-service/conformance_tests, notifications/reference/event-consumer-service, notifications/reference/event-consumer-service/conformance_tests, storage/api/conformance_tests, storage/api/examples/python_client, storage/api/filesystem_example, thumbnails/reference/thumbnail-service/tests/e2e); colored (cargo, dev, weak MPL-2.0; user-identity/reference/microsoft-graph-userinfo-service); lightningcss and its 11 per-platform packages (npm, dev, weak MPL-2.0; examples/navigator-cli); pathspec (pypi, dev/runtime, weak MPL-2.0; notifications/reference/common, notifications/reference/event-aggregation-service, notifications/reference/event-consumer-service, storage/api/conformance_tests, storage/api/filesystem_example); smartstring (cargo, runtime, weak MPL-2.0+; storage/reference/storage-service).
  No AGPL, GPL, EPL, CDDL, SSPL, BUSL, Commons-Clause identifier appears in any license expression.
  Copyleft appears only as an alternative in dual licenses: harmony-reflect 1.6.2 ((Apache-2.0 OR MPL-1.1)); r-efi 5.3.0 (MIT OR Apache-2.0 OR LGPL-2.1-or-later); r-efi 6.0.0 (MIT OR Apache-2.0 OR LGPL-2.1-or-later); r-efi 7.2.0 (MIT OR Apache-2.0 OR LGPL-2.1-or-later).

## First-party (excluded from the CSV)

| component | ecosystem | first-party packages (workspace / path members / project roots) |
|---|---|---|
| common/observability | cargo | axum-observability, otel-asserts, otel-tools, protos, testing, tonic-observability |
| common/url-normalizer | cargo | url_normalizer |
| discovery/reference/discovery-service/chart/conformance_tests | pypi | discovery-conformance-tests |
| discovery/reference/discovery-service/operator | cargo | auto-discovery-service |
| discovery/reference/discovery-service/operator/conformance | pypi | discovery-conformance |
| examples/navigator-cli | npm | @storage-navigator/cli |
| examples/navigator-ui | npm | @omniverse/storage-permission-ui, storage-navigator |
| notifications/reference/common | pypi | notification-common |
| notifications/reference/event-aggregation-service | pypi | event-aggregation-service, notification-common |
| notifications/reference/event-aggregation-service/conformance_tests | pypi | event-aggregation-conformance-tests |
| notifications/reference/event-consumer-service | pypi | event-consumer-service, notification-common |
| notifications/reference/event-consumer-service/conformance_tests | pypi | event-consumer-conformance-tests |
| permissions/reference/envoy-auth-extension | cargo | envoy-auth-extension, otel-tools, permission-auth, permission-core, tonic-observability |
| permissions/reference/permission-service | cargo | axum-observability, otel-tools, permission-auth, permission-core, permission-db, permission-service, permission-service-capabilities-proto, permission-service-conformance-test, permission-service-notification-proto, permission-service-proto, permission-service-publishing, permission-smoke-test |
| permissions/reference/permission-ui | npm | permission-ui |
| permissions/reference/storage-permission-ui | npm | @omniverse/storage-permission-ui |
| storage/api/conformance_tests | pypi | omniverse-storageapi-conformance-tests |
| storage/api/filesystem_example | pypi | omniverse-filesystem-storage-service |
| storage/reference/storage-core | cargo | basic-service, boxed-builders, greeter-service, manifest-service, remapper-service, storage-core, storage-core-builder, storage-core-integration-tests, storage-core-protos, storage-core-test, storage-core-types, storage-core-util, traffic-generator |
| storage/reference/storage-service | cargo | storage-core, storage-core-builder, storage-core-protos, storage-core-types, storage-core-util, storage-service, storage-service-grpc, storage-service-metrics, storage-service-permissions, storage-service-protos, storage-service-test, storage-service-util, url_normalizer |
| thumbnails/reference/thumbnail-service | cargo | axum-observability, discovery-proto, notifications-proto, otel-tools, permission-auth, storage-proto, thumbnail-auth, thumbnail-common, thumbnail-conformance-test, thumbnail-convert, thumbnail-image-generation, thumbnail-proto, thumbnail-service, thumbnail-smoke-test, thumbnail-task-worker, tonic-observability |
| user-identity/reference/microsoft-graph-userinfo-service | cargo | microsoft-graph-userinfo-capabilities-proto, microsoft-graph-userinfo-publishing, microsoft-graph-userinfo-service, microsoft-graph-userinfo-smoke-test, userinfo-conformance-test |

**First-party-vendored third-party: `storage/reference/externals/azure-sdk`** - NVIDIA fork of the Azure SDK for Rust
(declared license: MIT). Path/[patch.crates-io] crates in use: azure_core 0.21.0 (storage/reference/storage-core, storage/reference/storage-service); azure_data_cosmos 0.21.1 (storage/reference/storage-service); azure_identity 0.21.0 (storage/reference/storage-core, storage/reference/storage-service); azure_messaging_servicebus 0.21.0 (storage/reference/storage-service); azure_storage 0.21.0 (storage/reference/storage-core, storage/reference/storage-service); azure_storage_blobs 0.21.4 (storage/reference/storage-core, storage/reference/storage-service); azure_svc_blobstorage 0.21.1 (storage/reference/storage-core, storage/reference/storage-service).

CSV extra column `resolution`: `lockfile` or `declared-ranges (uv pip compile, not a lockfile)`.
