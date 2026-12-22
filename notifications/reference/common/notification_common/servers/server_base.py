# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import asyncio
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    # Only for the quoted annotation of access_log_hooks, so this module needs
    # nothing from the access_log package at runtime.
    from notification_common.access_log import AccessLogHooks


class ServerBase(ABC):
    @classmethod
    @abstractmethod
    async def start_server(cls, shutdown_event: asyncio.Event):
        pass

    @classmethod
    def access_log_hooks(cls) -> "AccessLogHooks | None":
        """
        Return the service's access-log hooks, or None for the defaults.

        Override this on the service's ``NotificationServer`` subclass **and**
        on its ``NotificationRestServer`` subclass, returning the same
        ``AccessLogHooks`` object from both, so both transports rename,
        extract, redact, unwind and exclude alike. The default returns
        ``None``, which means the library defaults.

        It is read once per server build: by ``NotificationServer`` when it
        builds the gRPC server and its interceptors, and by
        ``NotificationRestServer.build_middleware_stack``. ``record_rejection``
        also reads it, through ``scope["app"]``, when it writes a record
        itself, and ``start_servers`` reads it at startup, when it checks the
        operation filter against the hooks' ``published_operations``.
        Returning anything that is neither ``None`` nor an ``AccessLogHooks``
        raises ``TypeError`` when the server is built, or at that startup
        check while access logs are on and exactly one operation filter list
        is set.

        :return: The service's hooks, or None for the library defaults
        """
        return None
