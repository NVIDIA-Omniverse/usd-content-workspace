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

Feature: v1beta2 address+etag surface (Copy, Move, if_match_etag)

  Background:
    Given a new test namespace called 'from_address_test'
    And a connection to the storage service
    And an authenticated user

  Scenario Outline: Copy returns a resource_address and etag
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    Given a resource address for 'cfa-source-<protocol>.usd'
    And an object of size '1024' exists at that address and is readable
    And memorizing that resource address as 'source_address'
    Given a resource address for 'cfa-destination-<protocol>.usd'
    And memorizing that resource address as 'destination_address'
    When calling '<protocol>' Copy of memorized 'source_address' to memorized 'destination_address' returns '<return_value>'
    Then the '<protocol>' from-address result has a resource address and a strong etag
    And the '<protocol>' from-address result separates the plain and versioned resource addresses

    Examples:
      | protocol | return_value |
      | GRPC     | OK           |
      | REST     | 201          |

  Scenario Outline: Copy copies the bytes to the destination
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    Given a resource address for 'cfa2-source-<protocol>.usd'
    And an object of size '1024' exists at that address and is readable
    And memorizing that resource address as 'source_address'
    Given a resource address for 'cfa2-destination-<protocol>.usd'
    And memorizing that resource address as 'destination_address'
    When calling '<protocol>' Copy of memorized 'source_address' to memorized 'destination_address' returns '<return_value>'
    And calling '<protocol>' ReadFromAddress on memorized 'destination_address'
    Then the '<protocol>' result's resource info has size '1024'

    Examples:
      | protocol | return_value |
      | GRPC     | OK           |
      | REST     | 201          |

  Scenario Outline: Move returns a resource_address and etag
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    Given a resource address for 'mfa-source-<protocol>.usd'
    And an object of size '2048' exists at that address and is readable
    And memorizing that resource address as 'source_address'
    Given a resource address for 'mfa-destination-<protocol>.usd'
    And memorizing that resource address as 'destination_address'
    When calling '<protocol>' Move of memorized 'source_address' to memorized 'destination_address' returns '<return_value>'
    Then the '<protocol>' from-address result has a resource address and a strong etag
    And the '<protocol>' from-address result separates the plain and versioned resource addresses

    Examples:
      | protocol | return_value |
      | GRPC     | OK           |
      | REST     | 201          |

  # Conditional operations are gated on the service advertising optimistic locking, like the other if_match ones.
  @optional
  Scenario Outline: Read with a matching if_match_etag succeeds and a mismatch fails with a precondition error
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    And the '<protocol>' service supports optimistic locking for 'write'
    Given a resource address for 'ifm-source-<protocol>.usd'
    And an object of size '512' exists at that address and is readable
    And memorizing that resource address as 'source_address'
    Given a resource address for 'ifm-destination-<protocol>.usd'
    And memorizing that resource address as 'destination_address'
    When calling '<protocol>' Copy of memorized 'source_address' to memorized 'destination_address' returns '<copy_return>'
    And memorizing the '<protocol>' from-address result etag as 'destination_etag'
    Then calling '<protocol>' ReadFromAddress on memorized 'destination_address' with if_match_etag memorized 'destination_etag' returns '<read_match>'
    # A pinned read is the one read that resolves an exact instance, so it is where a service is most likely to
    # report the versioned address as resource_address; it must still report the plain one there.
    And the '<protocol>' result separates the plain and versioned resource addresses
    And calling '<protocol>' ReadFromAddress on memorized 'destination_address' with if_match_etag 'bogus-etag-value' returns '<read_mismatch>'

    Examples:
      | protocol | copy_return | read_match | read_mismatch       |
      | GRPC     | OK          | OK         | FAILED_PRECONDITION |
      | REST     | 201         | 200        | 412                 |

  @optional
  Scenario Outline: Copy honors if_match_etag on the destination
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    And the '<protocol>' service supports optimistic locking for 'copy'
    Given a resource address for 'cfaim-source-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'source_address'
    Given a resource address for 'cfaim-destination-<protocol>.usd'
    And memorizing that resource address as 'destination_address'
    When calling '<protocol>' Copy of memorized 'source_address' to memorized 'destination_address' returns '<copy_ok>'
    And memorizing the '<protocol>' from-address result etag as 'destination_etag'
    Then calling '<protocol>' Copy of memorized 'source_address' to memorized 'destination_address' with if_match_etag memorized 'destination_etag' returns '<copy_ok>'
    And calling '<protocol>' Copy of memorized 'source_address' to memorized 'destination_address' with if_match_etag 'bogus-etag-value' returns '<mismatch>'

    Examples:
      | protocol | copy_ok | mismatch            |
      | GRPC     | OK      | FAILED_PRECONDITION |
      | REST     | 201     | 412                 |

  @optional
  Scenario Outline: Move rejects a stale if_match_source_etag
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    And the '<protocol>' service supports optimistic locking for 'move'
    Given a resource address for 'mfaim-source-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'source_address'
    Given a resource address for 'mfaim-destination-<protocol>.usd'
    And memorizing that resource address as 'destination_address'
    Then calling '<protocol>' Move of memorized 'source_address' to memorized 'destination_address' with if_match_source_etag 'bogus-etag-value' returns '<mismatch>'

    Examples:
      | protocol | mismatch            |
      | GRPC     | FAILED_PRECONDITION |
      | REST     | 412                 |

  @optional
  Scenario Outline: Copy rejects a stale if_match_source_etag
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    And the '<protocol>' service supports optimistic locking for 'copy'
    Given a resource address for 'cfaim2-source-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'source_address'
    Given a resource address for 'cfaim2-destination-<protocol>.usd'
    And memorizing that resource address as 'destination_address'
    Then calling '<protocol>' Copy of memorized 'source_address' to memorized 'destination_address' with if_match_source_etag 'bogus-etag-value' returns '<mismatch>'

    Examples:
      | protocol | mismatch            |
      | GRPC     | FAILED_PRECONDITION |
      | REST     | 412                 |

  Scenario Outline: Copy rejects an explicitly empty if_match_source_etag
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    Given a resource address for 'cfareq-source-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'source_address'
    Given a resource address for 'cfareq-destination-<protocol>.usd'
    And memorizing that resource address as 'destination_address'
    Then calling '<protocol>' Copy of memorized 'source_address' to memorized 'destination_address' with an empty if_match_source_etag returns '<invalid>'

    Examples:
      | protocol | invalid          |
      | GRPC     | INVALID_ARGUMENT |
      | REST     | 400              |

  Scenario Outline: Move rejects an explicitly empty if_match_source_etag
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    Given a resource address for 'mfareq-source-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'source_address'
    Given a resource address for 'mfareq-destination-<protocol>.usd'
    And memorizing that resource address as 'destination_address'
    Then calling '<protocol>' Move of memorized 'source_address' to memorized 'destination_address' with an empty if_match_source_etag returns '<invalid>'

    Examples:
      | protocol | invalid          |
      | GRPC     | INVALID_ARGUMENT |
      | REST     | 400              |

  @optional
  Scenario Outline: Move honors destination_if_match_etag
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    And the '<protocol>' service supports optimistic locking for 'move'
    Given a resource address for 'mfad-seed-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'seed_address'
    Given a resource address for 'mfad-destination-<protocol>.usd'
    And memorizing that resource address as 'destination_address'
    Given a resource address for 'mfad-source-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'source_address'
    Given a resource address for 'mfad-source2-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'source2_address'
    When calling '<protocol>' Copy of memorized 'seed_address' to memorized 'destination_address' returns '<copy_ok>'
    And memorizing the '<protocol>' from-address result etag as 'destination_etag'
    Then calling '<protocol>' Move of memorized 'source_address' to memorized 'destination_address' with destination if_match_etag memorized 'destination_etag' returns '<move_ok>'
    And calling '<protocol>' Move of memorized 'source2_address' to memorized 'destination_address' with destination if_match_etag 'bogus-etag-value' returns '<mismatch>'

    Examples:
      | protocol | copy_ok | move_ok | mismatch            |
      | GRPC     | OK      | OK      | FAILED_PRECONDITION |
      | REST     | 201     | 201     | 412                 |

  Scenario Outline: Stat separates the plain resource address from the versioned one
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    Given a resource address for 'address-split-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'split_address'
    When calling '<protocol>' stat on memorized 'split_address' returns '<stat_ok>'
    Then the '<protocol>' stat result separates the plain and versioned resource addresses

    Examples:
      | protocol | stat_ok |
      | GRPC     | OK      |
      | REST     | 204     |

  Scenario Outline: Copy without an if_match_source_etag copies whatever is currently at the source
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    Given a resource address for 'cfanoetag-source-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'source_address'
    Given a resource address for 'cfanoetag-destination-<protocol>.usd'
    And memorizing that resource address as 'destination_address'
    Then calling '<protocol>' Copy of memorized 'source_address' to memorized 'destination_address' without an if_match_source_etag returns '<copy_ok>'

    Examples:
      | protocol | copy_ok |
      | GRPC     | OK      |
      | REST     | 201     |

  Scenario Outline: Move without an if_match_source_etag moves whatever is currently at the source
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    Given a resource address for 'mfanoetag-source-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'source_address'
    Given a resource address for 'mfanoetag-destination-<protocol>.usd'
    And memorizing that resource address as 'destination_address'
    Then calling '<protocol>' Move of memorized 'source_address' to memorized 'destination_address' without an if_match_source_etag returns '<move_ok>'

    Examples:
      | protocol | move_ok |
      | GRPC     | OK      |
      | REST     | 201     |

  @optional
  Scenario Outline: Write honors if_match_etag on the destination
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    And the '<protocol>' service supports optimistic locking for 'write'
    Given a resource address for 'write-ifmatch-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'write_address'
    And a blob of '128' bytes
    When calling '<protocol>' stat on memorized 'write_address' returns '<stat_ok>'
    And memorizing that response as 'write_stat'
    Then calling '<protocol>' write on memorized 'write_address' with the etag memorized as 'write_stat' returns '<write_ok>'
    And calling '<protocol>' write on memorized 'write_address' with if_match_etag 'bogus-etag-value' returns '<mismatch>'

    Examples:
      | protocol | stat_ok | write_ok | mismatch            |
      | GRPC     | OK      | OK       | FAILED_PRECONDITION |
      | REST     | 204     | 201      | 412                 |

  # REST reports the etag in the x-nvidia-omniverse-storage-etag header and takes it back in the if_match_etag query
  # parameter, not the standard ETag / If-Match: if_match_etag holds exactly one etag as reported, quotes included, compared
  # byte-for-byte, so neither a weak, an unquoted nor a listed form of the etag matches. The JSON body etag fields
  # carry the same quoted value.
  @optional
  Scenario: Write matches if_match_etag exactly
    Given the service speaks 'REST'
    And the 'REST' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    And the 'REST' service supports optimistic locking for 'write'
    Given a resource address for 'write-ifmatch-exact.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'exact_address'
    And a blob of '128' bytes
    When calling 'REST' stat on memorized 'exact_address' returns '204'
    And memorizing that response as 'exact_stat_1'
    Then calling 'REST' write on memorized 'exact_address' with the if_match_etag value 'W/"ETAG"' for the etag memorized as 'exact_stat_1' returns '412'
    And calling 'REST' write on memorized 'exact_address' with the if_match_etag value 'ETAG' for the etag memorized as 'exact_stat_1' returns '412'
    And calling 'REST' write on memorized 'exact_address' with the if_match_etag value '"bogus-etag-value", "ETAG"' for the etag memorized as 'exact_stat_1' returns '412'
    And calling 'REST' write on memorized 'exact_address' with if_match_etag '*' returns '412'
    And calling 'REST' write on memorized 'exact_address' with the if_match_etag value '"ETAG"' for the etag memorized as 'exact_stat_1' returns '201'
    And calling 'REST' write on memorized 'exact_address' with the if_match_etag value '"ETAG"' for the etag memorized as 'exact_stat_1' returns '412'

  @optional
  Scenario Outline: Delete honors if_match_etag on the target
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    And the '<protocol>' service supports optimistic locking for 'delete'
    Given a resource address for 'delete-ifmatch-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'delete_address'
    When calling '<protocol>' stat on memorized 'delete_address' returns '<stat_ok>'
    And memorizing that response as 'delete_stat'
    Then calling '<protocol>' delete on memorized 'delete_address' with if_match_etag 'bogus-etag-value' returns '<mismatch>'
    And calling '<protocol>' delete on memorized 'delete_address' with the etag memorized as 'delete_stat' returns '<delete_ok>'

    Examples:
      | protocol | stat_ok | delete_ok | mismatch            |
      | GRPC     | OK      | OK        | FAILED_PRECONDITION |
      | REST     | 204     | 204       | 412                 |

  # Only REST can express the invalid combination. On gRPC if_match_destination_etag and fail_if_exists share
  # the destination_precondition oneof, so setting one clears the other and the request can never carry both.
  Scenario Outline: if_match_destination_etag and fail_if_exists are mutually exclusive on REST
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    Given a resource address for 'mutex-source-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'source_address'
    Given a resource address for 'mutex-destination-<protocol>.usd'
    And memorizing that resource address as 'destination_address'
    Then calling '<protocol>' Copy of memorized 'source_address' to memorized 'destination_address' with both if_match_destination_etag 'some-etag-value' and fail_if_exists returns '<invalid>'
    And calling '<protocol>' Move of memorized 'source_address' to memorized 'destination_address' with both if_match_destination_etag 'some-etag-value' and fail_if_exists returns '<invalid>'

    Examples:
      | protocol | invalid |
      | REST     | 400     |

  # An explicitly empty conditional is a malformed request on every operation that takes one, not a request to
  # proceed unconditionally: the caller meant to condition the operation and supplied nothing to condition on.
  # if_match_source_etag already had this contract; these cover the rest of the surface.
  Scenario Outline: An explicitly empty if_match_etag is rejected on read, write and delete
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    Given a resource address for 'empty-ifmatch-<protocol>.usd'
    And an object of size '256' exists at that address and is readable
    And memorizing that resource address as 'empty_ifmatch_address'
    And a blob of '128' bytes
    Then calling '<protocol>' ReadFromAddress on memorized 'empty_ifmatch_address' with an empty if_match_etag returns '<invalid>'
    And calling '<protocol>' write on memorized 'empty_ifmatch_address' with an empty if_match_etag returns '<invalid>'
    And calling '<protocol>' delete on memorized 'empty_ifmatch_address' with an empty if_match_etag returns '<invalid>'

    Examples:
      | protocol | invalid          |
      | GRPC     | INVALID_ARGUMENT |
      | REST     | 400              |

  # A conditional operation against an address that holds nothing is a precondition failure, not a not-found:
  # the caller asked whether the address still holds exactly version E, and it does not. Read and delete must
  # answer that question the same way, or a client cannot tell "I lost the race" from "wrong address".
  Scenario Outline: A conditional read or delete of a missing object is a precondition failure, not a not-found
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    Given a resource address for 'missing-ifmatch-<protocol>.usd'
    And memorizing that resource address as 'missing_address'
    Then calling '<protocol>' ReadFromAddress on memorized 'missing_address' with if_match_etag 'bogus-etag-value' returns '<precondition>'
    And calling '<protocol>' delete on memorized 'missing_address' with if_match_etag 'bogus-etag-value' returns '<precondition>'

    Examples:
      | protocol | precondition        |
      | GRPC     | FAILED_PRECONDITION |
      | REST     | 412                 |

  # The recorded-reference read that replaces the v1alpha/v1beta ResourceIdentity: a versioned resource_address recorded
  # from a Stat keeps returning exactly those bytes, through Read and as a Copy source, after
  # the plain address has been overwritten, for as long as the version is retained. if_match_etag on that read still
  # validates the recorded instance, while the same etag against the plain address no longer matches head.
  @optional
  Scenario Outline: A versioned resource address keeps reading and copying the recorded bytes after the address is overwritten
    Given the service speaks '<protocol>'
    And the '<protocol>' service supports the 'fileobject' API in version 'v1beta2' for feature 'fileobject'
    # The versioning gate only selects where IsVersioned is asked, which like the optimistic-locking query is a
    # v1alpha capability query; the scenario itself exercises the v1beta2 FileObject surface.
    And the '<protocol>' service supports the 'versioning' API in version 'v1alpha' for feature 'versioning'
    And the '<protocol>' service supports optimistic locking for 'write'
    Given a resource address for 'recorded-reference-<protocol>.bin'
    And the '<protocol>' storage retains object versions
    And a test object of size '1024' with rand seed '902321' at that address
    And memorizing that resource address as 'plain_address'
    When calling '<protocol>' stat on memorized 'plain_address' returns '<stat_ok>'
    And memorizing the '<protocol>' stat result versioned resource address as 'recorded_address'
    And memorizing the '<protocol>' stat result etag as 'recorded_etag'
    And we add a version of size '2048' with rand seed '902322' at that address
    Then calling '<protocol>' ReadFromAddress with mode 'body' on memorized 'recorded_address' downloads the data using the specified preference and it has the correct content for rand seed '902321'
    And calling '<protocol>' ReadFromAddress on memorized 'recorded_address' with if_match_etag memorized 'recorded_etag' returns '<read_ok>'
    And calling '<protocol>' ReadFromAddress on memorized 'plain_address' with if_match_etag memorized 'recorded_etag' returns '<mismatch>'
    Given a resource address for 'recorded-reference-copy-<protocol>.bin'
    And memorizing that resource address as 'copy_destination'
    When calling '<protocol>' Copy of memorized 'recorded_address' to memorized 'copy_destination' returns '<copy_ok>'
    Then calling '<protocol>' ReadFromAddress with mode 'body' on memorized 'copy_destination' downloads the data using the specified preference and it has the correct content for rand seed '902321'

    Examples:
      | protocol | stat_ok | read_ok | mismatch            | copy_ok |
      | GRPC     | OK      | OK      | FAILED_PRECONDITION | OK      |
      | REST     | 204     | 200     | 412                 | 201     |
