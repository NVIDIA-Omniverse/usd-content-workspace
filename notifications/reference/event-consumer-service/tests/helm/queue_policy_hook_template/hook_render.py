# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Render helpers and shared values for the queue policy hook Job's tests.

Each helper renders the chart with ``helm template``. ``needs_helm`` skips a test
where the helm CLI is not installed; every test module here sets it as its
``pytestmark``.
"""

import shutil
import subprocess
from pathlib import Path, PurePosixPath

import pytest
import yaml

from tests.helm.conftest import POLICY_HOOK_REQUIRED_ARGS

REPO_ROOT = Path(__file__).resolve().parents[3]
CHART_PATH = REPO_ROOT / "helm" / "event-consumer-service"

# A development-only script, used to show that `scripts/` as a whole still stays
# out of the image now that the entrypoint no longer lives there.
DEV_SCRIPT = PurePosixPath("scripts/manual_grpc_tests.py")

HOOK_JOB_TEMPLATE = "templates/queue-policy-hook-job.yaml"

RELEASE = "ec"

# The management API's address and credential Secret have no defaults on
# purpose, so every enabled render has to supply them. The vhost is NOT here: it
# is optional, and left empty the Job takes it from the service's AMQP URI, so
# a render with just these two is the stock render. The hook is on by default,
# so this file's renders need no switch.
REQUIRED_SET = POLICY_HOOK_REQUIRED_ARGS

# The escape hatch every event-queue render-guard message must point the
# operator at. The dead-letter-queue guards have their own bypass,
# `policyHook.deadLetterPolicy.enabled=false` (`TestDeadLetterPolicyGuards`).
ESCAPE_HATCH = "policyHook.enabled=false"

needs_helm = pytest.mark.skipif(
    shutil.which("helm") is None,
    reason="helm CLI not available",
)


def helm_template(
    *extra_set: str,
    show_only: str | None = None,
    release: str = RELEASE,
    set_string: tuple[str, ...] = (),
):
    """Run `helm template`. `set_string` entries go through --set-string, which
    keeps a value a string even when it looks like a number."""
    args = ["helm", "template", release, str(CHART_PATH), "--namespace", "storage-api"]
    if show_only is not None:
        args.extend(["--show-only", show_only])
    for kv in extra_set:
        args.extend(["--set", kv])
    for kv in set_string:
        args.extend(["--set-string", kv])
    return subprocess.run(args, capture_output=True, text=True)


def render(
    *extra_set: str, show_only: str | None = None, release: str = RELEASE
) -> str:
    result = helm_template(*extra_set, show_only=show_only, release=release)
    assert result.returncode == 0, (
        f"helm template failed:\nstdout:\n{result.stdout}\n" f"stderr:\n{result.stderr}"
    )
    return result.stdout


def render_error(*extra_set: str, set_string: tuple[str, ...] = ()) -> str:
    """Render expecting a `fail`, returning stderr for the message assertions."""
    result = helm_template(*extra_set, set_string=set_string)
    assert result.returncode != 0, f"expected the render to fail:\n{result.stdout}"
    return result.stderr


def documents(rendered: str) -> list[dict]:
    return [doc for doc in yaml.safe_load_all(rendered) if doc]


def hook_job(*extra_set: str, release: str = RELEASE) -> dict:
    """The rendered policy hook Job, with the required broker values supplied."""
    rendered = render(
        *REQUIRED_SET, *extra_set, show_only=HOOK_JOB_TEMPLATE, release=release
    )
    docs = documents(rendered)
    assert (
        len(docs) == 1
    ), f"expected exactly one document, got {len(docs)}:\n{rendered}"
    return docs[0]


def hook_container(*extra_set: str) -> dict:
    containers = hook_job(*extra_set)["spec"]["template"]["spec"]["containers"]
    assert len(containers) == 1, f"expected a single container, got {len(containers)}"
    return containers[0]


def literal_env(*extra_set: str) -> dict[str, str]:
    """Container env vars carrying a literal `value` (secretKeyRef rows omitted)."""
    env = hook_container(*extra_set)["env"]
    return {row["name"]: row["value"] for row in env if "value" in row}


def env_names(*extra_set: str) -> set[str]:
    return {row["name"] for row in hook_container(*extra_set)["env"]}


DEFINITION = "policyHook.policy.definition"

# The phrase that distinguishes the type refusal from every range/null refusal.
# Used both ways: asserted PRESENT for a wrong-kind value, and ABSENT for a
# null, which is what pins the two guards' order.
TYPE_GUARD_FRAGMENT = "must be a number"

# The kind Helm reports for anything `--set` could not parse as a number. The
# operator needs it: "must be a number" against a value that looks like one in
# his values file only makes sense once he is told it arrived as a string.
REPORTED_KIND = "got string"

DLQ = "policyHook.deadLetterPolicy"
DLQ_DEFINITION = f"{DLQ}.definition"

# Both optional dead-letter bounds set, so every DLQ row renders.
DLQ_OPTIONAL_SET = (
    f"{DLQ_DEFINITION}.messageTtlMs=3600000",
    f"{DLQ_DEFINITION}.maxLength=500",
)


def entrypoint_module_path() -> PurePosixPath:
    """The repo path of the module the rendered Job's `command` actually runs.

    Read out of the render rather than hardcoded, so renaming the module or
    retargeting the command moves this path with it.
    """
    command = hook_container()["command"]
    assert "-m" in command, f"the entrypoint does not run a module: {command}"
    module = command[command.index("-m") + 1]
    return PurePosixPath(*module.split(".")).with_suffix(".py")
