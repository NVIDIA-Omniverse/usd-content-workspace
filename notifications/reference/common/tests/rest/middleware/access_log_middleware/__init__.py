# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
REST access records, through the whole ``create_app`` stack.

Most tests drive a ``create_app`` application with ``TestClient``. What a
``TestClient`` cannot produce or show -- a ``send`` that fails at the response
start or mid-stream, a task cancelled before or during a response, the exact
``receive`` callable the application is given, and the access-log state left
in the scope after a request -- is driven by calling the application's ASGI
interface directly (``AsgiHarness``).
"""
