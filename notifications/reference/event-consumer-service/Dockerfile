# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# The builder is pinned to the base's Python patch release (3.14.10 in
# 3.14-v4.2.1); bump both together.
FROM --platform=linux/amd64 python:3.14.10-slim as builder

WORKDIR /code

# uv decides every package installed into the runtime image, so it is pinned
# to an exact release and installed from PyPI with hash checking: pip rejects
# any wheel whose sha256 is not listed (manylinux x86_64 and aarch64 wheels of
# uv 0.12.5, from PyPI's JSON API). Bump the version and both hashes together.
# It goes under its own prefix, not the site-packages the runtime stage copies,
# so uv itself does not ship in the production image; /opt/uv/bin/uv is the
# wheel's native binary and needs no PYTHONPATH.
RUN printf '%s\n' 'uv==0.12.5 --hash=sha256:3e195ccf1ed60c8bb24a6447ce306441a4181d54b602407e09bc56e963911c15 --hash=sha256:58abfb0f658b39a834307a11223bc170294ea214263b4c99ecc7663720d43544' \
        > /tmp/uv-requirements.txt && \
    pip install --no-cache-dir --require-hashes --prefix /opt/uv \
        -r /tmp/uv-requirements.txt
COPY ./pyproject.toml ./uv.lock /code/
# notification-common is locked as the sibling ../common directory, which is
# outside this folder's build context. Pass it as a named build context:
#   docker build --build-context common=../common .
COPY --from=common . /common/

# --locked, not --frozen: the export refuses a uv.lock that no longer matches
# pyproject.toml, so a dependency edit committed without its lock fails the
# image build instead of shipping the old dependency set. The packages go into a
# directory of their own rather than the builder's site-packages,
# so the runtime stage copies exactly the locked runtime closure (the one
# ATTRIBUTIONS.md lists) and not the builder image's own pip. Their console
# scripts under bin/ are dropped, as they were before: the image runs Python
# directly. Bytecode is compiled with the runtime path recorded, so tracebacks
# can show source lines.
RUN /opt/uv/bin/uv export --no-dev --locked --no-emit-project > requirements.txt && \
    /opt/uv/bin/uv pip install --target /site-packages --no-deps packaging -r requirements.txt && \
    rm -rf /site-packages/bin && \
    python -m compileall -q -j 0 -s /site-packages \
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
