# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Build from the directory that contains conformance_tests/, which also holds
# the LICENSE and ATTRIBUTIONS.md files the image ships:
#   docker build -f conformance_tests/Dockerfile -t event-aggregation-conformance-tests:local .
#
# The runtime stage uses the same distroless base as the service image (the
# Dockerfile next to conformance_tests/), and installs only the packages in
# conformance_tests/uv.lock, which pins every package the service also ships to
# the service's own version.

# ---------------------------------------------------------------------------
# Stage 1 — build the wheel and install it with its locked dependencies
# ---------------------------------------------------------------------------
# Pinned to the base's Python patch release (3.14.10 in 3.14-v4.2.1); bump both together.
FROM python:3.14.10-slim AS builder

WORKDIR /build

# uv decides every package installed into the runtime image, so it is pinned
# to an exact release and installed from PyPI with hash checking: pip rejects
# any wheel whose sha256 is not listed (manylinux x86_64 and aarch64 wheels of
# uv 0.12.5, from PyPI's JSON API). Bump the version and both hashes together.
# It goes under its own prefix, so uv itself does not ship in the image.
RUN printf '%s\n' 'uv==0.12.5 --hash=sha256:3e195ccf1ed60c8bb24a6447ce306441a4181d54b602407e09bc56e963911c15 --hash=sha256:58abfb0f658b39a834307a11223bc170294ea214263b4c99ecc7663720d43544' \
        > /tmp/uv-requirements.txt && \
    pip install --no-cache-dir --require-hashes --prefix /opt/uv \
        -r /tmp/uv-requirements.txt

COPY conformance_tests/pyproject.toml conformance_tests/uv.lock ./
COPY conformance_tests/src/ ./src/

# --locked refuses a uv.lock that no longer matches pyproject.toml. The export
# carries each package's hashes, so the install is hash-checked too. --target
# installs into an empty directory, so the runtime stage gets these packages
# and nothing from the builder's own site-packages (such as pip). The console
# scripts it writes into bin/ point at this stage's interpreter and nothing in
# the image uses them, so they are dropped; the image runs
# `python -m conformance_tests` instead. The bytecode is compiled with the
# runtime path (-s strips /site-packages, -p prepends the path the runtime
# stage copies it to), so tracebacks name source files that exist there.
RUN /opt/uv/bin/uv export --locked --no-dev --no-emit-project > requirements.txt && \
    /opt/uv/bin/uv build --wheel --out-dir /dist && \
    /opt/uv/bin/uv pip install --target /site-packages \
        --require-hashes -r requirements.txt && \
    /opt/uv/bin/uv pip install --target /site-packages --no-deps /dist/*.whl && \
    rm -rf /site-packages/bin && \
    python -m compileall -q -s /site-packages \
        -p /usr/local/lib/python3.14/site-packages /site-packages && \
    mkdir /reports

# ---------------------------------------------------------------------------
# Stage 2 — runtime image, on the service image's distroless base
# ---------------------------------------------------------------------------
FROM nvcr.io/nvidia/distroless/python:3.14-v4.2.1
LABEL org.opencontainers.image.licenses="Apache-2.0"

WORKDIR /app

COPY --from=builder /site-packages /usr/local/lib/python3.14/site-packages
COPY LICENSE ATTRIBUTIONS.md /app/

# Distroless has no shell to create the reports directory at run time, so it
# is copied in, owned by the runtime user so the JUnit report can be written.
COPY --from=builder --chown=1000:1000 /reports /app/reports

ENV PYTHONPATH=/usr/local/lib/python3.14/site-packages

# Run as non-root: UID 1000 is nvs, the distroless image's only user and the
# user the service image runs as. The Helm chart's runAsUser matches. It is
# given numerically so that Kubernetes can verify runAsNonRoot without a
# runAsUser: with a user name, such a pod fails to start.
USER 1000:1000

# Distroless has no shell, so Python is invoked directly. The default CMD
# waits for the service's health endpoint and then runs the suite; arguments
# passed to `docker run` replace it and go to pytest (add --wait-for-service
# to keep the wait).
ENTRYPOINT ["python", "-um", "conformance_tests"]
CMD ["--wait-for-service"]
