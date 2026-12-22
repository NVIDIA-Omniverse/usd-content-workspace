<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Documentation

Read the [usd-content-workspace documentation](index.rst) here or return to the [repository README](../README.md).

## Getting Started

- [Overview](overview/content_services.md) explains how applications use Omniverse Content Services.
- [Capabilities](getting_started/choosing_components.md) helps you choose services for your workflow.
- [Repo layout](overview/components.md) links to the contracts, reference implementations and tests. See [Service versions](overview/service_versions.md) for package identifiers and [Source and releases](overview/source_and_releases.md) for provenance.
- [Quickstart](getting_started/quickstart.rst)
  - [Build an Executable](getting_started/local.md) walks you through a prerequisite check and four prompts for building and testing a local host with a coding agent.
  - [Local Developer Deployment](getting_started/dev-cluster.md)
    - [Test with curl](getting_started/connect.md)
    - [Testing in Kit](getting_started/developer/kit-testing.md)
    - [Test the core on kind (optional)](getting_started/full/lab.md)
  - [Full Deployment](getting_started/deploy.md)
    - [Build the service images](getting_started/full/build.md)
    - [Storage Service](getting_started/full/storage.md)
    - [Notification Services](getting_started/full/notifications.md)
    - [Discovery Service](getting_started/full/discovery.md)
    - [Ingress Access](getting_started/full/ingress.md)
    - [Authentication](getting_started/full/authentication.md)
    - [User Info Service](getting_started/full/userinfo.md)
    - [Permissions Service](getting_started/full/permissions.md)
    - [Storage Navigator](getting_started/full/navigator.md)
    - [USD Search (experimental)](getting_started/full/usd-search.md)
    - [Thumbnail Service](getting_started/full/thumbnails.md)
    - [Build and verify Live Edit](getting_started/full/live-edit.md)
    - [Test with curl](getting_started/full/test-with-curl.md)
    - [Testing in Kit](getting_started/full/kit-testing.md)
    - [Run integration tests](getting_started/full/integration-tests.md)
- [Customize](getting_started/customize.rst)
  - [Storage API](getting_started/implement.md)
  - [Discovery API](getting_started/discovery.md)
  - [Permissions API](getting_started/permissions.md)
  - [User Info API](getting_started/user-identity.md)
  - [Metadata API](getting_started/metadata.md)
  - [Notifications API](getting_started/notifications.md)
  - [Thumbnails API](getting_started/thumbnails.md)

After either Kubernetes deployment, use **Test with curl** to verify Discovery and file access without Kit or Navigator.

## AI coding agents

[Ask a coding agent](agents.md) to help select services, connect a client, troubleshoot a deployment or test an adapter.

## Troubleshooting

Use the [deployment troubleshooting guide](getting_started/full/troubleshooting.md) for build errors, image loading, cluster access and API failures. For the local adapter, start with [client port checks](getting_started/developer/requirements.md#reserve-client-ports).

## Licenses

See the [third-party dependency license inventory](licenses/third-party-dependencies.md).

## Build the HTML guide

From the repository root, use uv with Python 3.12 to install the [documentation dependencies](requirements.txt) into a dedicated virtual environment. The pinned Sphinx version requires Python 3.11 or later.

```bash
# Run in a Bash terminal.
uv venv --python 3.12 docs/.venv
uv pip install --python docs/.venv/bin/python -r docs/requirements.txt
docs/.venv/bin/python -m sphinx -b html -n -W docs docs/_build/html
```

Expect `build succeeded`. Open `docs/_build/html/index.html` to review the result. For `No matching distribution found for Sphinx==8.2.3`, check the Python version and package index. For a missing link or anchor, fix the target in the source page named in the warning and rebuild.
