# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""App metadata sourced from pyproject.toml `[tool.app]`.

The lookup is relative to the working directory, so the process must run from
the project root: the image's `WORKDIR /code`, or `uv run` at the repository
root. notification-common's own pyproject reader looks in the working directory
first on the same assumption. Each value is read once per process and cached;
a missing file or key raises on every call, because errors are not cached.
"""

import tomllib
from functools import cache
from pathlib import Path


@cache
def api_version() -> str:
    """The REST API version from pyproject `[tool.app] api_version`.

    The single source for the three consumers of the API version: the mounted
    REST router prefix and the OpenAPI `info.version` (app/rest/rest_server.py),
    and the Discovery capability advertisement (app/main.py).
    """
    pyproject = tomllib.loads(Path("pyproject.toml").read_text())
    return pyproject["tool"]["app"]["api_version"]


@cache
def api_path_prefix() -> str:
    """The `/api/{version}` REST path prefix, derived once from api_version().

    Both the mounted REST router prefix and the advertised Discovery capability
    path derive from this, so they cannot drift.
    """
    return f"/api/{api_version()}"
