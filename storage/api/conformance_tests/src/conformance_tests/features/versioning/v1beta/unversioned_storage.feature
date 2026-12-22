# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

@unversioned
Feature: Unversioned storage behavior VersioningAPI v1beta

  These scenarios require the example service running with unversioned storage
  (FILESERVICE_VERSIONING_MODE=unversioned).

  Background:
    Given a new test namespace called 'unversioned_test_beta'
    And a connection to the storage service
    And an authenticated user

  # VersionInfo.resource_address names a version the storage keeps: without versions the plain resource address
  # already names the only instance, so it stays empty (gRPC) or absent / null (REST).
  Scenario Outline: EnumerateVersions reports no version resource address on unversioned storage
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta' for feature 'fileobject'
    And the '<protocol>' service supports the 'versioning' API in version 'v1beta' for feature 'versioning'
    Given a resource address for 'unversioned-version-address-<protocol>.bin'
    And a test object of size '1024' with rand seed '904201' at that address
    And we add a version of size '2048' with rand seed '904202' at that address
    When calling '<protocol>' EnumerateVersions exhaustively on that address returns '<status_code>'
    Then the EnumerateVersions returned '1' items
    And no EnumerateVersions item reports a resource address
    Examples:
      | protocol | status_code |
      | GRPC     | OK          |
      | REST     | 200         |
