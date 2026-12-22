# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# Pinned to the base's Python patch release (3.14.10 in 3.14-v4.2.1); bump both together.
FROM --platform=linux/amd64 python:3.14.10-slim as builder

WORKDIR /code

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
COPY ./pyproject.toml ./uv.lock /code/
# notification-common is locked as the sibling ../common directory, which is
# outside this folder's build context. Pass it as a named build context:
#   docker build --build-context common=../common .
COPY --from=common . /common/

# The runtime packages go into an empty --target directory, so the image gets
# exactly the locked set and nothing from this stage's own site-packages (such
# as pip). The console scripts uv writes into bin/ point at this stage's
# interpreter and nothing runs them, so they are dropped. The bytecode is
# compiled with the runtime path (-s strips /site-packages, -p prepends the
# path the runtime stage copies it to), so tracebacks name files that exist.
RUN uv export --no-dev --locked --no-emit-project > requirements.txt && \
    uv pip install --target /site-packages --no-deps packaging -r requirements.txt && \
    rm -rf /site-packages/bin && \
    python -m compileall -q -s /site-packages \
        -p /usr/local/lib/python3.14/site-packages /site-packages

################################################################################
######################### Production Distroless Stage ##########################
################################################################################

FROM nvcr.io/nvidia/distroless/python:3.14-v4.2.1
LABEL org.opencontainers.image.licenses="Apache-2.0"

WORKDIR /code

# Copy Python packages from builder stage
COPY --from=builder /site-packages /usr/local/lib/python3.14/site-packages

# Copy application code
COPY . /code

# Set PYTHONPATH to ensure packages are found
ENV PYTHONPATH=/usr/local/lib/python3.14/site-packages

# Run as non-root user
USER nvs

# Distroless has no shell, so we directly invoke Python
ENTRYPOINT ["python", "-um", "app.main"]
