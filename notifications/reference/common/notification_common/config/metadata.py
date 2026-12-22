# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import re
from functools import cache
from pathlib import Path

from notification_common.config.common_settings import common_settings
from notification_common.errors.errors import ServerError


@cache
def version_number():
    return _read_pyproject_field("version")


@cache
def project_name():
    return _read_pyproject_field("name")


def telemetry_service_name() -> str:
    """Return the ``service.name`` the process reports in telemetry.

    This is the single source of the value: both the OpenTelemetry resource
    attribute set by ``observability_config`` and the ``service.name`` key of
    the structured (JSON) log lines written by ``logging_config`` read it here.
    It is ``common_settings.service_name`` (env ``OMNI_EVENTS_SERVICE_NAME``)
    when that is set, and otherwise the ``name`` in the service's
    ``pyproject.toml`` (see ``project_name``). An empty or whitespace-only
    setting counts as unset, so it falls back to the project name. The
    override is consumed here and nowhere else, so that traces, metrics, and
    logs always agree.

    The value is for telemetry only. ``project_name()`` stays the identity for
    everything else, and these callers must keep calling it directly rather
    than this function: the service named in permission actions
    (``permissions_client``), which existing permission policies are keyed on;
    the gRPC server's startup log line (``notification_server``); and the
    instrumentation scopes that tracers and meters are created with.
    """
    return common_settings.service_name or project_name()


def _read_pyproject_field(field_name):
    file = open(_pyproject_path(), "r")
    file_contents = file.read()
    file.close()

    match = re.search(rf'{field_name} = "([\s\S]*?)"', file_contents)
    if match is None:
        raise ServerError(f"{field_name} not found in pyproject.toml")
    return match.group(1)


def _pyproject_path():
    # First try to find pyproject.toml in the current working directory
    cwd = Path.cwd()
    pyproject_path = cwd / "pyproject.toml"

    if pyproject_path.exists():
        return str(pyproject_path)

    # If not found, fall back to the package's location
    return str(Path(__file__).parent.parent.parent / "pyproject.toml")
