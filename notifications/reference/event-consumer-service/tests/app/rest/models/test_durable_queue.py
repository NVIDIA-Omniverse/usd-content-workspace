# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for durable queue models."""

import pytest
from notification_common.errors.errors import UnprocessableError
from notification_common.storage.event_types import STORAGE_CREATED
from pydantic import ValidationError, field_validator

from app.lib.models.filter_group import FilterGroup
from app.lib.models.filter_type import FilterType
from app.lib.models.resource_filter import ResourceFilter
from app.rest.models.durable_queue_models import (
    CreateDurableQueueRequest,
    CreateDurableQueueResponse,
    DeleteDurableQueueResponse,
    UpdateDurableQueueRequest,
    UpdateDurableQueueResponse,
)
from tests.fixtures.queue_id_bounds import (
    MALFORMED_QUEUE_IDS,
    MALFORMED_QUEUE_ID_IDS,
    MAX_QUEUE_ID_LENGTH,
)


@pytest.fixture
def valid_filter_group():
    return FilterGroup(
        event_type="test.event",
        filters=(
            ResourceFilter(filter_type=FilterType.EQ, resource_id="test-resource"),
        ),
    )


class TestCreateDurableQueueRequest:
    def test_creates_with_empty_filter_groups_by_default(self):
        request = CreateDurableQueueRequest()
        assert request.filter_groups == []

    def test_creates_with_provided_filter_groups(self, valid_filter_group):
        request = CreateDurableQueueRequest(filter_groups=[valid_filter_group])
        assert len(request.filter_groups) == 1
        assert request.filter_groups[0].event_type == "test.event"

    def test_serializes_to_dict(self, valid_filter_group):
        request = CreateDurableQueueRequest(filter_groups=[valid_filter_group])
        result = request.model_dump()
        assert "filter_groups" in result
        assert len(result["filter_groups"]) == 1

    def test_deserializes_from_dict(self):
        data = {
            "filter_groups": [
                {
                    "event_type": "test.event",
                    "filters": [{"filter_type": "eq", "resource_id": "test-resource"}],
                }
            ]
        }
        request = CreateDurableQueueRequest(**data)
        assert len(request.filter_groups) == 1
        assert request.filter_groups[0].event_type == "test.event"

    def test_deserializes_from_dict_with_uppercase_filter_type(self):
        """Test backward compatibility: old uppercase values still work."""
        data = {
            "filter_groups": [
                {
                    "event_type": "test.event",
                    "filters": [{"filter_type": "EQ", "resource_id": "test-resource"}],
                }
            ]
        }
        request = CreateDurableQueueRequest(**data)
        assert len(request.filter_groups) == 1
        assert request.filter_groups[0].event_type == "test.event"
        # Verify it serializes back to lowercase
        serialized = request.model_dump(mode="json")
        filter_type = serialized["filter_groups"][0]["filters"][0]["filter_type"]
        assert filter_type == "eq"

    def test_accepts_empty_filter_groups_list(self):
        request = CreateDurableQueueRequest(filter_groups=[])
        assert request.filter_groups == []

    def test_accepts_valid_queue_id(self):
        request = CreateDurableQueueRequest(queue_id="my-app-1")
        assert request.queue_id == "my-app-1"

    def test_rejects_invalid_queue_id(self):
        with pytest.raises(ValidationError) as exc_info:
            CreateDurableQueueRequest(queue_id="bad:id")
        assert "queue_id" in str(exc_info.value)


class TestCreateDurableQueueResponse:
    def test_creates_with_queue_id(self):
        response = CreateDurableQueueResponse(queue_id="test-queue-id", created=True)
        assert response.queue_id == "test-queue-id"

    # noinspection PyArgumentList
    def test_requires_queue_id(self):
        with pytest.raises(ValidationError) as exc_info:
            CreateDurableQueueResponse(created=True)
        assert "queue_id" in str(exc_info.value)

    # noinspection PyArgumentList
    def test_requires_created(self):
        with pytest.raises(ValidationError) as exc_info:
            CreateDurableQueueResponse(queue_id="test-queue-id")
        assert "created" in str(exc_info.value)

    def test_serializes_to_dict(self):
        response = CreateDurableQueueResponse(queue_id="test-queue-id", created=True)
        result = response.model_dump()
        assert result == {"queue_id": "test-queue-id", "created": True}

    def test_deserializes_from_dict(self):
        data = {"queue_id": "test-queue-id", "created": True}
        response = CreateDurableQueueResponse(**data)
        assert response.queue_id == "test-queue-id"


