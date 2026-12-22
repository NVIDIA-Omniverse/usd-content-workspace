# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
The gRPC access log, end to end on a real ``grpc.aio`` server, and its helpers.

The server's interceptors come from the real ``get_interceptors``, so the
records show what the access-log pair sees around the exception and
authentication interceptors. The handlers take and return raw bytes, so no
protobuf stubs are needed. The exits a real server does not reach on demand
(a failing call setup, an unreadable context) are tested on the helpers.
"""
