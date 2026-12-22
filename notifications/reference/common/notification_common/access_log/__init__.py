# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
API access logs for the gRPC server and the REST app.

With ``common_settings.access_log_enabled`` on (env
OMNI_EVENTS_ACCESS_LOG_ENABLED), every business REST request and gRPC call
writes access records to stdout, one JSON line each,
``{"type": "access", "access": {...}}``, following the platform access-log
specification. Health, docs, OpenAPI, reflection and capability-discovery
calls write none (see ``ACCESS_LOG_EXCLUDED_PATHS``,
``ACCESS_LOG_EXCLUDED_METHODS`` and ``ACCESS_LOG_EXCLUDED_METHOD_PREFIXES`` in
``config.observability_config``). An operator can narrow the records to
selected operations with the operation filter (env
OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS or
OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS; see ``operation_filter``), which
keeps or drops each call with all of its records.

The public names a service uses are:

- ``AccessLogHooks``, returned from ``access_log_hooks()`` on both server
  classes, to rename operations, extract or redact ``request.params``, unwind
  a list operation into one record per item (capped by its ``item_limits``
  entry), exclude further non-business paths and methods, and publish the
  service's operation names for the operation filter;
- ``ParamsExtractor`` and ``ParamsInput``, the type of a per-operation params
  extractor (which returns a mapping, or a sequence of mappings to unwind)
  and its argument;
- ``check_operation_filter``, the startup check of the operation filter that
  ``start_servers`` runs, for a service's own refusal tests;
- ``record_rejection``, for a service's own REST middleware that answers a
  request itself;
- ``set_response_detail``, for a handler to add its own ``response.detail``
  keys to its call's combined records, or each item's own outcome to an
  unwound call's item records;
- ``record_request_message``, for a gRPC client- or bidirectional-streaming
  handler to write a request-message record for a message it received;
- ``written_length``, the length a ``str`` value takes in a written record,
  measured exactly as the record writer writes it, for a service's own
  bounds on what it adds to a record.

The transport adapters are ``interceptors.access_log_interceptor`` (gRPC) and
``rest.middleware.access_log_middleware`` (REST).

``record_rejection`` is re-exported lazily: it lives in the REST adapter, whose
package loads the REST server, FastAPI and uvicorn, so this package imports it
only on first access. Importing this package or its ``hooks``, ``records``,
``headers``, ``handler_api`` and ``operation_filter`` modules, as the gRPC
interceptors do, therefore loads no REST module.
"""

from typing import TYPE_CHECKING, Any

from notification_common.access_log.handler_api import (
    record_request_message,
    set_response_detail,
)
from notification_common.access_log.hooks import (
    AccessLogHooks,
    ParamsExtractor,
    ParamsInput,
)
from notification_common.access_log.operation_filter import check_operation_filter
from notification_common.access_log.records import written_length

if TYPE_CHECKING:
    from notification_common.rest.middleware.access_log_middleware import (
        record_rejection,
    )

__all__ = [
    "AccessLogHooks",
    "ParamsExtractor",
    "ParamsInput",
    "check_operation_filter",
    "record_rejection",
    "record_request_message",
    "set_response_detail",
    "written_length",
]


def __getattr__(name: str) -> Any:
    """
    Import ``record_rejection`` from the REST adapter on its first access.

    The import is deferred to keep the REST server, FastAPI and uvicorn off the
    gRPC import path, which imports this package for ``hooks``. Deferring it also
    removes the import-order constraint an eager import had: ``hooks`` had to be
    imported before the REST adapter. Once imported, the name is cached in the
    module's globals, so later accesses do not come here.

    :param name: The attribute name
    :return: ``record_rejection``
    :raises AttributeError: For any other name
    """
    if name == "record_rejection":
        from notification_common.rest.middleware.access_log_middleware import (
            record_rejection,
        )

        globals()["record_rejection"] = record_rejection
        return record_rejection
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """Return the module's names, including the lazily imported ones."""
    return sorted(set(globals()) | set(__all__))
