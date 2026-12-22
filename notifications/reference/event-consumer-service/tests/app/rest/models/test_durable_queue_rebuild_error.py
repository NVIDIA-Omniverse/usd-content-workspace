# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Unit tests for ``_rebuild_error`` in ``app.rest.models.durable_queue_models``.

With the RabbitMQ management API switch off and ``current_filter_groups``
omitted, ``UpdateDurableQueueRequest``'s wrap validator re-raises every error
the rest of the body produced, each rebuilt by ``_rebuild_error``, beside its
own ``missing`` error. A rebuilt error has to read exactly as the original and
must never fail to build, which would turn the client's 422 into a 500.

The errors here come from small purpose-built models, because the request
model's own fields cannot produce these shapes. Each is rebuilt and raised
again through ``ValidationError.from_exception_data``, as the validator does.
That the validator rebuilds its handler errors through ``_rebuild_error`` is
pinned in ``test_durable_queue.py``, by a subclass of the request model whose
extra field raises a braced ``ValueError``.
"""

import pytest
from pydantic import BaseModel, Field, ValidationError, field_validator
from pydantic_core import ErrorDetails, PydanticCustomError, PydanticKnownError

from app.rest.models.durable_queue_models import _rebuild_error

# A ValueError message whose braces name keys of value_error's context
# ("error") and of other types' contexts ("pattern"). Used as a template, the
# message would be filled in again.
_BRACED_MESSAGE = "boom {pattern} {error}"

# An integer bound beyond 64 bits, which pydantic renders differently when it
# builds the message again from the context.
_HUGE_BOUND = 2**70


class _RaisesABracedValueError(BaseModel):
    value: str

    @field_validator("value")
    @classmethod
    def _refuse(cls, _value: str) -> str:
        raise ValueError(_BRACED_MESSAGE)


class _BorrowsAKnownNameWithoutItsContext(BaseModel):
    value: str

    @field_validator("value")
    @classmethod
    def _refuse(cls, _value: str) -> str:
        raise PydanticCustomError("value_error", "custom no ctx")


class _RaisesAnUnknownType(BaseModel):
    value: str

    @field_validator("value")
    @classmethod
    def _refuse(cls, _value: str) -> str:
        raise PydanticCustomError(
            "not_a_pydantic_type", "custom {thing}", {"thing": "x"}
        )


class _HugeIntegerBound(BaseModel):
    value: int = Field(lt=_HUGE_BOUND)


def _original_error(model: type[BaseModel], value) -> ErrorDetails:
    """The one error ``model`` reports for ``value``."""
    with pytest.raises(ValidationError) as exc_info:
        model(value=value)
    (error,) = exc_info.value.errors(include_url=False)
    return error


def _raised_again(error: ErrorDetails) -> ErrorDetails:
    """``error`` rebuilt and raised again, as the wrap validator raises it."""
    (again,) = ValidationError.from_exception_data(
        "Rebuilt", [_rebuild_error(error)]
    ).errors(include_url=False)
    return again


class TestRebuildError:
    def test_keeps_a_braced_value_error_message_as_it_was(self):
        # The original bug: the rendered message, used as a template, had its
        # "{error}" filled in a second time.
        original = _original_error(_RaisesABracedValueError, "x")

        assert _raised_again(original)["msg"] == original["msg"]

    def test_a_braced_value_error_keeps_its_type(self):
        original = _original_error(_RaisesABracedValueError, "x")

        assert _raised_again(original)["type"] == "value_error"

    def test_a_known_name_without_its_context_keeps_the_custom_message(self):
        # Rebuilt by name, this would raise TypeError: value_error's message
        # needs an "error" in the context.
        original = _original_error(_BorrowsAKnownNameWithoutItsContext, "x")

        again = _raised_again(original)

        assert (again["type"], again["msg"]) == ("value_error", "custom no ctx")

    def test_an_unknown_type_name_reads_as_it_did(self):
        # Rebuilt by name, this would raise KeyError: pydantic knows no such
        # type.
        original = _original_error(_RaisesAnUnknownType, "x")

        again = _raised_again(original)

        assert (again["type"], again["msg"], again["ctx"]) == (
            "not_a_pydantic_type",
            "custom x",
            {"thing": "x"},
        )

    def test_a_known_error_rendered_differently_keeps_its_message(self):
        original = _original_error(_HugeIntegerBound, _HUGE_BOUND)
        # Guards the assertion below: the case only matters while pydantic
        # renders the bound differently when it builds the message again.
        assert PydanticKnownError("less_than", original["ctx"]).message() != (
            original["msg"]
        )

        assert _raised_again(original)["msg"] == original["msg"]

    def test_a_known_error_rendered_differently_keeps_its_type_and_context(self):
        original = _original_error(_HugeIntegerBound, _HUGE_BOUND)

        again = _raised_again(original)

        assert (again["type"], again["ctx"]) == ("less_than", {"lt": _HUGE_BOUND})

    @pytest.mark.parametrize(
        "model, value",
        [
            pytest.param(_RaisesABracedValueError, "x", id="braced-value-error"),
            pytest.param(
                _BorrowsAKnownNameWithoutItsContext, "x", id="known-name-no-context"
            ),
            pytest.param(_RaisesAnUnknownType, "x", id="unknown-type"),
            pytest.param(_HugeIntegerBound, _HUGE_BOUND, id="rendered-differently"),
        ],
    )
    def test_keeps_the_location(self, model, value):
        original = _original_error(model, value)

        assert _raised_again(original)["loc"] == original["loc"]
