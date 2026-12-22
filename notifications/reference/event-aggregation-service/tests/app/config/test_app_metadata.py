# SPDX-FileCopyrightText: Copyright (c) 2025 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the pyproject `[tool.app]` metadata accessors."""

import re
import runpy
from pathlib import Path

import pytest

# Imported at collection, not first inside a test: the conftest's autouse
# `before_each` freezes the clock, and the routes' first import loads
# pydantic.v1, which cannot subclass freezegun's fake `date`. The re-run in
# `served_app` then reuses the already-imported routes.
import app.rest.rest_server  # noqa: F401
from app import main
from app.config.app_metadata import api_path_prefix, api_version
from app.main import GrpcServer

REPO_PYPROJECT = Path(__file__).resolve().parents[3] / "pyproject.toml"

# A version the real pyproject never carries, so a consumer that ignores
# `[tool.app] api_version` (a literal `/api/v1beta`, say) cannot pass by luck.
SENTINEL_API_VERSION = "v9test"
SENTINEL_PATH_PREFIX = f"/api/{SENTINEL_API_VERSION}"

API_VERSION_LINE = re.compile(r'^api_version = ".*"$', re.MULTILINE)


def _clear_caches():
    api_version.cache_clear()
    api_path_prefix.cache_clear()


class TestApiVersion:
    @pytest.mark.filterwarnings("ignore:'app.rest.rest_server' found in sys.modules")
    class TestWhenThePyprojectApiVersionIsBumped:
        """The served REST prefix and the advertised Discovery path move together.

        Every consumer of the API version is rebuilt against a pyproject whose
        `[tool.app] api_version` is a sentinel, so each assertion fails if that
        consumer takes its version or prefix from anywhere else.
        """

        @pytest.fixture(autouse=True)
        def bumped_pyproject(self, tmp_path, monkeypatch):
            # Copy the whole pyproject, so every other read of it (such as
            # notification-common's project name and version) is unchanged.
            text, count = API_VERSION_LINE.subn(
                f'api_version = "{SENTINEL_API_VERSION}"', REPO_PYPROJECT.read_text()
            )
            if count != 1:
                pytest.fail(f"expected one api_version line in {REPO_PYPROJECT}")
            (tmp_path / "pyproject.toml").write_text(text)

            # The accessors cache per process and the suite runs in random
            # order, so clear them on both sides of the sentinel: before, so
            # it is read at all, and after the working directory is restored,
            # so no later test sees it.
            with monkeypatch.context() as patch:
                patch.chdir(tmp_path)
                _clear_caches()
                yield
            _clear_caches()

        @pytest.fixture
        def served_app(self):
            # Execute the module afresh without replacing the imported one, so
            # the RestServer class other tests hold stays the same object.
            return runpy.run_module("app.rest.rest_server")["rest_server"]

        @pytest.fixture
        def advertised_rest_version(self, mocker):
            mocker.patch.object(main.settings, "rest_api_enabled", True)
            entry = GrpcServer.capabilities_service_entry()
            return entry.rest_services[0].endpoints[0].versions[0]

        @pytest.fixture
        def advertised_path(self, advertised_rest_version):
            return advertised_rest_version.url_detail.path

        def test_advertised_version_is_the_bumped_api_version(
            self, advertised_rest_version
        ):
            assert advertised_rest_version.version == SENTINEL_API_VERSION

        def test_advertised_path_is_the_bumped_prefix(self, advertised_path):
            assert advertised_path == SENTINEL_PATH_PREFIX

        def test_every_served_path_is_under_the_advertised_path(
            self, served_app, advertised_path
        ):
            paths = served_app.openapi()["paths"]
            assert paths and all(
                path.startswith(f"{advertised_path}/") for path in paths
            )

        def test_openapi_version_is_the_bumped_api_version(self, served_app):
            assert served_app.version == SENTINEL_API_VERSION
