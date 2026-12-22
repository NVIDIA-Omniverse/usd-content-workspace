# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""The hook Job's ordering, pod contract, entrypoint and wiring.

The fourth of the five claims that carry real risk for the queue policy hook Job
is pinned here (claims 1-3 are in ``test_policy_values.py``, claim 5 in
``test_dead_letter_policy.py``):

4. **The entrypoint has to survive `.dockerignore` and the publish denylist.**
   The Job runs
   ``python -m public_scripts.apply_queue_policy`` out of the service image, and
   the image ships app code by ``COPY . /code`` rather than installing the
   project, so a path excluded from the build context simply does not exist at
   runtime -- the Job then dies on ``No module named
   public_scripts.apply_queue_policy``, which fails the release with a message
   about none of this. The module lives in its own top-level ``public_scripts``
   package precisely so that no ignore rule reaches it: ``scripts`` (the dev
   tooling) is excluded wholesale, and a re-include underneath an excluded
   directory would never be consulted. The rendered command is walked back to a
   repo path and checked against the ignore rules, together with every module
   beside it in that package, which the entrypoint imports, so excluding the
   module or one beside it, moving it back under an excluded directory,
   renaming it, or retargeting the command all break a test instead of a
   deploy. Shipping the FILES is only half of it: the image installs ``uv
   export --no-dev --locked``, so the third-party imports of the module and of
   every module beside it have to be DECLARED dependencies. One that only
   reaches the image transitively keeps working in dev and dies at import in
   the Job the moment the package that dragged it in stops doing so -- also
   pinned here. The published source folder is the same hazard once more: the
   chart it carries names this module, so the publish denylist must not drop
   the module's package. That check reads the internal publish tooling, so it
   lives with the tooling's tests under ``tests/scripts/``, which are not
   published.
