# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from notification_common.rest.notification_rest_server import NotificationRestServer


class TestAddSecuritySchemes:
    """Tests for add_security_schemes method."""

    def test_adds_security_schemes_to_empty_schema(self):
        """Test that security schemes are added to an empty schema."""
        openapi_schema = {}

        NotificationRestServer.add_security_schemes(openapi_schema)

        assert "components" in openapi_schema
        assert "securitySchemes" in openapi_schema["components"]
        assert "BearerAuth" in openapi_schema["components"]["securitySchemes"]

    def test_adds_bearer_auth_with_correct_structure(self):
        """Test that BearerAuth has the correct structure."""
        openapi_schema = {}

        NotificationRestServer.add_security_schemes(openapi_schema)

        bearer_auth = openapi_schema["components"]["securitySchemes"]["BearerAuth"]
        assert bearer_auth["type"] == "http"
        assert bearer_auth["scheme"] == "bearer"
        assert bearer_auth["bearerFormat"] == "JWT"
        assert "description" in bearer_auth

    def test_does_not_overwrite_existing_components(self):
        """Test that existing components are preserved."""
        openapi_schema = {
            "components": {"schemas": {"ExistingSchema": {"type": "object"}}}
        }

        NotificationRestServer.add_security_schemes(openapi_schema)

        assert "schemas" in openapi_schema["components"]
        assert "ExistingSchema" in openapi_schema["components"]["schemas"]
        assert "securitySchemes" in openapi_schema["components"]

    def test_does_not_overwrite_existing_security_schemes(self):
        """Test that existing security schemes are preserved."""
        openapi_schema = {
            "components": {"securitySchemes": {"ApiKeyAuth": {"type": "apiKey"}}}
        }

        NotificationRestServer.add_security_schemes(openapi_schema)

        assert "ApiKeyAuth" in openapi_schema["components"]["securitySchemes"]
        assert "BearerAuth" in openapi_schema["components"]["securitySchemes"]


class TestGetStandardErrorResponses:
    """Tests for get_standard_error_responses method."""

    def test_returns_dict(self):
        """Test that method returns a dictionary."""
        result = NotificationRestServer.get_standard_error_responses()

        assert isinstance(result, dict)

    def test_includes_all_standard_status_codes(self):
        """Test that all standard error status codes are included."""
        result = NotificationRestServer.get_standard_error_responses()

        assert 401 in result
        assert 403 in result
        assert 500 in result
        assert 429 in result

    def test_each_response_has_description(self):
        """Test that each response has a description."""
        result = NotificationRestServer.get_standard_error_responses()

        for status_code, response in result.items():
            assert "description" in response
            assert isinstance(response["description"], str)
            assert len(response["description"]) > 0

    def test_each_response_has_content_schema(self):
        """Test that each response has content with schema."""
        result = NotificationRestServer.get_standard_error_responses()

        for status_code, response in result.items():
            assert "content" in response
            assert "application/json" in response["content"]
            assert "schema" in response["content"]["application/json"]

    def test_401_description_mentions_authentication(self):
        """Test that 401 descriptions mention authentication."""
        result = NotificationRestServer.get_standard_error_responses()

        assert "authentication" in result[401]["description"].lower()

    def test_403_description_mentions_permission(self):
        """Test that 403 descriptions mention permission."""
        result = NotificationRestServer.get_standard_error_responses()

        assert "permission" in result[403]["description"].lower()

    def test_429_description_mentions_rate_limit(self):
        """Test that 429 description mentions rate limit."""
        result = NotificationRestServer.get_standard_error_responses()

        assert "rate limit" in result[429]["description"].lower()

    def test_500_description_mentions_server_error(self):
        """Test that 500 description mentions server error."""
        result = NotificationRestServer.get_standard_error_responses()

        assert "server error" in result[500]["description"].lower()


class TestErrorResponse:
    """Tests for ErrorResponse model."""

    def test_error_response_has_detail_field(self):
        """Test that ErrorResponse model has detail field."""
        from notification_common.rest.notification_rest_server import ErrorResponse

        error = ErrorResponse(detail="Test error message")

        assert error.detail == "Test error message"

    def test_error_response_has_max_length_constraint(self):
        """Test that ErrorResponse has max_length constraint on detail."""
        from notification_common.rest.notification_rest_server import ErrorResponse
        from pydantic import ValidationError

        # This should work - at the limit
        error = ErrorResponse(detail="x" * 1024)
        assert error.detail == "x" * 1024

        # This should fail - exceeds max_length
        with pytest.raises(ValidationError, match="String should have at most"):
            ErrorResponse(detail="x" * 2000)
