# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from notification_common.grpc.notification_server import NotificationServer
from notification_common.rest.notification_rest_server import NotificationRestServer
from notification_common.servers.server_base import ServerBase


class TestAccessLogHooks:
    """``access_log_hooks`` is the one registration point of a service's hooks."""

    def test_default_is_none_for_the_library_defaults(self):
        assert ServerBase.access_log_hooks() is None

    def test_both_server_classes_inherit_it(self):
        assert (
            NotificationServer.access_log_hooks.__func__,
            NotificationRestServer.access_log_hooks.__func__,
        ) == (
            ServerBase.access_log_hooks.__func__,
            ServerBase.access_log_hooks.__func__,
        )
