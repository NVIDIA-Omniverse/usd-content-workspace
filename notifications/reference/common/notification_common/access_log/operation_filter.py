# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The access-log operation filter: which calls are logged, and its startup check.

An operator narrows the access log to selected operations with one of two
lists of reported operation names, ``common_settings.access_log_include_operations``
(env ``OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS``) or
``common_settings.access_log_exclude_operations`` (env
``OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS``). ``keeps`` is the rule both
transport adapters apply once, when a call starts: a dropped call is handled
exactly like an excluded one, with no access-log state, so none of its records
is ever written, on any exit path. ``check_operation_filter`` is the startup
check of the two lists.

This module imports only the settings and ``access_log.hooks``, so it loads no
REST or gRPC module.
"""

from notification_common.access_log.hooks import (
    AccessLogHooks,
    resolve_access_log_hooks,
)
from notification_common.config.common_settings import common_settings

_INCLUDE_ENV = "OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS"
_EXCLUDE_ENV = "OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS"


def keeps(operation: str | None) -> bool:
    """
    Return whether the operation filter keeps a call of an operation.

    A call with no operation (one that matched no business endpoint) is always
    kept. With the include list set, a call is kept only when its operation is
    in that list; with the exclude list set, it is kept unless its operation is
    in that list; with both empty, every call is kept. Matching is exact, so it
    is case-sensitive. The lists are read from ``common_settings`` on every
    call and never cached. Both lists set, which ``check_operation_filter``
    refuses at startup, applies both rules.

    :param operation: The call's reported operation name, or None
    :return: True when the call's records are written, False when it is dropped
    """
    if operation is None:
        return True
    include = common_settings.access_log_include_operations
    if include and operation not in include:
        return False
    return operation not in common_settings.access_log_exclude_operations


def check_operation_filter(*hooks: AccessLogHooks | None) -> None:
    """
    Refuse an operation filter that the service cannot apply.

    ``start_servers`` calls it at startup, after logging is configured and
    before anything connects, with the hooks that each of the service's servers
    returns from ``access_log_hooks()``; it logs the error and re-raises, so
    the service refuses to start. A service's own tests can call it directly,
    after setting the two lists on ``common_settings``.

    It checks nothing while ``common_settings.access_log_enabled`` is off, or
    while both lists are empty. Otherwise it raises ``ValueError`` when:

    - both lists are set: ``"OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS and
      OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS are both set; set at most one of
      them"``;
    - the set list names an operation that is not in the union of every
      argument's ``AccessLogHooks.published_operations``:
      ``"OMNI_EVENTS_ACCESS_LOG_<INCLUDE|EXCLUDE>_OPERATIONS names operations
      this service does not publish: 'x', 'y'. Published operations: a, b, c"``,
      with every unknown entry quoted, in configuration order, and the published
      names sorted. With an empty union, the tail reads ``"Published
      operations: none (the service's AccessLogHooks.published_operations is
      empty)"``. Infrastructure and discovery endpoints have no operation, so
      naming one is refused this way too.

    :param hooks: What each server's ``access_log_hooks()`` returned; ``None``
        means the library defaults, which publish no operation
    :raises ValueError: As above
    :raises TypeError: If an argument is neither ``None`` nor an
        ``AccessLogHooks``, checked only while access logs are on and exactly
        one list is set (both set raises the ``ValueError`` first)
    """
    if not common_settings.access_log_enabled:
        return
    include = common_settings.access_log_include_operations
    exclude = common_settings.access_log_exclude_operations
    if not include and not exclude:
        return
    if include and exclude:
        raise ValueError(
            f"{_INCLUDE_ENV} and {_EXCLUDE_ENV} are both set; set at most one of "
            "them"
        )

    env, names = (_INCLUDE_ENV, include) if include else (_EXCLUDE_ENV, exclude)
    published: set[str] = set()
    for value in hooks:
        published |= resolve_access_log_hooks(value).published_operations
    unknown = [name for name in names if name not in published]
    if not unknown:
        return
    if published:
        tail = ", ".join(sorted(published))
    else:
        tail = "none (the service's AccessLogHooks.published_operations is empty)"
    raise ValueError(
        f"{env} names operations this service does not publish: "
        f"{', '.join(repr(name) for name in unknown)}. Published operations: {tail}"
    )
