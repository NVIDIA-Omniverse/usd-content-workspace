# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The health route answers healthy."""


class TestHealthCheck:
    """Tests for the health_check endpoint."""

    def test_returns_healthy_status(self, client):
        response = client.get("/api/v1beta/health")

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "healthy"