"""

import ast
import fnmatch
import importlib.metadata
import re
import sys
import tomllib
from pathlib import Path, PurePosixPath

import pytest

from tests.helm.conftest import POLICY_HOOK_SECRET
from tests.helm.queue_policy_hook_template.hook_render import (
    DEV_SCRIPT,
    REPO_ROOT,
    REQUIRED_SET,
    documents,
    entrypoint_module_path,
    hook_container,
    hook_job,
    needs_helm,
    render,
)

pytestmark = needs_helm

DOCKERIGNORE = REPO_ROOT / ".dockerignore"
PYPROJECT = REPO_ROOT / "pyproject.toml"

# The third-party imports the entrypoint and the modules beside it carry today.
# Asserted to be FOUND by the scan below, so that a scan which quietly returned
# nothing cannot satisfy the "every import is declared" check vacuously.
KNOWN_ENTRYPOINT_IMPORTS = {"certifi", "urllib3", "tenacity", "notification_common"}

# Every module in the entrypoint's package today: the entrypoint and each module
# beside it. A module that joins the package belongs here too. Asserted to be
# among the ones the scan reads, so that a glob which quietly matched only the
# entrypoint, missed a module beside it, or matched nothing cannot satisfy the
# checks below vacuously.
KNOWN_HOOK_MODULES = {
    "apply_queue_policy.py",
    "queue_policy_errors.py",
    "queue_policy_inputs.py",
    "queue_policy_target.py",
    "queue_policy_competitors.py",
}

SMOKE_TEST_TEMPLATE = "templates/tests/smoke-test.yaml"

# 38 characters, the longest release name the chart is likely to meet in the
# field (helm itself caps release names at 53).
LONG_RELEASE = "a-very-long-release-name-for-consumers"

# Kubernetes rejects a Job whose name exceeds the label-value limit, because the
# name becomes the `job-name` label on every pod it creates.
MAX_JOB_NAME_LENGTH = 63
DNS_1123_SUBDOMAIN = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")

# `helm.sh/hook-weight` orders the policy Job ahead of the smoke-test Job, which
# carries no weight (implicit 0). A string, because annotation values are.
EXPECTED_HOOK_WEIGHT = "-5"


class TestHookOrdering:
    """The bounds must be in place before the smoke test exercises the queues."""

    def test_hook_weight_orders_the_job_first(self):
        annotations = hook_job()["metadata"]["annotations"]

        assert annotations["helm.sh/hook-weight"] == EXPECTED_HOOK_WEIGHT

    def test_hook_weight_is_a_string(self):
        # An unquoted -5 renders as an int and Kubernetes rejects a non-string
        # annotation value outright.
        annotations = hook_job()["metadata"]["annotations"]

        assert isinstance(annotations["helm.sh/hook-weight"], str)

    def test_smoke_test_job_carries_no_hook_weight(self):
        # The ordering claim is relative: it only holds while the smoke test
        # stays at the implicit weight 0.
        docs = documents(
            render(
                "policyHook.enabled=false",
                "tests.enabled=true",
                show_only=SMOKE_TEST_TEMPLATE,
            )
        )
        assert len(docs) == 1, f"expected one smoke-test document, got {len(docs)}"

        assert "helm.sh/hook-weight" not in docs[0]["metadata"]["annotations"]

    def test_job_runs_on_install_and_upgrade(self):
        annotations = hook_job()["metadata"]["annotations"]

        assert annotations["helm.sh/hook"] == "post-install,post-upgrade"

    def test_previous_job_is_deleted_before_the_next_run(self):
        # Jobs are immutable, so without this the second `helm upgrade` fails.
        annotations = hook_job()["metadata"]["annotations"]

        assert annotations["helm.sh/hook-delete-policy"] == "before-hook-creation"


class TestJobPodContract:
    """The Job runs the service image with the apply module as its entrypoint."""

    def test_entrypoint_runs_the_apply_module(self):
        # The production image is distroless, so there is no shell to wrap this.
        assert hook_container()["command"] == [
            "python",
            "-u",
            "-m",
            "public_scripts.apply_queue_policy",
        ]

    def test_pod_does_not_restart_on_failure(self):
        # backoffLimit governs retries; a restarting pod would bypass it.
        pod_spec = hook_job()["spec"]["template"]["spec"]

        assert pod_spec["restartPolicy"] == "Never"

    def test_service_account_token_is_not_mounted(self):
        # The Job talks only to the broker; it needs no Kubernetes API access.
        pod_spec = hook_job()["spec"]["template"]["spec"]

        assert pod_spec["automountServiceAccountToken"] is False

    def test_job_name_does_not_collide_with_the_smoke_test_job(self):
        policy_name = hook_job()["metadata"]["name"]
        smoke = documents(
            render(
                "policyHook.enabled=false",
                "tests.enabled=true",
                show_only=SMOKE_TEST_TEMPLATE,
            )
        )[0]

        assert policy_name != smoke["metadata"]["name"]

    def test_job_name_does_not_collide_with_the_deployment(self):
        deployment = documents(
            render(*REQUIRED_SET, show_only="templates/deployment.yaml")
        )[0]

        assert hook_job()["metadata"]["name"] != deployment["metadata"]["name"]

    def test_a_long_release_name_stays_within_the_job_name_limit(self):
        # The helper truncates at 63; a longer name is rejected by the API
        # server at install time, which is a broken release, not a warning.
        name = hook_job(release=LONG_RELEASE)["metadata"]["name"]

        assert len(name) <= MAX_JOB_NAME_LENGTH

    def test_a_truncated_job_name_is_still_a_valid_kubernetes_name(self):
        # Truncation can land on the separating "-", which would be rejected;
        # the helper trims a trailing dash for exactly that reason.
        name = hook_job(release=LONG_RELEASE)["metadata"]["name"]

        assert DNS_1123_SUBDOMAIN.match(name)

    def test_resources_come_from_the_hooks_own_values(self):
        # The override is what makes this a path check: a template that read
        # `.Values.resources` instead would render the service's block and
        # ignore this entirely, with nothing else in the chart noticing.
        container = hook_container("policyHook.resources.requests.cpu=17m")

        assert container["resources"]["requests"]["cpu"] == "17m"

    def test_resources_are_not_the_services_own_request(self):
        # The Job makes at most three HTTP calls and exits; inheriting the service's much
        # larger request would have every deploy wait on that much schedulable
        # room for a pod that needs none of it.
        deployment_container = documents(
            render(*REQUIRED_SET, show_only="templates/deployment.yaml")
        )[0]["spec"]["template"]["spec"]["containers"][0]

        assert hook_container()["resources"] != deployment_container["resources"]

    @pytest.mark.parametrize(
        "field, override, expected",
        [
            ("nodeSelector", "nodeSelector.disktype=ssd", {"disktype": "ssd"}),
            ("tolerations", "tolerations[0].key=broker", [{"key": "broker"}]),
            (
                "affinity",
                "affinity.nodeAffinity.preferred=zone-a",
                {"nodeAffinity": {"preferred": "zone-a"}},
            ),
        ],
        ids=["nodeSelector", "tolerations", "affinity"],
    )
    def test_pod_scheduling_values_reach_the_hook_pod(self, field, override, expected):
        # The hook pod runs the same image as the service, so wherever the
        # service can be scheduled the hook must be schedulable too -- on a
        # tainted or GPU-labelled node pool a hook that ignored these would sit
        # Pending until activeDeadlineSeconds failed the release.
        pod_spec = hook_job(override)["spec"]["template"]["spec"]

        assert pod_spec[field] == expected

    @pytest.mark.parametrize(
        "field", ["nodeSelector", "tolerations", "affinity"], ids=str
    )
    def test_unset_scheduling_values_render_no_empty_block(self, field):
        # `with` guards the whole block: an empty `affinity: {}` reaching the
        # API server is noise at best and a schema rejection at worst.
        pod_spec = hook_job()["spec"]["template"]["spec"]

        assert field not in pod_spec


def _dockerignore_patterns() -> list[str]:
    lines = DOCKERIGNORE.read_text().splitlines()
    return [
        stripped
        for line in lines
        if (stripped := line.strip()) and not stripped.startswith("#")
    ]


def _pattern_matches(pattern: str, path: PurePosixPath) -> bool:
    """Whether a `.dockerignore` pattern matches `path`, by Docker's rules.

    Matching is segment-wise, and a pattern that matches a PARENT of the path
    takes the whole tree below it -- that second half is the trap the rules
    exist to avoid, so it is modelled here rather than assumed away.
    """
    pattern_parts = PurePosixPath(pattern).parts
    path_parts = path.parts
    if len(pattern_parts) > len(path_parts):
        return False
    return all(
        fnmatch.fnmatchcase(actual, expected)
        for expected, actual in zip(pattern_parts, path_parts)
    )


def _matching_patterns(path: PurePosixPath) -> list[str]:
    """Every `.dockerignore` pattern that matches `path`, in file order."""
    return [
        pattern
        for pattern in _dockerignore_patterns()
        if _pattern_matches(pattern.removeprefix("!"), path)
    ]


def _last_matching_pattern(path: PurePosixPath) -> str | None:
    """The pattern that decides `path`: the last one to match it, if any."""
    matching = _matching_patterns(path)
    return matching[-1] if matching else None


def _hook_module_paths() -> list[Path]:
    """Every module in the entrypoint's package, as absolute paths.

    They all ship with the Job: the entrypoint imports the modules beside it, so
    each one has to reach the image and its imports have to be installed there.
    """
    return sorted((REPO_ROOT / entrypoint_module_path()).parent.glob("*.py"))


def _third_party_imports(path: Path) -> set[str]:
    """Top-level import names in `path` that are not standard library.

    Read out of the source rather than listed here, so an import added to the
    entrypoint or a module beside it later is covered without anyone
    remembering to add it.
    """
    tree = ast.parse(path.read_text())
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return {
        root
        for root in roots
        if root not in sys.stdlib_module_names
        and root not in ("app", "scripts", "public_scripts")
    }


def _normalized(name: str) -> str:
    """A distribution name in PEP 503 comparison form."""
    return re.sub(r"[-_.]+", "-", name).lower()


# The distribution name at the head of a PEP 508 requirement string, before any
# extras, version specifier, or environment marker.
REQUIREMENT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*")


def _declared_distributions() -> set[str]:
    """Normalized distribution names in `[project].dependencies`."""
    project = tomllib.loads(PYPROJECT.read_text())["project"]
    return {
        _normalized(REQUIREMENT_NAME.match(requirement).group())
        for requirement in project["dependencies"]
    }


def _providing_distributions(import_name: str) -> set[str]:
    """Distributions that could provide a top-level import name.

    Nearly all map one-to-one; `packages_distributions()` covers the ones that
    do not (`yaml` -> `pyyaml`), and the import name itself is the fallback when
    the metadata knows nothing about it.
    """
    providers = importlib.metadata.packages_distributions().get(import_name)
    return {_normalized(name) for name in providers or [import_name]}


class TestEntrypointShipsInTheImage:
    """The Job's entrypoint module must survive the Docker build context.

    The image ships app code by `COPY . /code`, so `.dockerignore` decides
    whether the module exists at runtime at all. Nothing else in the build
    notices its absence: the image builds clean and the Job dies on `No module
    named public_scripts.apply_queue_policy` on the first `helm upgrade` that
    runs it. The same holds for every module beside it in its package, since
    the entrypoint imports them: one missing from the image fails the Job at
    import just the same, so the build-context and dependency checks cover
    each of them.

    The module earns this by living OUTSIDE `scripts/`, which is excluded
    wholesale. That separation is the thing being defended: a re-include cannot
    substitute for it, because Docker prunes an excluded directory before any
    negation below it is consulted.
    """

    def test_the_entrypoint_module_exists_in_the_repo(self):
        # Catches a rename or a typo in the template's `command` on its own.
        assert (REPO_ROOT / entrypoint_module_path()).is_file()

    def test_the_entrypoint_module_is_not_ignored_by_the_build_context(self):
        # Nothing in `.dockerignore` reaches these paths -- the entrypoint and
        # every module beside it -- so no pattern decides them and they land in
        # the build context by default. A re-include would also do (the last
        # pattern to match wins), which is why the assertion is on the
        # DECISION rather than on the absence of a match.
        excluded = {}
        for path in _hook_module_paths():
            module = PurePosixPath(path.relative_to(REPO_ROOT).as_posix())
            deciding = _last_matching_pattern(module)
            if deciding is not None and not deciding.startswith("!"):
                excluded[str(module)] = deciding

        assert excluded == {}, (
            f"{excluded} are excluded from the Docker build context by the "
            f"patterns shown; the hook Job cannot import them"
        )

    def test_no_parent_directory_of_the_entrypoint_is_excluded(self):
        # The hazard the layout exists to avoid: Docker skips an excluded
        # directory WHOLESALE, before any negation underneath it is consulted,
        # so a module moved back under `scripts/` (or under any other excluded
        # parent) would silently vanish from the image no matter what
        # re-include followed. Every parent must therefore go unmatched.
        parents = [
            parent for parent in entrypoint_module_path().parents if str(parent) != "."
        ]
        excluded = {
            str(parent): matching
            for parent in parents
            if (matching := _matching_patterns(parent))
        }

        assert excluded == {}, (
            f"{entrypoint_module_path()} sits under a directory the Docker "
            f"build context drops: {excluded}; the re-include of the module "
            f"itself would never be consulted"
        )

    def test_the_other_development_scripts_stay_out_of_the_image(self):
        # The other half of the separation: `scripts/` is dev/manual tooling
        # and has to stay out of a production image. Anchored on the literal
        # directory rather than on the entrypoint's neighbours, since the
        # entrypoint no longer lives there.
        deciding = _last_matching_pattern(DEV_SCRIPT)

        assert deciding is not None and not deciding.startswith("!")

    def test_the_entrypoint_does_not_live_with_the_development_scripts(self):
        # States the layout invariant directly, so moving the module back under
        # `scripts/` fails on a readable message rather than only through the
        # ignore-rule arithmetic above.
        assert entrypoint_module_path().parts[0] != DEV_SCRIPT.parts[0]

    def test_every_third_party_import_is_a_declared_dependency(self):
        # The image installs `uv export --no-dev --locked`, so only the resolved
        # dependency set reaches it. An import that is merely transitive today
        # (certifi arrives under httpx/requests/sentry-sdk) works everywhere in
        # dev and vanishes from the image the moment its carrier drops it --
        # surfacing as `ModuleNotFoundError` in the hook Job, which fails the
        # release. A direct declaration is the only thing that holds.
        # Checked over the entrypoint AND every module beside it, since the
        # entrypoint imports them all.
        declared = _declared_distributions()
        imports = set().union(*map(_third_party_imports, _hook_module_paths()))
        undeclared = {
            name for name in imports if not _providing_distributions(name) & declared
        }

        assert undeclared == set(), (
            f"{sorted(undeclared)} imported by the modules in "
            f"{entrypoint_module_path().parent} but not in [project].dependencies "
            f"of pyproject.toml; the hook Job would fail at import if the "
            f"transitive path to them ever disappeared"
        )

    def test_the_import_scan_sees_the_entrypoints_dependencies(self):
        # Guards the checks above from passing for the wrong reason: a scan that
        # silently found nothing would report nothing undeclared, and one that
        # read only the entrypoint would miss what the modules beside it import.
        paths = _hook_module_paths()
        imports = set().union(*map(_third_party_imports, paths))

        assert imports >= KNOWN_ENTRYPOINT_IMPORTS
        assert {path.name for path in paths} >= KNOWN_HOOK_MODULES


def _value_from(container: dict, name: str) -> dict:
    rows = [row for row in container["env"] if row["name"] == name]
    assert len(rows) == 1, f"expected one {name} row, got {len(rows)}"
    return rows[0]["valueFrom"]


class TestCredentialAndCrossCheckWiring:
    """The admin credential and the AMQP URI arrive by reference, never inline."""

    def test_username_comes_from_the_configured_secret(self):
        secret_ref = _value_from(hook_container(), "QUEUE_POLICY_MANAGEMENT_USERNAME")[
            "secretKeyRef"
        ]

        assert secret_ref["name"] == POLICY_HOOK_SECRET

    def test_username_key_is_configurable(self):
        container = hook_container(
            "policyHook.managementApi.existingSecret.usernameKey=admin-user"
        )
        secret_ref = _value_from(container, "QUEUE_POLICY_MANAGEMENT_USERNAME")

        assert secret_ref["secretKeyRef"]["key"] == "admin-user"

    def test_password_key_is_configurable(self):
        container = hook_container(
            "policyHook.managementApi.existingSecret.passwordKey=admin-pass"
        )
        secret_ref = _value_from(container, "QUEUE_POLICY_MANAGEMENT_PASSWORD")

        assert secret_ref["secretKeyRef"]["key"] == "admin-pass"

    def test_password_is_never_rendered_as_a_literal(self, hook_env):
        assert "QUEUE_POLICY_MANAGEMENT_PASSWORD" not in hook_env

    def test_amqp_uri_is_supplied_for_the_vhost(self):
        # The URI row is the default SOURCE of the vhost (the stock render sets
        # no `QUEUE_POLICY_VHOST`) as well as the cross-check for a pinned one.
        # Without it a stock render's Job fails with no vhost to target, and a
        # pinned vhost's cross-check silently no-ops, so "applied successfully to
        # the wrong vhost" goes undetected.
        secret_ref = _value_from(hook_container(), "OMNI_EVENTS_RABBITMQ_URI")

        assert secret_ref["secretKeyRef"]["key"] == "rabbitmq_uri"
