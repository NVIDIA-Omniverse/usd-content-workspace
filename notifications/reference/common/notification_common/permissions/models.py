# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from enum import Enum
from typing import Any, Dict, List

from pydantic import BaseModel, Field, ConfigDict

from notification_common.errors.errors import AuthenticationError, AuthorizationError


class PermissionClientError(Exception):
    """
    Base class for all permission client related errors.

    This class is message-safe (see
    ``notification_common.observability.safe_exceptions``): nc's telemetry
    renders its text. nc raises it with fixed texts, or with the locations and
    pydantic messages of a response that failed validation, never with the
    response itself, a token or a URL, and a raiser must keep it that way.
    """


class PermissionInvocationError(PermissionClientError):
    """Raised when the permission service invocation fails."""


class PermissionResponseError(PermissionClientError):
    """Raised when the permission service response is invalid."""


class PermissionAuthenticationError(AuthenticationError):
    """Raised when the permission service returns a 401 error."""


class PermissionAuthorizationError(AuthorizationError):
    """Raised when the permission service returns a 403 error."""


class AuthorizationDecision(str, Enum):
    DENY = "deny"
    ALLOW = "allow"
    SKIP = "skip"


class Action(BaseModel):
    """An action to be authorized."""

    service: str
    name: str


class Resource(BaseModel):
    """
    A resource to be authorized against.

    ``repr()`` and ``str()`` withhold ``id`` and ``data``: a resource id can be
    a storage path that names a user, and ``data`` is arbitrary content. Both
    are still serialized, compared and hashed.
    """

    id: str = Field(repr=False)
    type: str
    data: Dict[str, Any] | None = Field(default=None, repr=False)

    # make model hashable so we use it in a function signature annotated with @lru_cache
    model_config = ConfigDict(frozen=True)


class Principal(BaseModel):
    """
    The principal requesting authorization.

    ``repr()`` and ``str()`` withhold ``sub`` and ``info``: nc cannot prove
    that the configured principal claim is opaque, and ``info`` can hold
    profile data. Both are still serialized.
    """

    sub: str = Field(repr=False)
    info: Dict[str, Any] | None = Field(default=None, repr=False)


class AuthorizationRequestBase(BaseModel):
    """
    The bearer token of a request to the permission service.

    ``repr()`` and ``str()`` withhold ``token``: whoever obtains it can present
    it as the user until it expires. It reaches the permission service only in
    the ``Authorization`` header, never in the request body.
    """

    token: str = Field(repr=False)


class AuthorizationRequest(AuthorizationRequestBase):
    """
    A request to authorize a single action.

    ``repr()`` and ``str()`` withhold ``token`` (see
    ``AuthorizationRequestBase``) and ``context``, whose content is arbitrary,
    as well as the withheld fields of ``principal`` and ``resource``.
    """

    action: Action
    principal: Principal | None = None
    resource: Resource | None = None
    context: Dict[str, Any] | None = Field(default=None, repr=False)


class AuthorizationResponse(BaseModel):
    """
    Response from an authorization request.

    ``repr()`` and ``str()`` withhold ``reason``: it is free text from the
    permission service, which nc cannot vouch for. It is still deserialized.
    """

    decision: AuthorizationDecision
    reason: str | None = Field(default=None, repr=False)


class AuthorizationBatch(BaseModel):
    """
    A batch of actions to authorize.

    ``repr()`` and ``str()`` withhold ``context``, whose content is arbitrary,
    as well as the withheld fields of ``principal`` and ``resource``.
    """

    principal: Principal | None = None
    actions: List[Action]
    resource: Resource | None = None
    context: Dict[str, Any] | None = Field(default=None, repr=False)


class AuthorizationBatchCondition(str, Enum):
    """Condition for batch authorization."""

    AND = "and"
    OR = "or"


class AuthorizationBatchRequest(AuthorizationRequestBase):
    """
    Request to authorize multiple actions.

    ``repr()`` and ``str()`` withhold ``token`` (see
    ``AuthorizationRequestBase``) and the withheld fields of each batch.
    """

    batches: List[AuthorizationBatch]
    condition: AuthorizationBatchCondition = Field(
        default=AuthorizationBatchCondition.AND
    )


class AuthorizationBatchResponse(BaseModel):
    """Response from a batch authorization request."""

    summary: AuthorizationResponse | None = None
    decisions: List[Dict[str, AuthorizationResponse]]
