# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Wait for the Event Consumer Service to be ready before running tests.

Polls the health endpoint (GET /api/v1beta/health -> {"status": "healthy"}) until
it answers with a non-error status. The endpoint is CONFORMANCE_HEALTH_ENDPOINT
when set, else CONFORMANCE_REST_ENDPOINT + /api/v1beta/health; an endpoint with
no scheme is taken as http://, as curl does.
"""

import os
import sys
import time

import httpx

HEALTH_PATH = "/api/v1beta/health"
MAX_ATTEMPTS = 60
SLEEP_SECONDS = 3
REQUEST_TIMEOUT_SECONDS = 5.0


def health_endpoint() -> str:
    """Return the health endpoint the wait polls."""
    endpoint = os.environ.get("CONFORMANCE_HEALTH_ENDPOINT", "")
    if not endpoint:
        rest_base = os.environ.get("CONFORMANCE_REST_ENDPOINT", "")
        endpoint = f"{rest_base or 'http://localhost:8000'}{HEALTH_PATH}"
    if "://" not in endpoint:
        endpoint = f"http://{endpoint}"
    return endpoint


def _is_ready(endpoint: str) -> bool:
    try:
        response = httpx.get(endpoint, timeout=REQUEST_TIMEOUT_SECONDS)
    except httpx.HTTPError:
        return False
    return response.status_code < 400


def wait_for_service() -> bool:
    """Poll the health endpoint; return whether the service became ready."""
    endpoint = health_endpoint()
    print(f"Waiting for Event Consumer Service at {endpoint} ...", flush=True)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        if _is_ready(endpoint):
            print(f"Service is ready (attempt {attempt}/{MAX_ATTEMPTS}).", flush=True)
            return True
        print(
            f"  Attempt {attempt}/{MAX_ATTEMPTS}: not ready yet. "
            f"Retrying in {SLEEP_SECONDS}s ...",
            flush=True,
        )
        if attempt < MAX_ATTEMPTS:
            time.sleep(SLEEP_SECONDS)
    print(
        f"ERROR: Service at {endpoint} did not become ready after "
        f"{MAX_ATTEMPTS} attempts.",
        file=sys.stderr,
        flush=True,
    )
    return False
