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

Feature: ListStat() reports the v1beta2 address+etag surface, FileFolderAPI

  Background:
    Given a new test namespace called 'liststat_etag_test_beta2'
    And a connection to the storage service
    And an authenticated user

  @optional
  Scenario Outline: ListStat entries carry the resource address and etag that Stat reports for the same file
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    And the '<protocol>' service supports the 'filefolder' API in version 'v1beta2' for feature 'filefolder'
    Given a resource address 'liststat-etag-<protocol>' which is enumerable
    And memorizing that resource address as 'parent_address'
    And a new object address 'listed.bin' within the given address
    And an object of size '1024' exists at that address and is readable
    And memorizing that resource address as 'file_address'
    When calling '<protocol>' stat on memorized 'file_address' returns '<stat_ok>'
    And memorizing the '<protocol>' stat result etag as 'file_etag'
    And calling '<protocol>' ListStat on the memorized address 'parent_address' returns '<liststat_ok>'
    Then the ListStat entry for memorized 'file_address' reports that address and the etag memorized as 'file_etag'

    Examples:
      | protocol | stat_ok | liststat_ok |
      | GRPC     | OK      | OK          |
      | REST     | 204     | 200         |