class TestDeleteDurableQueueResponse:
    def test_creates_with_default_success_true(self):
        response = DeleteDurableQueueResponse()
        assert response.success is True

    def test_creates_with_explicit_success_value(self):
        response = DeleteDurableQueueResponse(success=False)
        assert response.success is False

    def test_serializes_to_dict(self):
        response = DeleteDurableQueueResponse()
        result = response.model_dump()
        assert result == {"success": True}

    def test_deserializes_from_dict(self):
        data = {"success": True}
        response = DeleteDurableQueueResponse(**data)
        assert response.success is True


class _RequestWithABracedFieldError(UpdateDurableQueueRequest):
    """
    The request model with one more field, whose validator raises a
    ``ValueError`` with braces in its message: the shape of error the request
    model's own fields cannot produce. ``{error}`` names the key of
    ``value_error``'s context, so a rebuild that used the rendered message as a
    template would fill it in again.
    """

    braced: str

    @field_validator("braced")
    @classmethod
    def _refuse(cls, _value: str) -> str:
        raise ValueError("boom {error}")


class TestUpdateDurableQueueRequest:
    def test_creates_with_all_required_fields(self, valid_filter_group):
        request = UpdateDurableQueueRequest(
            queue_id="test-queue-id",
            current_filter_groups=[valid_filter_group],
            new_filter_groups=[valid_filter_group],
        )
        assert request.queue_id == "test-queue-id"
        assert len(request.current_filter_groups) == 1
        assert len(request.new_filter_groups) == 1

    # noinspection PyArgumentList
    def test_requires_queue_id(self, valid_filter_group):
        with pytest.raises(ValidationError) as exc_info:
            UpdateDurableQueueRequest(
                current_filter_groups=[valid_filter_group],
                new_filter_groups=[valid_filter_group],
            )
        assert "queue_id" in str(exc_info.value)

    @pytest.mark.parametrize(
        "queue_id", MALFORMED_QUEUE_IDS, ids=MALFORMED_QUEUE_ID_IDS
    )
    def test_rejects_malformed_queue_id(self, queue_id, valid_filter_group):
        with pytest.raises(ValidationError) as exc_info:
            UpdateDurableQueueRequest(
                queue_id=queue_id,
                current_filter_groups=[valid_filter_group],
                new_filter_groups=[valid_filter_group],
            )
        assert "queue_id" in str(exc_info.value)

    def test_accepts_queue_id_at_the_length_bound(self, valid_filter_group):
        queue_id = "a" * MAX_QUEUE_ID_LENGTH

        request = UpdateDurableQueueRequest(
            queue_id=queue_id,
            current_filter_groups=[valid_filter_group],
            new_filter_groups=[valid_filter_group],
        )

        assert request.queue_id == queue_id

    # noinspection PyArgumentList
    def test_requires_current_filter_groups(self, valid_filter_group):
        # Without the management API (the default) the update diffs this set,
        # so omitting it would silently mean "remove nothing". The error has
        # the shape a required field's has, so FastAPI answers with its
        # standard 422 naming body.current_filter_groups.
        with pytest.raises(ValidationError) as exc_info:
            UpdateDurableQueueRequest(
                queue_id="test-queue-id",
                new_filter_groups=[valid_filter_group],
            )

        assert [(e["type"], e["loc"]) for e in exc_info.value.errors()] == [
            ("missing", ("current_filter_groups",))
        ]

    # noinspection PyArgumentList
    def test_an_omitted_current_filter_groups_is_listed_with_the_other_errors(
        self,
    ):
        # As a required field's error would be: one error list for the whole
        # body, in field order -- the queue_id before it, new_filter_groups
        # after it.
        with pytest.raises(ValidationError) as exc_info:
            UpdateDurableQueueRequest(
                queue_id=MALFORMED_QUEUE_IDS[0],
                new_filter_groups=[{"event_type": "e1", "filters": "nope"}],
            )

        assert [(e["loc"], e["type"]) for e in exc_info.value.errors()] == [
            (("queue_id",), "string_pattern_mismatch"),
            (("current_filter_groups",), "missing"),
            (("new_filter_groups", 0, "filters"), "tuple_type"),
        ]

    # noinspection PyArgumentList
    def test_a_filter_group_refusal_comes_before_the_missing_field_error(self):
        # A FilterGroup rule raises UnprocessableError, not a validation
        # error, so it ends validation ahead of the missing-field refusal, as
        # it did when the field was required.
        with pytest.raises(UnprocessableError, match="Resource filters are required"):
            UpdateDurableQueueRequest(
                queue_id="test-queue-id",
                new_filter_groups=[{"event_type": STORAGE_CREATED, "filters": []}],
            )

    # noinspection PyArgumentList
    def test_an_error_beside_the_missing_one_keeps_its_message(
        self, valid_filter_group
    ):
        # The validator re-raises the body's other errors beside its own; each
        # must read exactly as the field reported it.
        with pytest.raises(ValidationError) as exc_info:
            _RequestWithABracedFieldError(
                queue_id="test-queue-id",
                new_filter_groups=[valid_filter_group],
                braced="x",
            )

        assert [
            e["msg"] for e in exc_info.value.errors() if e["loc"] == ("braced",)
        ] == ["Value error, boom {error}"]

    def test_validates_current_filter_groups(self, valid_filter_group):
        with pytest.raises(ValidationError) as exc_info:
            UpdateDurableQueueRequest(
                queue_id="test-queue-id",
                current_filter_groups=[{"event_type": "e1", "filters": "nope"}],
                new_filter_groups=[valid_filter_group],
            )

        assert "current_filter_groups" in str(exc_info.value)

    def test_bounds_current_filter_groups(self, valid_filter_group):
        with pytest.raises(ValidationError) as exc_info:
            UpdateDurableQueueRequest(
                queue_id="test-queue-id",
                current_filter_groups=[valid_filter_group] * 101,
                new_filter_groups=[valid_filter_group],
            )

        assert "current_filter_groups" in str(exc_info.value)

    def test_accepts_a_hundred_current_filter_groups(self, valid_filter_group):
        request = UpdateDurableQueueRequest(
            queue_id="test-queue-id",
            current_filter_groups=[valid_filter_group] * 100,
            new_filter_groups=[valid_filter_group],
        )

        assert len(request.current_filter_groups) == 100

    # noinspection PyArgumentList
    def test_requires_new_filter_groups(self, valid_filter_group):
        with pytest.raises(ValidationError) as exc_info:
            UpdateDurableQueueRequest(
                queue_id="test-queue-id",
                current_filter_groups=[valid_filter_group],
            )
        assert "new_filter_groups" in str(exc_info.value)

    def test_serializes_to_dict(self, valid_filter_group):
        request = UpdateDurableQueueRequest(
            queue_id="test-queue-id",
            current_filter_groups=[valid_filter_group],
            new_filter_groups=[valid_filter_group],
        )
        result = request.model_dump()
        assert "queue_id" in result
        assert "current_filter_groups" in result
        assert "new_filter_groups" in result
        assert result["queue_id"] == "test-queue-id"

    def test_deserializes_from_dict(self):
        data = {
            "queue_id": "test-queue-id",
            "current_filter_groups": [
                {
                    "event_type": "test.event",
                    "filters": [{"filter_type": "eq", "resource_id": "test-resource"}],
                }
            ],
            "new_filter_groups": [
                {
                    "event_type": "new.event",
                    "filters": [
                        {"filter_type": "starts_with_greedy", "resource_id": "new/"}
                    ],
                }
            ],
        }
        request = UpdateDurableQueueRequest(**data)
        assert request.queue_id == "test-queue-id"
        assert len(request.current_filter_groups) == 1
        assert len(request.new_filter_groups) == 1
        assert request.current_filter_groups[0].event_type == "test.event"
        assert request.new_filter_groups[0].event_type == "new.event"

    def test_deserializes_uppercase_filter_types_for_backward_compatibility(self):
        """Test backward compatibility: old uppercase values still work."""
        data = {
            "queue_id": "test-queue-id",
            "current_filter_groups": [
                {
                    "event_type": "test.event",
                    "filters": [{"filter_type": "EQ", "resource_id": "test-resource"}],
                }
            ],
            "new_filter_groups": [
                {
                    "event_type": "new.event",
                    "filters": [
                        {"filter_type": "STARTS_WITH_GREEDY", "resource_id": "new/"}
                    ],
                }
            ],
        }
        request = UpdateDurableQueueRequest(**data)
        assert request.queue_id == "test-queue-id"
        # Verify it serializes back to lowercase
        serialized = request.model_dump(mode="json")
        current_filter_type = serialized["current_filter_groups"][0]["filters"][0][
            "filter_type"
        ]
        new_filter_type = serialized["new_filter_groups"][0]["filters"][0][
            "filter_type"
        ]
        assert current_filter_type == "eq"
        assert new_filter_type == "starts_with_greedy"

    def test_accepts_empty_filter_groups_lists(self):
        # Restored from before 1.13: without the management API an empty new
        # set is accepted and unbinds what the current set names.
        request = UpdateDurableQueueRequest(
            queue_id="test-queue-id",
            current_filter_groups=[],
            new_filter_groups=[],
        )
        assert request.current_filter_groups == []
        assert request.new_filter_groups == []

    def test_accepts_an_empty_current_and_a_single_new_filter_group(
        self, valid_filter_group
    ):
        request = UpdateDurableQueueRequest(
            queue_id="test-queue-id",
            current_filter_groups=[],
            new_filter_groups=[valid_filter_group],
        )

        assert (request.current_filter_groups, request.new_filter_groups) == (
            [],
            [valid_filter_group],
        )

    def test_bounds_new_filter_groups(self, valid_filter_group):
        with pytest.raises(ValidationError) as exc_info:
            UpdateDurableQueueRequest(
                queue_id="test-queue-id",
                current_filter_groups=[],
                new_filter_groups=[valid_filter_group] * 101,
            )

        assert "new_filter_groups" in str(exc_info.value)


