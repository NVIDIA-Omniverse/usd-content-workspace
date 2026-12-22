# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The gRPC side of the access log imports no REST module.

``notification_common.access_log`` re-exports ``record_rejection`` lazily, so a
gRPC service that imports the hooks never loads FastAPI, Starlette, uvicorn or
the library's REST package. The test session has already imported all of
those, so each module is imported in a fresh interpreter, which reports what
it loaded. The cold first access of ``record_rejection``, which only a fresh
interpreter reaches, is checked the same way. The handler-side functions and
the operation filter, which both adapters import, load no gRPC module either.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

#: The worktree root, so the fresh interpreter imports this checkout.
REPO_ROOT = Path(__file__).resolve().parents[2]
#: Module name prefixes whose presence means the REST side was loaded.
REST_PREFIXES = ("fastapi", "uvicorn", "starlette", "notification_common.rest")
#: Module name prefixes whose presence means the gRPC side was loaded.
GRPC_PREFIXES = ("grpc", "notification_common.interceptors")
#: Imports one module, then prints the loaded modules under the prefixes passed
#: as a JSON list in the second argument.
REPORT_LOADED_MODULES = """
import importlib, json, sys
importlib.import_module(sys.argv[1])
prefixes = json.loads(sys.argv[2])
print(json.dumps(sorted(
    name for name in sys.modules
    if any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)
)))
"""
#: Takes ``record_rejection`` from the package as the interpreter's first
#: statement, so the package ``__getattr__`` imports the REST adapter cold, then
#: prints whether it got the adapter's function.
REPORT_FIRST_ACCESS = """
from notification_common.access_log import record_rejection
from notification_common.rest.middleware import access_log_middleware
print(record_rejection is access_log_middleware.record_rejection)
"""
#: Upper bound for one fresh interpreter's import, in seconds.
SUBPROCESS_TIMEOUT_SECONDS = 60


def _run_fresh(script, *args):
    """Run ``script`` in a fresh interpreter in this checkout; return its stdout."""
    result = subprocess.run(
        [sys.executable, "-c", script, *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=SUBPROCESS_TIMEOUT_SECONDS,
        check=True,
    )
    return result.stdout


def _modules_loaded_by(module, prefixes):
    """Import ``module`` in a fresh interpreter; return what it loaded of these."""
    return json.loads(_run_fresh(REPORT_LOADED_MODULES, module, json.dumps(prefixes)))


def _rest_modules_loaded_by(module):
    """Import ``module`` in a fresh interpreter; return the REST modules it loaded."""
    return _modules_loaded_by(module, REST_PREFIXES)


class TestImport:
    @pytest.mark.parametrize(
        "module",
        [
            "notification_common.access_log",
            "notification_common.access_log.hooks",
            "notification_common.access_log.records",
            "notification_common.access_log.headers",
            "notification_common.access_log.handler_api",
            "notification_common.access_log.operation_filter",
            "notification_common.interceptors.access_log_interceptor",
            "notification_common.interceptors.access_log_call",
            "notification_common.interceptors.status",
            "notification_common.servers.server_base",
            "notification_common.grpc",
        ],
    )
    def test_grpc_side_loads_no_rest_module(self, module):
        assert _rest_modules_loaded_by(module) == []

    def test_rest_adapter_is_detected_under_every_prefix(self):
        # A positive control: without it, a prefix that never matched would let
        # every case above pass with nothing tested. Each prefix is itself a
        # package that the REST adapter loads.
        assert set(REST_PREFIXES) <= set(
            _rest_modules_loaded_by(
                "notification_common.rest.middleware.access_log_middleware"
            )
        )


class TestTransportFreeImport:
    """
    The handler-side functions and the operation filter load no gRPC module.

    Both transport adapters import them, so they hold no transport code of
    their own (see ``access_log.handler_api`` and ``operation_filter``).
    """

    @pytest.mark.parametrize(
        "module",
        [
            "notification_common.access_log",
            "notification_common.access_log.handler_api",
            "notification_common.access_log.operation_filter",
        ],
    )
    def test_loads_no_grpc_module(self, module):
        assert _modules_loaded_by(module, GRPC_PREFIXES) == []

    def test_grpc_adapter_is_detected_under_every_prefix(self):
        # A positive control for GRPC_PREFIXES, as for REST_PREFIXES above.
        assert set(GRPC_PREFIXES) <= set(
            _modules_loaded_by(
                "notification_common.interceptors.access_log_interceptor",
                GRPC_PREFIXES,
            )
        )


class TestGetattr:
    def test_first_access_in_a_fresh_process_is_the_adapter_function(self):
        assert _run_fresh(REPORT_FIRST_ACCESS).strip() == "True"
