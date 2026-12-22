# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION &
# AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import pytest

from notification_common.access_log.hooks import AccessLogHooks
from notification_common.access_log.operation_filter import (
    check_operation_filter,
    keeps,
)
from notification_common.config.common_settings import common_settings

INCLUDE_ENV = "OMNI_EVENTS_ACCESS_LOG_INCLUDE_OPERATIONS"
EXCLUDE_ENV = "OMNI_EVENTS_ACCESS_LOG_EXCLUDE_OPERATIONS"
#: The message ``check_operation_filter`` raises when both lists are set.
BOTH_SET = f"{INCLUDE_ENV} and {EXCLUDE_ENV} are both set; set at most one of them"
#: The tail of the unknown-names message when nothing is published.
NONE_PUBLISHED = (
    "Published operations: none (the service's "
    "AccessLogHooks.published_operations is empty)"
)
#: Hooks that publish two operations.
PUBLISHING = AccessLogHooks(published_operations={"publish_event", "batch_publish"})


def _refusal(*hooks):
    """Run ``check_operation_filter``; return the message of its ValueError."""
    with pytest.raises(ValueError) as error:
        check_operation_filter(*hooks)
    return str(error.value)


class TestKeeps:
    @pytest.mark.parametrize(
        "lists",
        [{}, {"include": ["a"]}, {"exclude": ["a"]}],
        ids=["no-filter", "include", "exclude"],
    )
    def test_no_operation_is_kept(self, operation_filter, lists):
        operation_filter(**lists)

        assert keeps(None) is True

    def test_both_empty_keep_every_operation(self, operation_filter):
        operation_filter()

        assert keeps("publish_event") is True

    @pytest.mark.parametrize(
        "operation, kept",
        [("publish_event", True), ("batch_publish", False)],
        ids=["listed", "unlisted"],
    )
    def test_include_keeps_only_the_listed(self, operation_filter, operation, kept):
        operation_filter(include=["publish_event"])

        assert keeps(operation) is kept

    @pytest.mark.parametrize(
        "operation, kept",
        [("publish_event", False), ("batch_publish", True)],
        ids=["listed", "unlisted"],
    )
    def test_exclude_drops_only_the_listed(self, operation_filter, operation, kept):
        operation_filter(exclude=["publish_event"])

        assert keeps(operation) is kept

    @pytest.mark.parametrize(
        "lists, kept",
        [
            ({"include": ["publish_event"]}, False),
            ({"exclude": ["publish_event"]}, True),
        ],
        ids=["include", "exclude"],
    )
    def test_matching_is_case_sensitive(self, operation_filter, lists, kept):
        operation_filter(**lists)

        assert keeps("Publish_event") is kept

    def test_reads_the_lists_on_every_call(self, operation_filter):
        operation_filter(exclude=["publish_event"])
        keeps("publish_event")
        operation_filter()

        assert keeps("publish_event") is True


class TestCheckOperationFilter:
    def test_disabled_never_raises(self, operation_filter, mocker):
        # Both lists set and an unknown name: each would be refused while on.
        mocker.patch.object(common_settings, "access_log_enabled", False)
        operation_filter(include=["unknown"], exclude=["other"])

        assert check_operation_filter() is None

    def test_no_filter_never_raises(self, access_log_enabled, operation_filter):
        operation_filter()

        assert check_operation_filter() is None

    def test_both_lists_set_are_refused(self, access_log_enabled, operation_filter):
        operation_filter(include=["publish_event"], exclude=["batch_publish"])

        assert _refusal(PUBLISHING) == BOTH_SET

    @pytest.mark.parametrize(
        "lists, env",
        [
            ({"include": ["zz", "publish_event", "aa"]}, INCLUDE_ENV),
            ({"exclude": ["zz", "publish_event", "aa"]}, EXCLUDE_ENV),
        ],
        ids=["include", "exclude"],
    )
    def test_unknown_names_are_quoted_in_order_with_the_published(
        self, access_log_enabled, operation_filter, lists, env
    ):
        operation_filter(**lists)

        assert _refusal(PUBLISHING) == (
            f"{env} names operations this service does not publish: 'zz', 'aa'. "
            "Published operations: batch_publish, publish_event"
        )

    @pytest.mark.parametrize(
        "hooks", [(), (None,), (AccessLogHooks(),)], ids=["none-given", "none", "empty"]
    )
    def test_nothing_published_gives_the_none_tail(
        self, access_log_enabled, operation_filter, hooks
    ):
        operation_filter(exclude=["publish_event"])

        assert _refusal(*hooks) == (
            f"{EXCLUDE_ENV} names operations this service does not publish: "
            f"'publish_event'. {NONE_PUBLISHED}"
        )

    def test_published_names_are_the_union_of_every_hooks(
        self, access_log_enabled, operation_filter
    ):
        operation_filter(include=["grpc_only", "rest_only"])

        assert (
            check_operation_filter(
                AccessLogHooks(published_operations={"grpc_only"}),
                None,
                AccessLogHooks(published_operations={"rest_only"}),
            )
            is None
        )

    def test_union_is_listed_when_a_name_is_still_unknown(
        self, access_log_enabled, operation_filter
    ):
        operation_filter(include=["unknown"])

        assert _refusal(
            AccessLogHooks(published_operations={"zeta"}),
            None,
            AccessLogHooks(published_operations={"alpha"}),
        ).endswith("Published operations: alpha, zeta")

    @pytest.mark.parametrize("name", ["health_check", "list_services"])
    def test_infrastructure_name_is_refused(
        self, access_log_enabled, operation_filter, name
    ):
        operation_filter(exclude=[name])

        assert _refusal(PUBLISHING).startswith(
            f"{EXCLUDE_ENV} names operations this service does not publish: '{name}'."
        )

    @pytest.mark.parametrize(
        "lists", [{"include": ["publish_event"]}, {"exclude": ["batch_publish"]}]
    )
    def test_published_names_pass(self, access_log_enabled, operation_filter, lists):
        operation_filter(**lists)

        assert check_operation_filter(PUBLISHING) is None

    def test_hooks_of_another_type_are_refused(
        self, access_log_enabled, operation_filter
    ):
        operation_filter(include=["publish_event"])

        with pytest.raises(TypeError):
            check_operation_filter({"published_operations": ["publish_event"]})
