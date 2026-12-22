# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Build from the directory that contains conformance_tests/ (the service's own
# folder), so the image can ship the same license and attribution files as the
# service image:
#   docker build -f conformance_tests/Dockerfile -t event-consumer-conformance-tests:local .
#
# Mirrors the service Dockerfile: dependencies are installed in a builder stage
# and their site-packages copied onto the same distroless runtime base.

# The builder is pinned to the base's Python patch release (3.14.10 in
# 3.14-v4.2.1); bump both together.
FROM python:3.14.10-slim AS builder

WORKDIR /build

# uv decides every package installed into the runtime image, so it is pinned
# to an exact release and installed from PyPI with hash checking (see the
# service Dockerfile). It goes under its own prefix, not the site-packages the
# runtime stage copies, so uv itself does not ship in the image.
RUN printf '%s\n' 'uv==0.12.5 --hash=sha256:3e195ccf1ed60c8bb24a6447ce306441a4181d54b602407e09bc56e963911c15 --hash=sha256:58abfb0f658b39a834307a11223bc170294ea214263b4c99ecc7663720d43544' \
        > /tmp/uv-requirements.txt && \
    pip install --no-cache-dir --require-hashes --prefix /opt/uv \
        -r /tmp/uv-requirements.txt

COPY conformance_tests/pyproject.toml conformance_tests/uv.lock ./
COPY conformance_tests/src/ ./src/

# Dependencies come from uv.lock, hash-checked; --locked refuses a lock that no
# longer matches pyproject.toml. The suite itself is installed from its wheel
# without dependencies, so nothing outside the lock is installed. Everything goes
# into a directory of its own rather than the builder's site-packages, so the
# builder's pip does not ship; the console scripts it collects under bin/ are
# dropped, since the image runs the suite with python -m. Bytecode is compiled with the runtime path
# recorded, so tracebacks can show source lines.
RUN /opt/uv/bin/uv export --no-dev --locked --no-emit-project > requirements.txt && \
    /opt/uv/bin/uv pip install --target /site-packages --require-hashes \
        -r requirements.txt && \
    /opt/uv/bin/uv build --wheel --out-dir /dist && \
    /opt/uv/bin/uv pip install --target /site-packages --no-deps /dist/*.whl && \
    rm -rf /site-packages/bin && \
    python -m compileall -q -j 0 -s /site-packages \
        -p /usr/local/lib/python3.14/site-packages /site-packages && \
    mkdir -p /reports

################################################################################
######################### Production Distroless Stage ##########################
################################################################################

FROM nvcr.io/nvidia/distroless/python:3.14-v4.2.1
LABEL org.opencontainers.image.licenses="Apache-2.0"

WORKDIR /app

COPY --from=builder /site-packages /usr/local/lib/python3.14/site-packages

# The license and third-party attributions the service image ships.
# ATTRIBUTIONS.md covers every package installed here, pytest included.
COPY LICENSE ATTRIBUTIONS.md ./

# Test results are written to /app/reports; the distroless base has no shell to
# create it at run time, so it is copied in already owned by the runtime user.
COPY --from=builder --chown=1000:1000 /reports ./reports

ENV PYTHONPATH=/usr/local/lib/python3.14/site-packages

# Default environment (override via docker run -e or Helm values)
ENV CONFORMANCE_GRPC_ENDPOINT=localhost:50052
ENV CONFORMANCE_REST_ENDPOINT=http://localhost:8000
ENV CONFORMANCE_AUTH_TOKEN=""
ENV CONFORMANCE_AUTH_REQUIRED=false
ENV CONFORMANCE_STREAM_TIMEOUT=10.0
ENV CONFORMANCE_REQUEST_TIMEOUT=30.0

# Run as the base image's non-root nvs user. It is given by number so that a
# Kubernetes runAsNonRoot check can verify it without a runAsUser; the Helm
# chart's securityContext uses the same UID and GID.
USER 1000:1000

# Distroless has no shell, so Python is invoked directly. Arguments after the
# image name replace CMD and are passed to pytest; keep --wait-for-service in
# them to still wait for the service first.
ENTRYPOINT ["python", "-um", "conformance_tests"]
CMD ["--wait-for-service", "--log-level=INFO"]
