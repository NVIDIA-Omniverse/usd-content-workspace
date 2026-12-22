# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from notification_common.permissions.models import (
    Action,
    AuthorizationBatch,
    AuthorizationBatchRequest,
    AuthorizationDecision,
    AuthorizationRequest,
    AuthorizationResponse,
    Principal,
    Resource,
)

#: The values a permission model must never render.
SENTINEL_TOKEN = "SENTINEL-TOKEN"
SENTINEL_RESOURCE_ID = "/users/SENTINEL-NAME/x.usd"
SENTINEL_SUB = "SENTINEL-SUB"
SENTINEL_EMAIL = "SENTINEL@x"
SENTINEL_DATA = "SENTINEL-DATA"
SENTINEL_CONTEXT = "SENTINEL-CONTEXT"
SENTINEL_REASON = "SENTINEL-REASON"
SENTINELS = (
    SENTINEL_TOKEN,
    "SENTINEL-NAME",
    SENTINEL_SUB,
    SENTINEL_EMAIL,
    SENTINEL_DATA,
    SENTINEL_CONTEXT,
    SENTINEL_REASON,
)

ACTION_NAME = "read-the-thing"
RESOURCE_TYPE = "File"

#: The ways a model can reach a log line or a span by accident.
RENDERERS = {
    "repr": repr,
    "str": str,
    "f-string": lambda m: f"{m}",
    "percent": lambda m: "%s" % m,
}


def sentinel_resource():
    return Resource(
        id=SENTINEL_RESOURCE_ID, type=RESOURCE_TYPE, data={"d": SENTINEL_DATA}
    )


def sentinel_principal():
    return Principal(sub=SENTINEL_SUB, info={"email": SENTINEL_EMAIL})


def sentinel_action():
    return Action(service="storage", name=ACTION_NAME)


def sentinel_models():
    """One populated instance of each model that holds a withheld field."""
    return {
        "Resource": sentinel_resource(),
        "Principal": sentinel_principal(),
        "AuthorizationRequest": AuthorizationRequest(
            token=SENTINEL_TOKEN,
            action=sentinel_action(),
            principal=sentinel_principal(),
            resource=sentinel_resource(),
            context={"c": SENTINEL_CONTEXT},
        ),
        "AuthorizationBatch": AuthorizationBatch(
            principal=sentinel_principal(),
            actions=[sentinel_action()],
            resource=sentinel_resource(),
            context={"c": SENTINEL_CONTEXT},
        ),
        "AuthorizationBatchRequest": AuthorizationBatchRequest(
            token=SENTINEL_TOKEN,
            batches=[
                AuthorizationBatch(
                    principal=sentinel_principal(),
                    actions=[sentinel_action()],
                    resource=sentinel_resource(),
                    context={"c": SENTINEL_CONTEXT},
                )
            ],
        ),
        "AuthorizationResponse": AuthorizationResponse(
            decision=AuthorizationDecision.DENY, reason=SENTINEL_REASON
        ),
    }


@pytest.fixture(params=list(RENDERERS), ids=list(RENDERERS))
def render(request):
    return RENDERERS[request.param]


class TestRepr:
    """``repr()`` of the permission models, and the renderings that use it."""

    @pytest.mark.parametrize("model_name", list(sentinel_models()))
    def test_withholds_every_sensitive_field(self, model_name, render):
        rendered = render(sentinel_models()[model_name])

        assert [s for s in SENTINELS if s in rendered] == []

    @pytest.mark.parametrize(
        "model_name",
        ["AuthorizationRequest", "AuthorizationBatch", "AuthorizationBatchRequest"],
    )
    def test_keeps_the_action_name(self, model_name, render):
        assert ACTION_NAME in render(sentinel_models()[model_name])

    @pytest.mark.parametrize(
        "model_name",
        [
            "Resource",
            "AuthorizationRequest",
            "AuthorizationBatch",
            "AuthorizationBatchRequest",
        ],
    )
    def test_keeps_the_resource_type(self, model_name, render):
        assert RESOURCE_TYPE in render(sentinel_models()[model_name])

    def test_keeps_the_decision(self, render):
        assert "deny" in render(sentinel_models()["AuthorizationResponse"])


class TestModelDumpJson:
    def test_serializes_every_field_including_the_token(self):
        request = sentinel_models()["AuthorizationRequest"]

        assert request.model_dump_json() == (
            '{"token":"SENTINEL-TOKEN",'
            '"action":{"service":"storage","name":"read-the-thing"},'
            '"principal":{"sub":"SENTINEL-SUB","info":{"email":"SENTINEL@x"}},'
            '"resource":{"id":"/users/SENTINEL-NAME/x.usd","type":"File",'
            '"data":{"d":"SENTINEL-DATA"}},'
            '"context":{"c":"SENTINEL-CONTEXT"}}'
        )


class TestResourceEquality:
    """``Resource.id`` is withheld from ``repr()`` only: it still compares."""

    def test_resources_differing_only_in_id_are_unequal(self):
        assert Resource(id="a", type=RESOURCE_TYPE) != Resource(
            id="b", type=RESOURCE_TYPE
        )

    def test_resources_differing_only_in_id_hash_differently(self):
        assert hash(Resource(id="a", type=RESOURCE_TYPE)) != hash(
            Resource(id="b", type=RESOURCE_TYPE)
        )

    def test_equal_resources_hash_equal(self):
        assert hash(Resource(id="a", type=RESOURCE_TYPE)) == hash(
            Resource(id="a", type=RESOURCE_TYPE)
        )
