<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Building the Event Consumer Service

This guide describes how to build and run the Event Consumer Service from source, without access to NVIDIA-internal package registries. The supported path is a from-source build with `uv`; the last section explains the limits of the published `Dockerfile`.

## Prerequisites

- Install `uv`: https://docs.astral.sh/uv/getting-started/installation/
- To start the service, a reachable RabbitMQ broker. For local use, run the `-management` image in Docker, publishing the AMQP port and the management API port; the service reads that API only if you turn on its management API switch (below):

  ```bash
  docker run -d -p 5672:5672 -p 15672:15672 rabbitmq:4.1.3-management
  ```

## Building from source

Run these commands from this folder (`notifications/reference/event-consumer-service`).

Install the dependencies into a virtual environment:

```bash
uv sync
```

Start the service. It connects to RabbitMQ at `OMNI_EVENTS_RABBITMQ_URI`, which defaults to `amqp://127.0.0.1:5672` (the broker above); set it to point anywhere else:

```bash
uv run start
```

By default the service does not use the broker's management API. To try the mode in which a durable-queue filter update replaces the queue's whole filter set, read from the broker, turn on `OMNI_EVENTS_RABBITMQ_MANAGEMENT_ENABLED`. The service then refuses to start without the management API base URL and a management credential. Against the local broker above, its default `guest` user serves:

```bash
export OMNI_EVENTS_RABBITMQ_MANAGEMENT_ENABLED=true
export OMNI_EVENTS_RABBITMQ_MANAGEMENT_URL=http://127.0.0.1:15672
export OMNI_EVENTS_RABBITMQ_MANAGEMENT_USERNAME=guest
export OMNI_EVENTS_RABBITMQ_MANAGEMENT_PASSWORD=guest
uv run start
```

A deployment uses a dedicated read-only user instead. The operator guide's Broker page ("Service access to the management API") describes the switch and the user, and its Configuration page lists the other settings.

Optionally, run the test suite to verify the build. It does not need a broker:

```bash
uv run test
```

### Dependency resolution

The published source is externally resolvable and depends on no NVIDIA-internal package registry:

- The first-party `notification-common` dependency resolves from the sibling `../common` directory (`notifications/reference/common` in this repository), not from an internal PyPI index, so build from a checkout of the whole repository.
- The build uses whatever version of `notification-common` is checked out in `../common`. uv ignores the `notification-common==X.Y.Z` pin in `pyproject.toml` for a path source, so the pin records the version this service was released against rather than enforcing it.
- `uv.lock` is published. It pins every dependency to the version this service release was built and tested with, resolved from public PyPI, and records `notification-common` as the `../common` directory at the version the release pins. `uv sync --locked` installs exactly that set.
- If `../common` holds a different `notification-common` version than the lock records, `uv lock --check` reports the lock as out of date; `uv sync` (without `--locked`) re-locks against the checked-out `../common`.
- Every third-party dependency resolves from public PyPI.

## Building with Docker

Build the image from this folder, passing the sibling `../common` directory as a named build context (the published `Dockerfile` copies it in from there, because it lies outside this folder's build context):

```bash
docker build --build-context common=../common -t event-consumer-service .
```

The build installs the dependencies from the published `uv.lock` with `uv export --locked`, which refuses a lock that no longer matches `pyproject.toml`, so the image carries the same versions as the `uv` path above, and installs `notification-common` from `../common`. Named build contexts need BuildKit (the default builder in current Docker releases).

The production stage builds on the `nvcr.io/nvidia/distroless/python` base image, which is publicly pullable.