@pytest.mark.usefixtures("management_api_on")
class TestUpdateDurableQueueRequestWithTheManagementApi:
    """
    The rules that change with the RabbitMQ management API switch on: the
    update replaces the queue's filters from the broker's bindings, so
    ``current_filter_groups`` may be omitted and an empty
    ``new_filter_groups`` is refused, with the error ``min_length=1`` raised
    in 1.13.
    """

    def test_current_filter_groups_is_optional(self, valid_filter_group):
        request = UpdateDurableQueueRequest(
            queue_id="test-queue-id",
            new_filter_groups=[valid_filter_group],
        )

        assert (request.current_filter_groups, request.new_filter_groups) == (
            [],
            [valid_filter_group],
        )

    def test_still_validates_a_supplied_current_filter_groups(self, valid_filter_group):
        # Ignored, but a malformed group is still a malformed request.
        with pytest.raises(ValidationError) as exc_info:
            UpdateDurableQueueRequest(
                queue_id="test-queue-id",
                current_filter_groups=[{"event_type": "e1", "filters": "nope"}],
                new_filter_groups=[valid_filter_group],
            )

        assert "current_filter_groups" in str(exc_info.value)

    def test_rejects_an_empty_new_filter_groups(self, valid_filter_group):
        # A queue with no filters receives nothing, so an update to none is
        # refused rather than silently emptying the queue's bindings. The
        # error is byte-identical to the one 1.13's min_length=1 raised, so
        # the 422 a client gets in this mode is unchanged.
        with pytest.raises(ValidationError) as exc_info:
            UpdateDurableQueueRequest(
                queue_id="test-queue-id",
                current_filter_groups=[valid_filter_group],
                new_filter_groups=[],
            )

        assert [(e["type"], e["loc"], e["msg"]) for e in exc_info.value.errors()] == [
            (
                "too_short",
                ("new_filter_groups",),
                "List should have at least 1 item after validation, not 0",
            )
        ]


class TestUpdateDurableQueueResponse:
    def test_creates_with_default_success_true(self):
        response = UpdateDurableQueueResponse()
        assert response.success is True

    def test_creates_with_explicit_success_value(self):
        response = UpdateDurableQueueResponse(success=False)
        assert response.success is False

    def test_serializes_to_dict(self):
        response = UpdateDurableQueueResponse()
        result = response.model_dump()
        assert result == {"success": True}

    def test_deserializes_from_dict(self):
        data = {"success": False}
        response = UpdateDurableQueueResponse(**data)
        assert response.success is False
